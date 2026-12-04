"""Smoke test: scan stays fast on a project the size of a large production one (synthetic models)."""

import sys
import time
from collections.abc import Callable

import pytest

from dbt_refmerge.config import AppConfig
from dbt_refmerge.orchestrator import RefmergeService, ScanRequest

MODELS = 1_000
AREAS = 20
REFERENCE_ITERATIONS = 1_000_000
REFERENCE_RUNS = 3
# Since scan parses each model once, local CPython 3.12 measured best-of-three ratios of 16 to 27 (it was
# 32 to 44 when every model was parsed twice); 64 gives over 2x headroom, while a 3x scan slowdown exceeds
# the normalized budget.
NORMALIZED_BUDGET_MULTIPLIER = 64.0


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


def _properties(area: int) -> str:
    """One properties file per folder, describing its models; every tenth sets ``enabled``, which scan reads."""
    entries = "".join(
        f"  - name: model_{i}\n    description: one synthetic model\n"
        + ("    config:\n      enabled: true\n" if i % 10 == 0 else "")
        + "    columns:\n      - name: order_id\n        data_tests: [not_null, unique]\n"
        for i in range(area, MODELS, AREAS)
    )
    return f"version: 2\nmodels:\n{entries}"


def _reference_workload() -> int:
    result = 0
    for value in range(REFERENCE_ITERATIONS):
        result = (result + value * 17) % 1_000_003
    return result


def _best_elapsed(run: Callable[[], object]) -> float:
    elapsed = []
    for _ in range(REFERENCE_RUNS):
        started = time.perf_counter()
        run()
        elapsed.append(time.perf_counter() - started)
    return min(elapsed)


def _tracing() -> bool:
    """Whether a tracer such as coverage is active. It slows the measured package but not the reference loop
    (the test file isn't measured), so the ratio means nothing there; the other CI lanes time it untraced."""
    monitoring = getattr(sys, "monitoring", None)
    return sys.gettrace() is not None or (
        monitoring is not None and monitoring.get_tool(monitoring.COVERAGE_ID) is not None
    )


def test_scan_of_a_thousand_models_stays_fast(make_project):
    if _tracing():
        pytest.skip("timing is not comparable under a coverage tracer")
    root = make_project(
        {
            "dbt_project.yml": "name: p\nprofile: p\nmodels:\n  p:\n    +materialized: view\n    area_0:\n      +enabled: true\n",
            **{f"models/area_{i % AREAS}/model_{i}.sql": _model(i) for i in range(MODELS)},
            **{f"models/area_{area}/_properties.yml": _properties(area) for area in range(AREAS)},
        }
    )
    config = AppConfig(project_dir=root, adapter="snowflake")

    def scan_once():
        findings = RefmergeService().scan(ScanRequest(config=config)).findings
        assert len({f.source_path for f in findings}) == MODELS

    reference_elapsed = _best_elapsed(_reference_workload)
    scan_elapsed = _best_elapsed(scan_once)

    assert scan_elapsed < NORMALIZED_BUDGET_MULTIPLIER * reference_elapsed, (
        f"scan/reference ratio was {scan_elapsed / reference_elapsed:.1f}; "
        f"budget multiplier is {NORMALIZED_BUDGET_MULTIPLIER:.1f}"
    )
