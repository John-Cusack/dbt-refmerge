"""Smoke test: scan stays fast on a project the size of a large production one (synthetic models)."""

import time

from dbt_refmerge.config import AppConfig
from dbt_refmerge.orchestrator import RefmergeService, ScanRequest

MODELS = 1_000
# Generous for slow CI runners: about 3 s locally. A regression to per-model quadratic work blows through it.
BUDGET_SECONDS = 30.0


def _model(index: int) -> str:
    upstream = f"stg_{index % 97}"
    return (
        "{{ config(materialized='table', tags=['finance']) }}\n\n"
        f"with orders as (select * from {{{{ ref('{upstream}') }}}})\n"
        f", customers as (select customer_id, customer_name from {{{{ ref('dim_{index % 13}') }}}})\n"
        f", daily as (\n    select order_day, count(*) as n\n    from {{{{ ref('{upstream}') }}}}\n    group by 1\n)\n"
        ", recent as (\n    select order_id, order_day from orders\n"
        "    {% if is_incremental() %} where updated_at > (select max(updated_at) from {{ this }}) {% endif %}\n)\n"
        ", final as (\n"
        "    select\n"
        "        orders.order_id\n"
        "      , customers.customer_name -- the display name (not the legal one)\n"
        "      , daily.n\n"
        "    from orders\n"
        "    join customers on orders.customer_id = customers.customer_id\n"
        "    join daily on orders.order_day = daily.order_day\n"
        "    join recent on orders.order_id = recent.order_id\n"
        "    where orders.note <> 'it\\'s ('\n"
        ")\n"
        "select order_id, customer_name, n from final\n"
    )


def test_scan_of_a_thousand_models_stays_fast(make_project):
    root = make_project({f"models/area_{i % 20}/model_{i}.sql": _model(i) for i in range(MODELS)})
    config = AppConfig(project_dir=root, adapter="snowflake")

    started = time.perf_counter()
    findings = RefmergeService().scan(ScanRequest(config=config)).findings
    elapsed = time.perf_counter() - started

    assert len({f.source_path for f in findings}) == MODELS  # every model is a lead, so none was skipped
    assert elapsed < BUDGET_SECONDS, f"scan of {MODELS} models took {elapsed:.1f}s"
