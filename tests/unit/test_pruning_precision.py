"""Precision of UNUSED_IMPORT_COLUMNS on the shapes large Snowflake projects use most (synthetic models).

Each case lists exactly what may be narrowed. An empty list means the shape is left alone: a consumer whose
needs can't be read (Jinja, unqualified columns over a join, lateral column aliases, `order by` on a column the
query doesn't select) keeps every column. Nothing here may be narrowed below what a consumer reads.
"""

import pytest

from dbt_refmerge.pruning import plan_pruning
from dbt_refmerge.source import parse_source_model

CASES = {
    "star_join_key_only": (
        """with orders as (select * from {{ ref('stg_orders') }})
, customers as (select customer_id, name from {{ ref('stg_customers') }})
select customers.name from customers join orders on orders.customer_id = customers.customer_id
""",
        [("ORDERS", ("customer_id",))],
    ),
    "cols_used_in_later_ctes": (
        """with orders as (select order_id, customer_id, amount, status from {{ ref('stg_orders') }})
, paid as (select order_id, amount from orders where status = 'paid')
, totals as (select sum(amount) as total from paid)
select total from totals
""",
        [("ORDERS", ("order_id", "amount", "status"))],
    ),
    "qualify_window": (
        """with events as (select * from {{ ref('stg_events') }})
, latest as (
  select user_id, event_at from events
  qualify row_number() over (partition by user_id order by event_at desc, event_id) = 1
)
select user_id, event_at from latest
""",
        [("EVENTS", ("user_id", "event_at", "event_id"))],
    ),
    "window_partition_only": (
        """with events as (select user_id, event_at, event_id, session_id from {{ ref('stg_events') }})
select user_id, row_number() over (partition by session_id order by event_at) as rn from events
""",
        [("EVENTS", ("user_id", "event_at", "session_id"))],
    ),
    "using_join": (
        """with orders as (select * from {{ ref('stg_orders') }})
, customers as (select * from {{ ref('stg_customers') }})
select orders.order_id, customers.name from orders join customers using (customer_id)
""",
        [("ORDERS", ("customer_id", "order_id")), ("CUSTOMERS", ("customer_id", "name"))],
    ),
    "using_join_unqualified": (
        """with orders as (select order_id, customer_id, amount from {{ ref('stg_orders') }})
, customers as (select customer_id, name from {{ ref('stg_customers') }})
select customer_id, name from orders join customers using (customer_id)
""",
        [],
    ),
    "jinja_columns": (
        """{% set cols = ['order_id', 'amount'] %}
with orders as (select * from {{ ref('stg_orders') }})
select {% for c in cols %}{{ c }}{% if not loop.last %}, {% endif %}{% endfor %} from orders
""",
        [],
    ),
    "jinja_columns_in_import": (
        """with orders as (select {{ dbt_utils.star(ref('stg_orders')) }} from {{ ref('stg_orders') }})
select order_id from orders
""",
        [],
    ),
    "jinja_expr_in_final": (
        """with orders as (select order_id, amount, currency from {{ ref('stg_orders') }})
select order_id, {{ convert('amount', 'currency') }} as amount_usd from orders
""",
        [],
    ),
    "jinja_where_in_final": (
        """with orders as (select order_id, amount, updated_at from {{ ref('stg_orders') }})
select order_id, amount from orders
{% if is_incremental() %} where updated_at > (select max(updated_at) from {{ this }}) {% endif %}
""",
        [],
    ),
    "star_downstream": (
        """with orders as (select * from {{ ref('stg_orders') }})
, enriched as (select *, 1 as one from orders)
select order_id, one from enriched
""",
        [],
    ),
    "lateral_flatten": (
        """with raw as (select * from {{ ref('stg_raw') }})
select raw.id, f.value:name::string as name from raw, lateral flatten(input => raw.payload) f
""",
        [("RAW", ("id", "payload"))],
    ),
    "exclude": (
        """with orders as (select * exclude (secret) from {{ ref('stg_orders') }})
select order_id from orders
""",
        [("ORDERS", ("order_id",))],
    ),
    "qualify_final": (
        """with orders as (select order_id, customer_id, updated_at, amount from {{ ref('stg_orders') }})
select order_id, amount from orders qualify row_number() over (partition by customer_id order by updated_at desc) = 1
""",
        [],
    ),
    "group_by_ordinal": (
        """with orders as (select customer_id, amount, status from {{ ref('stg_orders') }})
select customer_id, sum(amount) from orders group by 1
""",
        [("ORDERS", ("customer_id", "amount"))],
    ),
    "order_by_unselected": (
        """with orders as (select order_id, created_at, amount from {{ ref('stg_orders') }})
select order_id, amount from orders order by created_at
""",
        [],
    ),
    "semi_structured_colon": (
        """with raw as (select id, payload, extra from {{ ref('stg_raw') }})
select id, payload:customer.name::string as customer_name from raw
""",
        [("RAW", ("id", "payload"))],
    ),
    "natural_join": (
        """with a as (select k, v, w from {{ ref('x') }})
, b as (select k, z from {{ ref('y') }})
select v, z from a natural join b
""",
        [],
    ),
    "lateral_column_alias": (
        """with orders as (select order_id, amount, tax from {{ ref('stg_orders') }})
select order_id, amount + tax as total, total * 2 as double_total from orders
""",
        [],
    ),
    "leading_comma_select": (
        """with orders as (
  select
      order_id
    , customer_id
    , amount
  from {{ ref('stg_orders') }}
)
select order_id, amount from orders
""",
        [("ORDERS", ("order_id", "amount"))],
    ),
    "surrogate_key_mid": (
        """with orders as (select order_id, customer_id, amount from {{ ref('stg_orders') }})
, keyed as (select {{ dbt_utils.generate_surrogate_key(['order_id', 'customer_id']) }} as order_key, amount from orders)
select order_key, amount from keyed
""",
        [],
    ),
    "surrogate_key_final": (
        """with orders as (select order_id, customer_id, amount from {{ ref('stg_orders') }})
select {{ dbt_utils.generate_surrogate_key(['order_id', 'customer_id']) }} as order_key, amount from orders
""",
        [],
    ),
    "jinja_in_where_mid": (
        """with orders as (select order_id, status, amount from {{ ref('stg_orders') }})
, paid as (select order_id, amount from orders where {{ is_paid('status') }})
select order_id, amount from paid
""",
        [],
    ),
    "jinja_loop_cols_mid": (
        """with orders as (select * from {{ ref('stg_orders') }})
, pivoted as (select order_id{% for s in ['a','b'] %}, sum(case when status = '{{ s }}' then amount end) as amt_{{ s }}{% endfor %} from orders group by 1)
select * from pivoted
""",
        [],
    ),
    "jinja_loop_cols_named_final": (
        """with orders as (select order_id, status, amount, extra from {{ ref('stg_orders') }})
, pivoted as (select order_id{% for s in ['a','b'] %}, sum(case when status = '{{ s }}' then amount end) as amt_{{ s }}{% endfor %} from orders group by 1)
select order_id, amt_a from pivoted
""",
        [],
    ),
    "jinja_star_except": (
        """with orders as (select * from {{ ref('stg_orders') }})
select {{ dbt_utils.star(from=ref('stg_orders'), except=['secret']) }} from orders
""",
        [],
    ),
    "jinja_var_col": (
        """with orders as (select order_id, amount, region from {{ ref('stg_orders') }})
select order_id, amount from orders where region = '{{ var("region") }}'
""",
        [],
    ),
    "jinja_col_name_from_var": (
        """with orders as (select order_id, amount, region from {{ ref('stg_orders') }})
select order_id, {{ var('metric_col') }} from orders
""",
        [],
    ),
    "jinja_col_in_join_on": (
        """with orders as (select order_id, customer_id, amount from {{ ref('stg_orders') }})
, customers as (select customer_id, name from {{ ref('stg_customers') }})
select orders.order_id, customers.name from orders join customers on {{ join_on('orders', 'customers', 'customer_id') }}
""",
        [],
    ),
    "jinja_if_col": (
        """with orders as (select order_id, amount, discount from {{ ref('stg_orders') }})
select order_id, amount{% if var('with_discount', false) %}, discount{% endif %} from orders
""",
        [],
    ),
    "jinja_if_col_mid": (
        """with orders as (select order_id, amount, discount from {{ ref('stg_orders') }})
, x as (select order_id, amount{% if var('with_discount', false) %}, discount{% endif %} from orders)
select order_id, amount from x
""",
        [],
    ),
    "jinja_comment_col": (
        """with orders as (select order_id, amount, discount from {{ ref('stg_orders') }})
select order_id, amount {# , discount #} from orders
""",
        [("ORDERS", ("order_id", "amount"))],
    ),
}


@pytest.mark.parametrize(("sql", "expected"), list(CASES.values()), ids=list(CASES))
def test_snowflake_pruning_narrows_only_what_no_consumer_reads(sql, expected):
    source = parse_source_model(sql.encode(), fold_unquoted="upper", dialect="snowflake")

    prunings = plan_pruning(source, "snowflake")

    assert [(pruning.cte_identity, pruning.projections) for pruning in prunings] == expected
