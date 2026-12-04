"""Scan leads on large, Jinja-heavy, leading-comma projects: which models are leads, at what severity, and
that every lead says where and which relation. All models here are synthetic."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dbt_refmerge.analyze import FindingSeverity, FindingStatus
from dbt_refmerge.cli import app
from dbt_refmerge.config import AppConfig
from dbt_refmerge.domain import ReasonCode
from dbt_refmerge.errors import SourceParseError
from dbt_refmerge.orchestrator import RefmergeService, ScanRequest, detect_source_duplicates
from dbt_refmerge.source import (
    _AGGREGATE_FUNCTIONS,
    _TRANSFORM_CLAUSES,
    describe_call,
    is_query_model,
    is_transform_cte,
    parse_source_model,
)


def _scan(root: Path, adapter: str = "snowflake"):
    return RefmergeService().scan(ScanRequest(config=AppConfig(project_dir=root, adapter=adapter))).findings


def _summary(findings):
    return [
        (f.source_path.name, f.reason_codes, f.severity, f.cte_names, f.line, f.relation, f.detail) for f in findings
    ]


def _cli(*args: str):
    return CliRunner().invoke(app, list(args))


# ---------------------------------------------------------------- non-select models (semantic views)

SEMANTIC_VIEW_SMALL = """{{ config(materialized = 'semantic_view') }}

TABLES(
   a AS {{ ref('calendar') }} PRIMARY KEY (date_at),
   b AS {{ ref('calendar') }} PRIMARY KEY (date_at)
)
DIMENSIONS (a.d AS d COMMENT = 'x')
"""

# The longer shape: role-playing aliases of one ref, a `WITH SYNONYMS` clause (the "first WITH" the CTE
# parser used to latch onto), many COMMENT strings, and METRICS with COUNT_IF.
SEMANTIC_VIEW_LONG = """{{ config(materialized = 'semantic_view') }}

TABLES(
   cal_opened AS {{ ref('calendar') }} PRIMARY KEY (date_at) COMMENT = 'calendar, as the open date',
   cal_closed AS {{ ref('calendar') }} PRIMARY KEY (date_at) COMMENT = 'calendar (as the close date)',
   tickets AS {{ ref('fct_tickets') }} PRIMARY KEY (ticket_id)
     WITH SYNONYMS = ('issues', 'cases') COMMENT = 'one row per ticket'
)
RELATIONSHIPS (
   tickets_opened AS tickets (opened_on) REFERENCES cal_opened,
   tickets_closed AS tickets (closed_on) REFERENCES cal_closed
)
DIMENSIONS (
   cal_opened.opened_date AS date_at COMMENT = 'the day it was opened',
   cal_closed.closed_date AS date_at COMMENT = 'the day; it was closed',
   tickets.priority AS priority COMMENT = 'P1 (urgent) to P4'
)
METRICS (
   tickets.open_count AS COUNT_IF(status = 'open') COMMENT = 'open tickets (all time)',
   tickets.select_count AS COUNT_IF(channel = 'select') COMMENT = 'tickets from the select channel',
   tickets.ticket_count AS COUNT(ticket_id) COMMENT = 'all tickets'
)
COMMENT = 'ticket analytics'
"""


@pytest.mark.parametrize("body", [SEMANTIC_VIEW_SMALL, SEMANTIC_VIEW_LONG], ids=["small", "long"])
def test_scan_skips_semantic_views_with_role_playing_aliases_of_one_ref(make_project, body):
    root = make_project({"models/ticket_semantics.sql": body})

    assert _scan(root) == ()


def test_the_long_semantic_view_is_what_broke_the_cte_parser():
    # Pins why the skip is needed: the parser reads `WITH SYNONYMS` as a CTE list.
    with pytest.raises(SourceParseError, match="expected `name AS \\(`"):
        parse_source_model(SEMANTIC_VIEW_LONG.encode(), fold_unquoted="upper", dialect="snowflake")


@pytest.mark.parametrize(
    "sql",
    [
        "with a as (select 1) select * from a",
        "{{ config(materialized='table') }}\nselect 1",
        "-- header (see notes\n-- second line\nselect 1",
        "/* header ( */\n/* another */ select 1",
        "/* header */ (select 1) union all (select 2)",
        "from {{ ref('x') }} select k",
        "values (1), (2)",
        "{{ log('building') }}\nselect 1",
        "{{ dbt_utils.union_relations(relations=[ref('a'), ref('b')]) }}",
        "{{ import_ctes(['orders']) }}\n, b as (select k from {{ ref('x') }})\nselect * from b",
        "{% set cols = ['order_id', 'amount'] %}\nselect 1",
        "{% set cols %}\norder_id, amount\n{% endset %}\nselect {{ cols }} from {{ ref('x') }}",
        "{%- set cols -%}\norder_id\n{%- endset -%}\nselect {{ cols }} from {{ ref('x') }}",
        "{% macro helper() %}\ncoalesce(a, b)\n{% endmacro %}\nselect {{ helper() }} from {{ ref('x') }}",
        "{% call statement('cleanup') %}\ndelete from t\n{% endcall %}\nselect 1",
        "{% if target.name == 'dev' %}\nselect 1\n{% else %}\nselect 2\n{% endif %}",
        "",
        "{{ unterminated",
    ],
    ids=[
        "with",
        "config",
        "line-comments",
        "block-comments",
        "parenthesized",
        "from-first",
        "values",
        "macro-call",
        "macro-is-the-model",
        "macro-renders-the-cte-start",
        "inline-set",
        "set-block",
        "set-block-whitespace-control",
        "macro-block",
        "call-block",
        "if-before-select",
        "empty",
        "unreadable-jinja",
    ],
)
def test_query_models_are_never_skipped(sql):
    assert is_query_model(sql.encode(), "snowflake") is True


@pytest.mark.parametrize(
    "sql",
    [
        SEMANTIC_VIEW_SMALL,
        SEMANTIC_VIEW_LONG,
        "{% set note %}\nselect\n{% endset %}\ncreate or replace view v as select 1",
        "create or replace view v as select 1",
    ],
    ids=["semantic-view", "long-semantic-view", "set-block-then-ddl", "ddl"],
)
def test_ddl_models_are_skipped(sql):
    assert is_query_model(sql.encode(), "snowflake") is False


def test_scan_skips_a_non_query_model_even_when_its_columns_could_be_pruned(make_project):
    body = "{{ config(materialized='semantic_view') }}\nTABLES(t AS {{ ref('x') }})\n"
    root = make_project({"models/sv.sql": body, "models/ok.sql": "select 1\n"})

    assert _scan(root) == ()


@pytest.mark.parametrize(
    "header",
    [
        "{% call set_sql_header(config) %}\ncreate or replace temporary function to_bool(s varchar) returns boolean "
        "as 'lower(s) = ''yes''';\n{%- endcall %}\n",
        "{%- call statement('cols', fetch_result=True) -%} show columns in table {{ ref('events') }} {%- endcall -%}\n",
        # SQL captured by a set block used to be read as the model's query, hiding the duplicates after it.
        "{% set grants %}grant select on {{ this }} to role reporting{% endset %}\n",
        "{%- set prior -%}\nwith old as (select id from {{ ref('archive') }}) select * from old\n{%- endset -%}\n",
        "{% macro cols() %}select id, ts{% endmacro %}\n",
    ],
    ids=["set-sql-header", "statement-call", "set-block-grant", "set-block-with-a-cte", "macro-block"],
)
def test_scan_keeps_query_models_after_jinja_call_blocks(make_project, header):
    body = (
        "{{ config(materialized='table') }}\n"
        + header
        + "with a as (select id, ts from {{ ref('events') }})\n"
        + ", b as (select id, amount from {{ ref('events') }})\n"
        + "select a.id, a.ts, b.amount from a join b on a.id = b.id\n"
    )
    root = make_project({"models/m.sql": body})

    findings = _scan(root)

    assert len(findings) == 1
    assert (findings[0].reason_codes, findings[0].severity, findings[0].cte_names) == (
        (ReasonCode.NEEDS_COMPILED_ANALYSIS,),
        FindingSeverity.FINDING,
        ("a", "b"),
    )


# ---------------------------------------------------------------- Jinja branch scoping (R1)

BRANCHED = """with src as (select * from {{ ref('events') }})
{% if is_incremental() %}
, base as (select event_id from src where event_id > 1)
{% else %}
, base as (select event_id from src)
{% endif %}
select event_id from base
"""


def test_a_cte_defined_in_both_branches_of_a_jinja_if_is_not_a_duplicate_cte_name():
    with pytest.raises(SourceParseError) as exc_info:
        parse_source_model(BRANCHED.encode())

    assert exc_info.value.reason_code is ReasonCode.JINJA_BRANCH_CTE
    assert exc_info.value.message == "CTE base is defined in alternative branches of a Jinja if block"


@pytest.mark.parametrize(
    "branches",
    [
        "{% if a %}\n, base as (select 1)\n{% elif b %}\n, base as (select 2)\n{% endif %}",
        "{%- if a -%}\n, base as (select 1)\n{%- else -%}\n, base as (select 2)\n{%- endif -%}",
        "{% if a %}{% if b %}\n, base as (select 1)\n{% endif %}{% else %}\n, base as (select 2)\n{% endif %}",
        "{% for x in xs %}{% if x %}\n, base as (select 1)\n{% else %}\n, base as (select 2)\n{% endif %}{% endfor %}",
    ],
    ids=["elif", "whitespace-control", "nested", "if-else-inside-for"],
)
def test_jinja_alternatives_are_recognized_in_every_block_form(branches):
    with pytest.raises(SourceParseError) as exc_info:
        parse_source_model(f"with src as (select 1)\n{branches}\nselect 1 from base".encode())

    assert exc_info.value.reason_code is ReasonCode.JINJA_BRANCH_CTE


@pytest.mark.parametrize(
    "definitions",
    [
        ", base as (select 1)\n, base as (select 2)",
        "{% if a %}\n, base as (select 1)\n, base as (select 2)\n{% endif %}",
        "{% if a %}\n, base as (select 1)\n{% endif %}\n{% if b %}\n, base as (select 2)\n{% endif %}",
        "{% if a %}\n, base as (select 1)\n{% else %}{% endif %}\n, base as (select 2)",
        "{% endif %}{% if a %}\n, base as (select 1)\n{% else %}\n, base as (select 2)\n{% endif %}",
        "{% else %}{% if a %}\n, base as (select 1)\n{% else %}\n, base as (select 2)\n{% endif %}",
        "{% elif b %}{% if a %}\n, base as (select 1)\n{% else %}\n, base as (select 2)\n{% endif %}",
        "{% for x in xs %}\n, base as (select 1)\n{% else %}\n, base as (select 2)\n{% endfor %}",
        "{% if a %}{% for x in xs %}\n, base as (select 1)\n{% else %}\n, base as (select 2)\n{% endfor %}{% endif %}",
    ],
    ids=[
        "copy-paste",
        "same-branch",
        "separate-blocks",
        "after-the-block",
        "unbalanced-endif",
        "unbalanced-else",
        "unbalanced-elif",
        "for-else",
        "for-else-inside-if",
    ],
)
def test_other_repeated_cte_names_stay_duplicate_cte_names(definitions):
    source = f"with src as (select 1)\n{definitions}\nselect 1 from base"
    first, second = [number for number, line in enumerate(source.splitlines(), 1) if "base as" in line]

    with pytest.raises(SourceParseError) as exc_info:
        parse_source_model(source.encode())

    assert (exc_info.value.reason_code, exc_info.value.cte_names, exc_info.value.message) == (
        ReasonCode.DUPLICATE_CTE_NAME,
        ("base",),
        f"CTE base is defined twice, on lines {first} and {second}",
    )


BRANCH_MESSAGE = "CTE base is defined in alternative branches of a Jinja if block"

# The common incremental-model idiom: one CTE defined in both branches, then imports outside the block.
INCREMENTAL = """{{ config(materialized='incremental') }}
with
{% if is_incremental() %}
base as (select id, ts from {{ ref('events') }} where ts > (select max(ts) from {{ this }})),
{% else %}
base as (select id, ts from {{ ref('events') }}),
{% endif %}
kinds as (select id, kind from {{ ref('lookups') }}),
labels as (select id, label from {{ ref('lookups') }})
select base.id, kinds.kind, labels.label from base join kinds using (id) join labels using (id)
"""


def test_scan_reads_each_jinja_alternative_and_reports_an_import_repeated_in_every_one(make_project):
    second_read = BRANCHED.replace(
        "{% endif %}\n", "{% endif %}\n, lookup as (select event_id from {{ ref('events') }})\n"
    )
    root = make_project(
        {"models/single.sql": BRANCHED, "models/twice.sql": second_read, "models/incremental.sql": INCREMENTAL}
    )

    assert _summary(_scan(root)) == [
        (
            "incremental.sql",
            (ReasonCode.NEEDS_COMPILED_ANALYSIS, ReasonCode.JINJA_BRANCH_CTE),
            FindingSeverity.FINDING,
            ("kinds", "labels"),
            8,
            "ref('lookups')",
            BRANCH_MESSAGE,
        ),
        (
            # `src` selects *, a shape that can't be merged, beside `lookup` in both renderings.
            "twice.sql",
            (ReasonCode.NEEDS_COMPILED_ANALYSIS, ReasonCode.JINJA_BRANCH_CTE),
            FindingSeverity.FINDING,
            ("src", "lookup"),
            1,
            "ref('events')",
            BRANCH_MESSAGE,
        ),
    ]


def test_jinja_alternatives_match_implicit_and_explicit_project_refs(make_project):
    model = """with
{% if is_incremental() %}
a as (select id from {{ ref('events') }}),
b as (select id from {{ ref('pkg', 'events') }}),
{% else %}
a as (select id from {{ ref('pkg', 'events') }}),
b as (select id from {{ ref('events') }}),
{% endif %}
select a.id from a join b using (id)
"""
    root = make_project({"models/m.sql": model}, name="pkg")

    assert _summary(_scan(root)) == [
        (
            "m.sql",
            (ReasonCode.NEEDS_COMPILED_ANALYSIS, ReasonCode.JINJA_BRANCH_CTE),
            FindingSeverity.FINDING,
            ("a", "b"),
            3,
            "ref('events')",
            "CTE a is defined in alternative branches of a Jinja if block",
        )
    ]


def test_an_import_repeated_inside_every_branch_names_each_definition_once(make_project):
    model = (
        "with\n{% if is_incremental() %}\n"
        "base as (select id, ts from {{ ref('events') }} where ts > 1),\n"
        "amounts as (select id, amount from {{ ref('events') }} where ts > 1),\n"
        "{% else %}\n"
        "base as (select id, ts from {{ ref('events') }}),\n"
        "amounts as (select id, amount::int as amount from {{ ref('events') }}),\n"
        "{% endif %}\n"
        "final as (select base.id, amounts.amount from base join amounts using (id))\n"
        "select * from final\n"
    )
    root = make_project({"models/m.sql": model})

    # Every rendering imports events twice. check never rewrites a model with a CTE in alternative branches, so
    # the lead says to merge them by hand whatever their shape (here, a cast in one rendering).
    assert _summary(_scan(root)) == [
        (
            "m.sql",
            (ReasonCode.NEEDS_COMPILED_ANALYSIS, ReasonCode.JINJA_BRANCH_CTE),
            FindingSeverity.FINDING,
            ("base", "amounts"),
            3,
            "ref('events')",
            BRANCH_MESSAGE,
        )
    ]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        # Imported twice in the incremental rendering only: a lead, but not one that fails the hook.
        (
            ("{% else %}", "labels as (select id, label from {{ ref('lookups') }}),\n{% else %}"),
            [((ReasonCode.JINJA_BRANCH_CTE,), FindingSeverity.INFO, ("base",), 4, "ref('events')", BRANCH_MESSAGE)],
        ),
        # Imported once in every rendering: the branches were read, so nothing is reported.
        (("", ""), []),
        # An alternative the parser can't read either: the information lead, as before.
        (
            (
                "base as (select id, ts from {{ ref('events') }}),\n{% endif %}",
                "base (id, ts) as (select id, ts from {{ ref('events') }}),\n{% endif %}",
            ),
            [((ReasonCode.JINJA_BRANCH_CTE,), FindingSeverity.INFO, ("base",), 4, "ref('events')", BRANCH_MESSAGE)],
        ),
        # More renderings than scan reads (2**5 here): the information lead, as before.
        (
            ("with\n", "with\n" + "{% if a %}{% else %}{% endif %}" * 4),
            [((ReasonCode.JINJA_BRANCH_CTE,), FindingSeverity.INFO, ("base",), 4, "ref('events')", BRANCH_MESSAGE)],
        ),
    ],
    ids=["one-rendering-only", "no-rendering", "unparseable-rendering", "too-many-renderings"],
)
def test_jinja_alternatives_that_do_not_all_import_twice_never_fail_the_hook(make_project, change, expected):
    old, new = change
    # Without `labels`, `lookups` is imported once in every rendering; each case adds one change to that.
    once = INCREMENTAL.replace("labels as (select id, label from {{ ref('lookups') }})\n", "").replace(
        "kinds as (select id, kind from {{ ref('lookups') }}),", "kinds as (select id, kind from {{ ref('lookups') }})"
    )
    assert old in once
    root = make_project({"models/m.sql": once.replace(old, new)})

    assert [entry[1:] for entry in _summary(_scan(root))] == expected


def test_a_jinja_branch_information_lead_names_the_branch_cte_but_reads_as_not_analyzed(make_project):
    only_once = (
        INCREMENTAL.replace("labels as (select id, label from {{ ref('lookups') }})\n", "")
        .replace("{% else %}", "labels as (select id, label from {{ ref('lookups') }}),\n{% else %}")
        .replace(
            "kinds as (select id, kind from {{ ref('lookups') }}),",
            "kinds as (select id, kind from {{ ref('lookups') }})",
        )
    )
    root = make_project({"models/m.sql": only_once})

    text = _cli("scan", "--project-dir", str(root), "--adapter", "snowflake")
    github = _cli("scan", "--project-dir", str(root), "--adapter", "snowflake", "--format", "github")
    (lead,) = json.loads(_cli("scan", "--project-dir", str(root), "--adapter", "snowflake", "--json").stdout)[
        "findings"
    ]

    assert text.stdout == (
        "models/m.sql:4: info: ref('events') appears more than once, but dbt-refmerge cannot read this model "
        f"(JINJA_BRANCH_CTE: {BRANCH_MESSAGE})\n"
    )
    assert "title=dbt-refmerge%3A model not analyzed::" in github.stdout
    assert (lead["cte_names"], lead["status"], lead["severity"]) == (["base"], "needs_compiled_analysis", "info")


def test_the_cli_fails_the_hook_on_an_import_repeated_in_every_jinja_alternative(make_project):
    root = make_project({"models/incremental.sql": INCREMENTAL})

    result = _cli("scan", "--project-dir", str(root), "--adapter", "snowflake", "--fail-on", "finding")

    assert result.exit_code == 2
    assert result.output == (
        "models/incremental.sql:8: CTEs kinds, labels import ref('lookups') however the model's Jinja if/else "
        "branches render; dbt-refmerge cannot rewrite a model that defines a CTE in alternative branches, so "
        "merge them by hand\n"
    )
    payload = json.loads(_cli("scan", "--project-dir", str(root), "--adapter", "snowflake", "--json").stdout)
    assert payload["summary"] == {"findings": 1, "info": 0, "failing": 1}
    (lead,) = payload["findings"]
    assert (lead["status"], lead["reason_codes"], lead["cte_names"]) == (
        "not_eligible",
        ["NEEDS_COMPILED_ANALYSIS", "JINJA_BRANCH_CTE"],
        ["kinds", "labels"],
    )


# ---------------------------------------------------------------- fallback precision

SELF_JOIN_BEHIND_A_PARSE_FAILURE = """with recursive tree as (select node_id, parent_id from {{ ref('nodes') }})
select child.node_id, parent.node_id as parent_node_id
from {{ ref('nodes') }} as child
join {{ ref('nodes') }} as parent on child.parent_id = parent.node_id
"""


def test_a_parse_failure_with_a_ref_repeated_across_a_plain_join_is_information_only(make_project):
    root = make_project({"models/tree.sql": SELF_JOIN_BEHIND_A_PARSE_FAILURE})

    assert _summary(_scan(root)) == [
        (
            "tree.sql",
            (ReasonCode.UNSUPPORTED_IMPORT_SHAPE,),
            FindingSeverity.INFO,
            (),
            1,
            "ref('nodes')",
            "WITH RECURSIVE unsupported",
        )
    ]
    # The pre-commit default must not fail on a model dbt-refmerge merely cannot read.
    result = _cli("scan", "--project-dir", str(root), "--adapter", "snowflake", "--fail-on", "finding")
    assert (result.exit_code, result.stdout) == (
        0,
        "models/tree.sql:1: info: ref('nodes') appears more than once, but dbt-refmerge cannot read this "
        "model (UNSUPPORTED_IMPORT_SHAPE: WITH RECURSIVE unsupported)\n",
    )


def test_the_fallback_resolves_the_upstream_through_the_manifest(tmp_path):
    from dbt_refmerge.artifacts import load_manifest

    node = {
        "resource_type": "model",
        "package_name": "p",
        "depends_on": {"nodes": ["model.p.nodes"]},
    }
    manifest = {
        "metadata": {"dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json", "dbt_version": "1.9.0"},
        "nodes": {
            "model.p.tree": {**node, "unique_id": "model.p.tree", "name": "tree", "original_file_path": "t.sql"},
            "model.p.nodes": {**node, "unique_id": "model.p.nodes", "name": "nodes", "original_file_path": "n.sql"},
        },
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    view = load_manifest(tmp_path / "manifest.json")

    finding = detect_source_duplicates(
        SELF_JOIN_BEHIND_A_PARSE_FAILURE.encode(), view, "model.p.tree", Path("t.sql"), "upper", "snowflake"
    )

    assert finding is not None
    assert (finding.upstream_unique_id, finding.severity) == ("model.p.nodes", FindingSeverity.INFO)


# ---------------------------------------------------------------- transform CTEs over an imported relation

_IMPORT = "with orders as (select order_id, customer_id, amount from {{ ref('stg_orders') }})\n"
_FINAL = "select * from orders\n"


@pytest.mark.parametrize(
    "transform",
    [
        "select customer_id, count(*) as n, sum(amount) as total from {{ ref('stg_orders') }} group by 1",
        "select o.order_id, c.name from {{ ref('stg_orders') }} o join {{ ref_customers }} c using (customer_id)",
        "select order_id from {{ ref('stg_orders') }} qualify row_number() over (partition by order_id order by amount) = 1",
        "select order_id, sum(amount) over (partition by customer_id) as running from {{ ref('stg_orders') }}",
        "select distinct customer_id from {{ ref('stg_orders') }}",
        "select max(amount) as top_amount from {{ ref('stg_orders') }}",
        "select order_id from {{ ref('stg_orders') }} where amount > 0 union all select 1",
        "select order_id from {{ ref('stg_orders') }} limit 10",
        "select o.order_id from {{ ref('stg_orders') }} o, {{ ref_other }} x",
    ],
    ids=[
        "group-by",
        "join",
        "qualify",
        "window",
        "distinct",
        "aggregate",
        "union",
        "limit",
        "comma-join",
    ],
)
def test_a_transform_cte_over_an_imported_relation_is_named_information(transform):
    raw = f"{_IMPORT}, summary as (\n  {transform}\n)\n{_FINAL}".encode()

    finding = detect_source_duplicates(raw, None, "model.p.m", Path("m.sql"), "upper", "snowflake")

    assert finding is not None
    assert (finding.reason_codes, finding.severity, finding.cte_names, finding.line, finding.relation) == (
        (ReasonCode.TRANSFORM_SHARES_UPSTREAM,),
        FindingSeverity.INFO,
        ("orders", "summary"),
        2,
        "ref('stg_orders')",
    )


_SUMMARY = ", summary as (select customer_id, count(*) as n from {{ ref('stg_orders') }} group by 1)\n"


@pytest.mark.parametrize(
    ("second_import", "code"),
    [
        ("select order_id, amount from {{ ref('stg_orders') }} where status = 'paid'", "NEEDS_COMPILED_ANALYSIS"),
        ("select order_id from {{ ref('stg_orders') }}", "NEEDS_COMPILED_ANALYSIS"),
        ("select * from {{ ref('stg_orders') }} where status = 'paid'", "NEEDS_COMPILED_ANALYSIS"),
        (
            "select * from {{ ref('stg_orders') }} where updated_at > (select max(updated_at) from {{ this }})",
            "NEEDS_COMPILED_ANALYSIS",
        ),
        (
            "select * from {{ ref('stg_orders') }} where customer_id in (select distinct k from {{ var('t') }})",
            "NEEDS_COMPILED_ANALYSIS",
        ),
        ("select o.order_id from {{ ref('stg_orders') }} as o where o.amount > 0", "NEEDS_COMPILED_ANALYSIS"),
        ("select order_id, amount::number(18, 2) as amount from {{ ref('stg_orders') }}", "NEEDS_COMPILED_ANALYSIS"),
        ("select cast(amount as int) as amount, top from {{ ref('stg_orders') }}", "NEEDS_COMPILED_ANALYSIS"),
        ("select * exclude (secret) from {{ ref('stg_orders') }} order by order_id", "UNSUPPORTED_IMPORT_SHAPE"),
    ],
    ids=[
        "filtered",
        "column-subset",
        "filtered-star",
        "incremental-subquery-filter",
        "distinct-subquery-filter",
        "aliased",
        "cast",
        "cast-and-keyword-column",
        "exclude-and-order-by",
    ],
)
def test_a_duplicate_import_next_to_a_transform_stays_a_failing_finding(second_import, code):
    raw = f"{_IMPORT}, orders_again as ({second_import})\n{_SUMMARY}{_FINAL}".encode()

    finding = detect_source_duplicates(raw, None, "model.p.m", Path("m.sql"), "upper", "snowflake")

    assert finding is not None
    assert (finding.reason_codes, finding.severity, finding.cte_names) == (
        (ReasonCode(code),),
        FindingSeverity.FINDING,
        ("orders", "orders_again"),
    )


def test_scalar_subquery_aggregate_does_not_hide_duplicate_import():
    raw = (
        b"with a as (select k from {{ ref('x') }}),\n"
        b"b as (select k, (select max(1) from {{ this }}) as m from {{ ref('x') }}),\n"
        b"c as (select k, count(*) as n from {{ ref('x') }} group by 1)\n"
        b"select * from a join b using (k) join c using (k)\n"
    )

    finding = detect_source_duplicates(raw, None, "model.p.m", Path("m.sql"), "upper", "snowflake")

    assert finding is not None
    assert (finding.reason_codes, finding.severity, finding.cte_names) == (
        (ReasonCode.NEEDS_COMPILED_ANALYSIS,),
        FindingSeverity.FINDING,
        ("a", "b"),
    )


def test_aggregate_inside_select_list_wrapper_is_informational():
    raw = (
        b"with a as (select k from {{ ref('x') }}),\n"
        b"b as (select k, coalesce(sum(amount), 0) as total from {{ ref('x') }})\n"
        b"select * from a join b using (k)\n"
    )

    finding = detect_source_duplicates(raw, None, "model.p.m", Path("m.sql"), "upper", "snowflake")

    assert finding is not None
    assert (finding.reason_codes, finding.severity, finding.cte_names) == (
        (ReasonCode.TRANSFORM_SHARES_UPSTREAM,),
        FindingSeverity.INFO,
        ("a", "b"),
    )


def test_window_inside_select_list_wrapper_is_informational():
    raw = (
        b"with a as (select k from {{ ref('x') }}),\n"
        b"b as (select k, nullif(row_number() over (partition by k order by ts), 0) as rn "
        b"from {{ ref('x') }})\n"
        b"select * from a join b using (k)\n"
    )

    finding = detect_source_duplicates(raw, None, "model.p.m", Path("m.sql"), "upper", "snowflake")

    assert finding is not None
    assert (finding.reason_codes, finding.severity, finding.cte_names) == (
        (ReasonCode.TRANSFORM_SHARES_UPSTREAM,),
        FindingSeverity.INFO,
        ("a", "b"),
    )


def test_incremental_scalar_aggregate_does_not_hide_duplicate_import():
    raw = (
        b"with a as (select id::int as id, ts from {{ ref('events') }} "
        b"{% if is_incremental() %} where ts > (select max(ts) from {{ this }}) {% endif %}),\n"
        b"b as (select id::int as id, amount from {{ ref('events') }} "
        b"{% if is_incremental() %} where ts > (select max(ts) from {{ this }}) {% endif %})\n"
        b"select a.id, a.ts, b.amount from a join b on a.id = b.id\n"
    )

    finding = detect_source_duplicates(raw, None, "model.p.m", Path("m.sql"), "upper", "snowflake")

    assert finding is not None
    assert (finding.reason_codes, finding.severity, finding.cte_names) == (
        (ReasonCode.NEEDS_COMPILED_ANALYSIS,),
        FindingSeverity.FINDING,
        ("a", "b"),
    )


@pytest.mark.parametrize(
    "conditional",
    [
        "{% if target.name == 'dev' %} limit 100 {% endif %}",
        "{% if target.name == 'dev' %} limit 100 {% else %} limit 100000 {% endif %}",
    ],
    ids=["if", "if-else"],
)
def test_conditional_limit_does_not_hide_duplicate_import(conditional):
    # Words in either branch of a Jinja if only apply in some builds, so they never make a CTE a transform.
    raw = (
        f"with a as (select k from {{{{ ref('x') }}}} {conditional}),\n"
        "b as (select k from {{ ref('x') }})\n"
        "select * from a join b using (k)\n"
    ).encode()

    finding = detect_source_duplicates(raw, None, "model.p.m", Path("m.sql"), "upper", "snowflake")

    assert finding is not None
    assert (finding.severity, finding.cte_names) == (FindingSeverity.FINDING, ("a", "b"))
    assert finding.reason_codes != (ReasonCode.TRANSFORM_SHARES_UPSTREAM,)


@pytest.mark.parametrize(
    ("clause", "suffix"),
    [
        ("JOIN", "join other as o on o.k = src.k"),
        ("GROUP", "group by k"),
        ("HAVING", "group by k having count(*) > 0"),
        ("QUALIFY", "qualify row_number() over (order by k) = 1"),
        ("WINDOW", "window w as (partition by k)"),
        ("UNION", "union all select 1"),
        ("INTERSECT", "intersect select 1"),
        ("EXCEPT", "except select 1"),
        ("MINUS", "minus select 1"),
        ("LIMIT", "limit 10"),
        ("FETCH", "fetch first 10 rows only"),
        ("PIVOT", "pivot (sum(k) for k in (1))"),
        ("UNPIVOT", "unpivot (v for k in (a, b))"),
        ("LATERAL", "lateral flatten(input => array_construct(k)) f"),
        (
            "MATCH_RECOGNIZE",
            "match_recognize (order by k measures match_number() as m one row per match pattern (x) define x as true)",
        ),
    ],
    ids=[
        "join",
        "group",
        "having",
        "qualify",
        "window",
        "union",
        "intersect",
        "except",
        "minus",
        "limit",
        "fetch",
        "pivot",
        "unpivot",
        "lateral",
        "match-recognize",
    ],
)
def test_every_top_level_transform_clause_is_informational(clause, suffix):
    raw = (
        f"with src as (select k from {{{{ ref('x') }}}}),\n"
        f"other as (select k from {{{{ ref('x') }}}} {suffix})\n"
        "select * from src join other using (k)\n"
    ).encode()

    finding = detect_source_duplicates(raw, None, "model.p.m", Path("m.sql"), "upper", "snowflake")

    assert finding is not None
    assert (finding.reason_codes, finding.severity, finding.cte_names) == (
        (ReasonCode.TRANSFORM_SHARES_UPSTREAM,),
        FindingSeverity.INFO,
        ("src", "other"),
    )


def test_two_transforms_over_one_relation_are_information_too():
    raw = (
        b"with by_day as (select order_day, count(*) as n from {{ ref('stg_orders') }} group by 1)\n"
        b", by_customer as (select customer_id, sum(amount) as total from {{ ref('stg_orders') }} group by 1)\n"
        b"select * from by_day cross join by_customer\n"
    )

    finding = detect_source_duplicates(raw, None, "model.p.m", Path("m.sql"))

    assert finding is not None
    assert (finding.reason_codes, finding.severity, finding.cte_names, finding.line) == (
        (ReasonCode.TRANSFORM_SHARES_UPSTREAM,),
        FindingSeverity.INFO,
        ("by_day", "by_customer"),
        1,
    )


@pytest.mark.parametrize(
    ("unmergeable_import", "detail"),
    [
        (
            "select order_id, amount::number(18, 2) as amount from {{ ref('stg_orders') }}",
            "orders_again computes amount::number(18, 2) as amount",
        ),
        (
            "select order_id, upper(status) as status from {{ ref('stg_orders') }}",
            "orders_again computes upper(status) as status",
        ),
        (
            "select o.order_id from {{ ref('stg_orders') }} as o",
            "orders_again reads its relation through the alias o",
        ),
        ("select * from {{ ref('stg_orders') }}", "orders_again selects *"),
    ],
    ids=["cast", "function", "alias", "star"],
)
def test_two_imports_check_cannot_merge_as_written_stay_a_failing_finding_that_says_why(unmergeable_import, detail):
    raw = f"{_IMPORT}, orders_again as ({unmergeable_import})\n{_FINAL}".encode()

    finding = detect_source_duplicates(raw, None, "model.p.m", Path("m.sql"), "upper", "snowflake")

    assert finding is not None
    assert (
        finding.reason_codes,
        finding.severity,
        finding.status,
        finding.cte_names,
        finding.line,
        finding.relation,
        finding.detail,
    ) == (
        (ReasonCode.NEEDS_COMPILED_ANALYSIS,),
        FindingSeverity.FINDING,
        FindingStatus.NOT_ELIGIBLE,
        ("orders", "orders_again"),
        1,
        "ref('stg_orders')",
        detail,
    )


def test_a_star_except_import_is_an_import_not_a_set_operation():
    raw = (
        b"with a as (select k from {{ ref('x') }})\n"
        b", b as (select * except (secret) from {{ ref('x') }})\n"
        b", c as (select k from {{ ref('x') }} except distinct select k from {{ ref('y') }})\n"
        b"select 1\n"
    )
    model = parse_source_model(raw, dialect="bigquery")

    finding = detect_source_duplicates(raw, None, "model.p.m", Path("m.sql"), "lower", "bigquery")

    assert finding is not None
    assert (finding.reason_codes, finding.cte_names) == ((ReasonCode.NEEDS_COMPILED_ANALYSIS,), ("a", "b"))
    assert [is_transform_cte(model, cte) for cte in model.ctes] == [False, False, True]


def test_a_transform_next_to_two_plain_imports_does_not_hide_the_duplicate():
    raw = (
        _IMPORT
        + ", orders_again as (select order_id, amount from {{ ref('stg_orders') }})\n"
        + ", summary as (select count(*) as n from {{ ref('stg_orders') }})\n"
        + _FINAL
    ).encode()

    finding = detect_source_duplicates(raw, None, "model.p.m", Path("m.sql"))

    assert finding is not None
    assert (finding.reason_codes, finding.severity, finding.cte_names) == (
        (ReasonCode.NEEDS_COMPILED_ANALYSIS,),
        FindingSeverity.FINDING,
        ("orders", "orders_again"),
    )


def test_a_duplicate_check_cannot_merge_outranks_a_transform_on_another_relation():
    raw = (
        b"with a as (select k from {{ ref('x') }})\n"
        b", a_sum as (select count(*) as n from {{ ref('x') }})\n"
        b", b as (select k from {{ ref('y') }})\n"
        b", b_again as (select k::int as k from {{ ref('y') }})\n"
        b"select 1\n"
    )

    finding = detect_source_duplicates(raw, None, "model.p.m", Path("m.sql"))

    assert finding is not None
    assert (finding.reason_codes, finding.cte_names, finding.relation) == (
        (ReasonCode.NEEDS_COMPILED_ANALYSIS,),
        ("b", "b_again"),
        "ref('y')",
    )


def test_a_select_star_import_with_a_transform_gets_both_leads(make_project):
    # The column-pruning lead used to replace the shared-upstream lead, which is why the reported
    # small repro showed only UNUSED_IMPORT_COLUMNS.
    body = (
        "with a as (select * from {{ ref('x') }})\n"
        ", b as (\n   select k, count(*) as n\n   from {{ ref('x') }}\n   group by 1\n)\n"
        "select a.k, b.n from a join b on a.k = b.k\n"
    )
    root = make_project({"models/m.sql": body})

    # In line order within the file.
    assert _summary(_scan(root)) == [
        ("m.sql", (ReasonCode.UNUSED_IMPORT_COLUMNS,), FindingSeverity.FINDING, ("a",), 1, "ref('x')", ""),
        ("m.sql", (ReasonCode.TRANSFORM_SHARES_UPSTREAM,), FindingSeverity.INFO, ("a", "b"), 2, "ref('x')", ""),
    ]


def test_text_output_lists_information_after_every_lead_that_fails_the_hook(make_project):
    transform = "with a as (select k from {{ ref('x') }})\n, b as (select distinct k from {{ ref('x') }})\nselect 1\n"
    duplicate = "with a as (select k from {{ ref('y') }})\n, b as (select k, v from {{ ref('y') }})\nselect 1\n"
    root = make_project({"models/a_info.sql": transform, "models/b_dup.sql": duplicate, "models/c_info.sql": transform})

    result = _cli("scan", "--project-dir", str(root), "--adapter", "snowflake", "--fail-on", "finding")

    assert result.exit_code == 2
    assert [line.split(":")[0] for line in result.stdout.splitlines()] == [
        "models/b_dup.sql",
        "models/a_info.sql",
        "models/c_info.sql",
    ]
    assert [" info: " in line for line in result.stdout.splitlines()] == [False, True, True]


def test_information_never_fails_scan_and_reads_as_info(make_project):
    transform = "with a as (select k from {{ ref('x') }})\n, b as (select distinct k from {{ ref('x') }})\nselect 1\n"
    root = make_project({"models/info.sql": transform})

    text = _cli("scan", "--project-dir", str(root), "--adapter", "snowflake", "--fail-on", "finding")
    github = _cli("scan", "--project-dir", str(root), "--adapter", "snowflake", "--format", "github")
    payload = json.loads(_cli("scan", "--project-dir", str(root), "--adapter", "snowflake", "--json").stdout)

    assert (text.exit_code, text.stdout) == (
        0,
        "models/info.sql:2: info: CTEs a, b all read ref('x'), but not all as plain imports; nothing to merge\n",
    )
    assert github.stdout.startswith("::notice file=")
    assert "title=dbt-refmerge%3A shared upstream::" in github.stdout
    assert payload["summary"] == {"findings": 1, "info": 1, "failing": 0}
    assert payload["findings"][0]["severity"] == "info"

    (root / "models" / "dup.sql").write_text(
        "with a as (select k from {{ ref('y') }})\n, b as (select k::int as k from {{ ref('y') }})\nselect 1\n"
    )
    failing = _cli("scan", "--project-dir", str(root), "--adapter", "snowflake", "--fail-on", "finding")
    assert failing.exit_code == 2
    assert failing.stdout.splitlines()[0] == (
        "models/dup.sql:1: CTEs a, b import ref('y'), but check can't merge them as written "
        "(b computes k::int as k); merge them by hand"
    )


# ---------------------------------------------------------------- leading-comma, one-line CTE lists

LEADING_COMMA = """{{ config(materialized='table') }}

with orders as (select * from {{ ref('stg_orders') }})
, customers as (select * from {{ ref('stg_customers') }})
, order_lines as (select order_id, line_amount from {{ ref('stg_order_lines') }})
, order_totals as (select order_id, sum(line_amount) as total from order_lines group by 1)
, orders_dated as (select order_id, ordered_at from {{ ref('stg_orders') }})
, final as (
    select
        orders.order_id
      , customers.customer_name
      , orders_dated.ordered_at
      , order_totals.total
    from orders
    join customers on orders.customer_id = customers.customer_id
    join orders_dated on orders.order_id = orders_dated.order_id
    join order_totals on orders.order_id = order_totals.order_id
)
select order_id, customer_name, ordered_at, total from final
"""

LEADING_COMMA_PLAIN = """with orders as (select order_id, customer_id from {{ ref('stg_orders') }})
, customers as (select customer_id, customer_name from {{ ref('stg_customers') }})
, orders_dated as (select order_id, ordered_at from {{ ref('stg_orders') }})
select orders.order_id, customers.customer_name, orders_dated.ordered_at
from orders
join customers on orders.customer_id = customers.customer_id
join orders_dated on orders.order_id = orders_dated.order_id
"""


def test_leading_comma_one_line_cte_lists_split_into_every_cte():
    model = parse_source_model(LEADING_COMMA.encode(), fold_unquoted="upper", dialect="snowflake")

    assert [(cte.identifier.source_text, cte.ref_call is not None) for cte in model.ctes] == [
        ("orders", False),
        ("customers", False),
        ("order_lines", True),
        ("order_totals", False),
        ("orders_dated", True),
        ("final", False),
    ]


def test_scan_leads_for_a_leading_comma_project(make_project):
    root = make_project({"models/fct_orders.sql": LEADING_COMMA, "models/dim_orders.sql": LEADING_COMMA_PLAIN})

    assert _summary(_scan(root)) == [
        (
            "dim_orders.sql",
            (ReasonCode.NEEDS_COMPILED_ANALYSIS,),
            FindingSeverity.FINDING,
            ("orders", "orders_dated"),
            1,
            "ref('stg_orders')",
            "",
        ),
        # Narrowing `orders` to the columns it's used for makes it a plain import beside `orders_dated`: one
        # lead for the pair, and the pruning lead keeps only `customers`, which imports another relation.
        (
            "fct_orders.sql",
            (ReasonCode.NEEDS_COMPILED_ANALYSIS, ReasonCode.UNUSED_IMPORT_COLUMNS),
            FindingSeverity.FINDING,
            ("orders", "orders_dated"),
            3,
            "ref('stg_orders')",
            "",
        ),
        (
            "fct_orders.sql",
            (ReasonCode.UNUSED_IMPORT_COLUMNS,),
            FindingSeverity.FINDING,
            ("customers",),
            4,
            "ref('stg_customers')",
            "",
        ),
    ]


# ---------------------------------------------------------------- every lead is actionable


def test_every_lead_names_a_line_and_the_relation_involved(make_project):
    root = make_project(
        {
            "models/branch.sql": BRANCHED.replace(
                "{% endif %}\n", "{% endif %}\n, again as (select 1 from {{ ref('events') }})\n"
            ),
            "models/fallback.sql": SELF_JOIN_BEHIND_A_PARSE_FAILURE,
            "models/fct_orders.sql": LEADING_COMMA,
            "models/dim_orders.sql": LEADING_COMMA_PLAIN,
            "models/source_dup.sql": (
                "with a as (select k from {{ source('raw', 'events') }})\n"
                ", b as (select k, count(*) as n from {{ source('raw', 'events') }} group by 1)\n"
                "select 1\n"
            ),
            "models/semantic.sql": SEMANTIC_VIEW_LONG,
        }
    )

    findings = _scan(root)

    assert {code for f in findings for code in f.reason_codes} == {
        ReasonCode.JINJA_BRANCH_CTE,
        ReasonCode.UNSUPPORTED_IMPORT_SHAPE,
        ReasonCode.NEEDS_COMPILED_ANALYSIS,
        ReasonCode.UNUSED_IMPORT_COLUMNS,
        ReasonCode.TRANSFORM_SHARES_UPSTREAM,
    }
    for finding in findings:
        assert finding.line >= 1 and finding.relation, finding
        # CTE names, or else the parser's reason for having none.
        assert finding.cte_names or finding.detail, finding


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ("ref('m')", "ref('m')"),
        ("ref('pkg', 'm')", "ref('pkg', 'm')"),
        ("ref('m', v=2)", "ref('m', v=2)"),
        ("ref('m', version='3')", "ref('m', v='3')"),
        ("source('raw', 'events')", "source('raw', 'events')"),
    ],
)
def test_describe_call_reads_like_the_source(call, expected):
    model = parse_source_model(f"with a as (select k from {{{{ {call} }}}}) select 1".encode())
    (cte,) = model.ctes
    assert cte.ref_call is not None
    assert describe_call(cte.ref_call) == expected


# ---------------------------------------------------------------- every transform word counts

# One clause per transform word, each the only transform word in its CTE.
_CLAUSE_EXAMPLES = {
    "JOIN": "join {{ ref('y') }} using (k)",
    "GROUP": "group by k",
    "HAVING": "having k > 1",
    "QUALIFY": "qualify k = 1",
    "WINDOW": "window w as (partition by k)",
    "UNION": "union all select 1",
    "INTERSECT": "intersect select 1",
    "EXCEPT": "except select 1",
    "MINUS": "minus select 1",
    "LIMIT": "limit 10",
    "FETCH": "fetch first 10 rows only",
    "PIVOT": "pivot (sum(v) for k in (1, 2))",
    "UNPIVOT": "unpivot (v for k in (c1, c2))",
    "LATERAL": ", lateral flatten(input => v)",
    "MATCH_RECOGNIZE": "match_recognize (partition by k pattern (a) define a as true)",
}


def _second_cte_is_a_transform(body: str) -> bool:
    model = parse_source_model(f"with a as (select k from {{{{ ref('x') }}}}), b as ({body}) select 1".encode())
    return is_transform_cte(model, model.ctes[1])


def test_every_transform_clause_has_an_example():
    assert set(_CLAUSE_EXAMPLES) == set(_TRANSFORM_CLAUSES)


@pytest.mark.parametrize("word", sorted(_TRANSFORM_CLAUSES))
def test_each_transform_clause_alone_makes_a_cte_a_transformation(word):
    base = "select k, v from {{ ref('x') }} as t"
    assert not _second_cte_is_a_transform(f"{base} where k > 0")
    assert _second_cte_is_a_transform(f"{base} {_CLAUSE_EXAMPLES[word]}")


@pytest.mark.parametrize("function", sorted(_AGGREGATE_FUNCTIONS))
def test_each_aggregate_function_alone_makes_a_cte_a_transformation(function):
    assert not _second_cte_is_a_transform(f"select k, {function.lower()} as v from {{{{ ref('x') }}}}")
    assert _second_cte_is_a_transform(f"select k, {function.lower()}(v) as n from {{{{ ref('x') }}}}")
