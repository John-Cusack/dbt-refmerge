"""Scan's leads never describe one group of imports two ways, and agree with what check would do with it.

Run over the reported repros and over generated models that combine the import shapes behind them.
"""

from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from dbt_refmerge.analyze import Finding, FindingStatus
from dbt_refmerge.domain import ReasonCode
from dbt_refmerge.errors import RefmergeError
from dbt_refmerge.orchestrator import scan_model
from dbt_refmerge.pruning import plan_pruning
from dbt_refmerge.rewrite import apply_edits
from dbt_refmerge.source import has_unsupported_duplicate_candidates, parse_source_model

from .test_import_shapes import CORPUS

# Bodies of CTEs that read ref('x'), each giving a column k.
SHAPES = [
    "select * from {{ ref('x') }}",
    "select * from {{ ref('x') }} where k > 0",
    "select t.* from {{ ref('x') }} t",
    "select k, v from {{ ref('x') }}",
    "select k, w from {{ ref('x') }} where t = 'b'",
    "select c.k, c.v from {{ ref('x') }} as c",
    "select k, v::date as d from {{ ref('x') }}",
    "select k, 'A' as kind from {{ ref('x') }} where t = 'a'",
    "select k, coalesce(v, 0) as v from {{ ref('x') }}",
    "select k from {{ ref('x') }} order by k",
    "select k, count(*) as n from {{ ref('x') }} group by 1",
    "select t.k from {{ this }} as t\n  -- left join {{ ref('x') }} as c on t.k = c.k\n",
    "{% if var('on') %} select f.k from {{ var('rel') }} as f join {{ ref('x') }} as c on f.k = c.k"
    " qualify row_number() over (partition by f.k order by c.v) = 1 {% else %} select null as k {% endif %}",
]

DUPLICATE_CODES = {ReasonCode.NEEDS_COMPILED_ANALYSIS, ReasonCode.UNSUPPORTED_IMPORT_SHAPE}


def _model(bodies: list[str], other_import: bool, root_star: bool) -> str:
    names = [f"c{idx}" for idx in range(len(bodies))]
    ctes = [f"{name} as (\n  {body}\n)" for name, body in zip(names, bodies, strict=True)]
    if other_import:
        ctes.append("y0 as (select * from {{ ref('y') }})")
        names.append("y0")
    joins = "".join(f" join {name} on c0.k = {name}.k" for name in names[1:])
    columns = "*" if root_star else ", ".join(f"{name}.k as k{idx}" for idx, name in enumerate(names))
    return "with " + ",\n".join(ctes) + f"\nselect {columns} from c0{joins}\n"


def _assert_consistent(source: str, dialect: str) -> None:
    raw = source.encode()
    leads = scan_model(raw, None, "model.p.m", Path("m.sql"), "lower", dialect)
    group_leads = [f for f in leads if DUPLICATE_CODES.intersection(f.reason_codes)]
    pruning_leads = [f for f in leads if f.reason_codes == (ReasonCode.UNUSED_IMPORT_COLUMNS,)]

    # One lead per group: no CTE is named by a duplicate-import lead and by a column-pruning lead.
    named = [name for lead in group_leads + pruning_leads for name in lead.cte_names]
    assert len(named) == len(set(named)), leads
    # A lead that says to merge by hand says why, and one that says to run check has nothing in its way.
    for lead in group_leads:
        if ReasonCode.JINJA_BRANCH_CTE in lead.reason_codes:
            continue
        unreadable = ReasonCode.UNSUPPORTED_IMPORT_SHAPE in lead.reason_codes
        assert (lead.status is FindingStatus.NOT_ELIGIBLE) is (bool(lead.detail) or unreadable), lead
    _assert_check_agrees(raw, dialect, group_leads)


def _assert_check_agrees(raw: bytes, dialect: str, group_leads: list[Finding]) -> None:
    """check prunes, then refuses a model with a duplicate it can't merge as written. scan says to run check
    exactly when that refusal won't happen."""
    try:
        model = parse_source_model(raw, dialect=dialect)
    except RefmergeError:
        return
    prunings = plan_pruning(model, dialect)
    narrowed = parse_source_model(apply_edits(raw, tuple(p.edit for p in prunings)), dialect=dialect)
    refused = has_unsupported_duplicate_candidates(narrowed)
    runs_check = any(lead.status is FindingStatus.NEEDS_COMPILED_ANALYSIS for lead in group_leads)
    assert refused is (bool(group_leads) and not runs_check), group_leads


@pytest.mark.parametrize("name", sorted(CORPUS))
@pytest.mark.parametrize("dialect", ["snowflake", "postgres"])
def test_the_reported_repros_have_consistent_leads(name, dialect):
    _assert_consistent(CORPUS[name], dialect)


@given(
    st.lists(st.sampled_from(SHAPES), min_size=2, max_size=3),
    st.booleans(),
    st.booleans(),
    st.sampled_from(["snowflake", "postgres", "bigquery"]),
)
@settings(max_examples=300, deadline=None)
def test_generated_import_combinations_have_consistent_leads(bodies, other_import, root_star, dialect):
    _assert_consistent(_model(bodies, other_import, root_star), dialect)
