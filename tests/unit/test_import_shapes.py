"""One import model for scan's leads and column pruning: the import shapes behind 0.4.0's remaining
``UNSUPPORTED_IMPORT_SHAPE`` leads, refs in comments, conditional CTE bodies, disabled models and duplicate CTE
names. Every model here is synthetic."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dbt_refmerge.analyze import FindingSeverity, FindingStatus
from dbt_refmerge.cli import app
from dbt_refmerge.config import AppConfig
from dbt_refmerge.domain import ReasonCode
from dbt_refmerge.orchestrator import RefmergeService, ScanRequest
from dbt_refmerge.pruning import plan_pruning
from dbt_refmerge.source import (
    cte_relation,
    has_unsupported_duplicate_candidates,
    is_transform_cte,
    model_enabled_in_file,
    parse_source_model,
)

NCA = ReasonCode.NEEDS_COMPILED_ANALYSIS
UNUSED = ReasonCode.UNUSED_IMPORT_COLUMNS
FINDING, INFO = FindingSeverity.FINDING, FindingSeverity.INFO
RUN_CHECK, BY_HAND = FindingStatus.NEEDS_COMPILED_ANALYSIS, FindingStatus.NOT_ELIGIBLE

# The reported repros, by their names in the report. T2, T3, T7 and T11 are the controls that already behaved.
CORPUS = {
    "t01_two_star_imports": (
        "with a as (select * from {{ ref('x') }})\n, b as (select * from {{ ref('x') }})\n"
        "select a.k from a join b on a.k = b.k\n"
    ),
    "t02_two_column_imports": (
        "with a as (select k, v from {{ ref('x') }})\n, b as (select k, w from {{ ref('x') }})\n"
        "select a.v, b.w from a join b on a.k = b.k\n"
    ),
    "t03_incremental_filter": (
        "with a as (select k, v from {{ ref('x') }}\n {% if is_incremental() %}\n"
        " where v > (select max(v) from {{ this }})\n {% endif %}\n)\n"
        ", b as (select k, w from {{ ref('x') }})\nselect a.v, b.w from a join b on a.k = b.k\n"
    ),
    "t04_table_alias": (
        "with a as (select c.k, c.v from {{ ref('x') }} as c)\n, b as (select k, w from {{ ref('x') }})\n"
        "select a.v, b.w from a join b on a.k = b.k\n"
    ),
    "t05_cast": (
        "with a as (select k, v::date as d from {{ ref('x') }})\n, b as (select k, w from {{ ref('x') }})\n"
        "select a.d, b.w from a join b on a.k = b.k\n"
    ),
    "t06_literal_and_different_predicates": (
        "with a as (select k, 'A' as kind from {{ ref('x') }} where t = 'a')\n"
        ", b as (select k, 'B' as kind from {{ ref('x') }} where t = 'b')\n"
        "select * from a union all select * from b\n"
    ),
    "t07_jinja_value_in_predicate": (
        "{% set pid = var('pid') %}\nwith a as (select k from {{ ref('x') }} where p = '{{ pid }}')\n"
        ", b as (select k from {{ ref('x') }} where p = 'other')\nselect a.k from a join b on a.k = b.k\n"
    ),
    "t08_ref_in_a_comment": (
        "with a as (\n   select t.k\n   from {{ this }} as t\n   -- left join {{ ref('x') }} as c on t.k = c.k\n)\n"
        ", b as (select k from {{ ref('x') }})\nselect a.k from a join b on a.k = b.k\n"
    ),
    "t09_disabled": (
        "{{ config(enabled = false) }}\nwith a as (select k from {{ ref('x') }})\n"
        ", b as (select k, v from {{ ref('x') }})\nselect a.k, b.v from a join b on a.k = b.k\n"
    ),
    "t10_duplicate_cte_name": (
        "with a as (select k from {{ ref('x') }})\n, a as (select k from {{ ref('x') }})\nselect k from a\n"
    ),
    "t11_leading_comment": (
        "with a as (\n /* explain */\n select k, v from {{ ref('x') }}\n)\n"
        ", b as (select k, w from {{ ref('x') }})\nselect a.v, b.w from a join b on a.k = b.k\n"
    ),
    "t12_transform_inside_jinja_if": (
        "{% set rel = adapter.get_relation(database=target.database, schema=target.schema, identifier='y') %}\n"
        "with a as (select k, v from {{ ref('x') }})\n, b as (\n   {% if rel %}\n   select f.k, c.v\n"
        "   from {{ rel }} as f\n   join {{ ref('x') }} as c on f.k = c.k\n"
        "   qualify row_number() over (partition by f.k order by c.v) = 1\n   {% else %}\n"
        "   select null as k, null as v\n   {% endif %}\n)\nselect * from a join b on a.k = b.k\n"
    ),
    "t13_function_call": (
        "with a as (select k, coalesce(v, 0) as v from {{ ref('x') }})\n, b as (select k, w from {{ ref('x') }})\n"
        "select a.v, b.w from a join b on a.k = b.k\n"
    ),
}

# (model, reason codes, severity, status, CTEs, line, detail). On 0.4.0, T1 had two leads (UNSUPPORTED_IMPORT_SHAPE
# and UNUSED_IMPORT_COLUMNS), T4, T5, T6, T8, T12 and T13 were failing UNSUPPORTED_IMPORT_SHAPE findings, T9 was a
# NEEDS_COMPILED_ANALYSIS finding, and T10 was UNSUPPORTED_IMPORT_SHAPE with no CTE names.
EXPECTED = [
    ("t01_two_star_imports", (NCA, UNUSED), FINDING, RUN_CHECK, ("a", "b"), 1, ""),
    ("t02_two_column_imports", (NCA,), FINDING, RUN_CHECK, ("a", "b"), 1, ""),
    ("t03_incremental_filter", (NCA,), FINDING, RUN_CHECK, ("a", "b"), 1, ""),
    ("t04_table_alias", (NCA,), FINDING, BY_HAND, ("a", "b"), 1, "a reads its relation through the alias c"),
    ("t05_cast", (NCA,), FINDING, BY_HAND, ("a", "b"), 1, "a computes v::date as d"),
    ("t06_literal_and_different_predicates", (NCA,), FINDING, BY_HAND, ("a", "b"), 1, "a computes 'A' as kind"),
    ("t07_jinja_value_in_predicate", (NCA,), FINDING, RUN_CHECK, ("a", "b"), 2, ""),
    (
        "t10_duplicate_cte_name",
        (ReasonCode.DUPLICATE_CTE_NAME,),
        INFO,
        RUN_CHECK,
        ("a",),
        1,
        "CTE a is defined twice, on lines 1 and 2",
    ),
    ("t11_leading_comment", (NCA,), FINDING, RUN_CHECK, ("a", "b"), 1, ""),
    ("t12_transform_inside_jinja_if", (ReasonCode.TRANSFORM_SHARES_UPSTREAM,), INFO, BY_HAND, ("a", "b"), 3, ""),
    ("t13_function_call", (NCA,), FINDING, BY_HAND, ("a", "b"), 1, "a computes coalesce(v, 0) as v"),
]


def _corpus_project(make_project) -> Path:
    return make_project({f"models/{name}.sql": body for name, body in CORPUS.items()})


def _scan(root: Path):
    return RefmergeService().scan(ScanRequest(config=AppConfig(project_dir=root, adapter="snowflake"))).findings


def test_the_reported_repros_give_one_lead_each_with_pinned_severity_and_reason(make_project):
    findings = _scan(_corpus_project(make_project))

    assert [
        (f.source_path.stem, f.reason_codes, f.severity, f.status, f.cte_names, f.line, f.detail) for f in findings
    ] == EXPECTED


def test_the_repros_read_as_text_say_what_to_do(make_project):
    root = _corpus_project(make_project)

    result = CliRunner().invoke(app, ["scan", "--project-dir", str(root), "--adapter", "snowflake"])
    lines = {line.split(":")[0].split("/")[-1]: line.split(": ", 1)[1] for line in result.stdout.splitlines()}

    assert lines["t01_two_star_imports.sql"] == (
        "CTEs a, b import ref('x') and can select only needed columns; run dbt-refmerge check to prove narrowing "
        "and merging them"
    )
    assert lines["t05_cast.sql"] == (
        "CTEs a, b import ref('x'), but check can't merge them as written (a computes v::date as d); merge them by hand"
    )


def test_imports_scan_cannot_read_say_to_merge_by_hand(make_project):
    unreadable = CORPUS["t02_two_column_imports"].replace(
        "select k, w from {{ ref('x') }}", "select k, w from {{ ref('x') }} order by k"
    )
    root = make_project({"models/m.sql": unreadable})

    result = CliRunner().invoke(app, ["scan", "--project-dir", str(root), "--adapter", "snowflake"])

    assert (
        result.stdout
        == "models/m.sql:1: CTEs a, b import ref('x') in a shape dbt-refmerge cannot merge; merge them by hand\n"
    )


def test_a_narrowed_duplicate_lead_is_titled_as_a_duplicate_import(make_project):
    root = make_project({"models/m.sql": CORPUS["t01_two_star_imports"]})

    result = CliRunner().invoke(
        app, ["scan", "--project-dir", str(root), "--adapter", "snowflake", "--format", "github"]
    )

    assert "title=dbt-refmerge%3A duplicate import CTEs::" in result.stdout


def test_the_lead_for_imports_check_cannot_merge_fails_the_hook_like_the_control(make_project):
    root = make_project(
        {"models/t05.sql": CORPUS["t05_cast"], "models/t06.sql": CORPUS["t06_literal_and_different_predicates"]}
    )

    result = CliRunner().invoke(app, ["scan", "--project-dir", str(root), "--adapter", "snowflake", "--json"])
    payload = json.loads(result.stdout)

    assert payload["summary"] == {"findings": 2, "info": 0, "failing": 2}
    assert [f["status"] for f in payload["findings"]] == ["not_eligible", "not_eligible"]


# ---------------------------------------------------------------- the import model


@pytest.mark.parametrize(
    ("body", "kinds", "alias", "blocker"),
    [
        ("select k, v as w, v w2 from {{ ref('x') }}", ["column", "column", "column"], None, None),
        ("select * from {{ ref('x') }} where t", ["star"], None, "selects *"),
        ("select c.* from {{ ref('x') }} c", ["star"], "c", "selects *"),
        ("select * exclude (s), k from {{ ref('x') }}", ["star", "column"], None, "selects *"),
        (
            "select c.k, c.v as w from {{ ref('x') }} as c",
            ["qualified", "qualified"],
            "c",
            "reads its relation through the alias c",
        ),
        ("select k from {{ ref('x') }} as c where c.k > 0", ["column"], "c", "reads its relation through the alias c"),
        ("select x.k from {{ ref('x') }}", ["derived"], None, "computes x.k"),
        ("select t. from {{ ref('x') }} t", ["derived"], "t", "computes t."),
        ("select c.k from {{ ref('x') }} as d", ["derived"], "d", "computes c.k"),
        ("select null as k, true, false from {{ ref('x') }}", ["derived"] * 3, None, "computes null as k"),
        (
            "select extract(year from d) as y from {{ ref('x') }}",
            ["derived"],
            None,
            "computes extract(year from d) as y",
        ),
        ("select k, 'A' as kind from {{ ref('x') }}", ["column", "derived"], None, "computes 'A' as kind"),
        (
            "select k, case when v > 0 then 'positive value' else 'other' end as bucket from {{ ref('x') }}",
            ["column", "derived"],
            None,
            "computes case when v > 0 then 'positive value'...",
        ),
        ("select k, from {{ ref('x') }}", ["column"], None, None),
        ("select k /* key */, v from {{ ref('x') }}", ["column", "column"], None, "has a comment between its columns"),
    ],
    ids=[
        "columns",
        "star",
        "alias-star",
        "star-modifier-and-column",
        "qualified",
        "aliased-plain-column",
        "qualifier-is-not-the-alias",
        "qualifier-without-column",
        "qualifier-is-another-name",
        "literal-words",
        "from-inside-a-function",
        "literal",
        "long-expression",
        "trailing-comma",
        "comment-between-columns",
    ],
)
def test_an_import_is_read_into_one_shape(body, kinds, alias, blocker):
    (cte,) = parse_source_model(f"with a as ({body}) select 1".encode()).ctes

    shape = cte.import_shape
    assert shape is not None
    assert ([c.kind for c in shape.columns], shape.alias and shape.alias.source_text, shape.blocker) == (
        kinds,
        alias,
        blocker,
    )
    # check and fix rewrite only an import with nothing in the way.
    assert (cte.ref_call is not None) is (blocker is None)


@pytest.mark.parametrize(
    "body",
    [
        "select k from {{ ref('x') }} order by k",
        "select k from {{ ref('x') }} at(offset => -60)",
        "select k from {{ ref('x') }} as",
        "select k from {{ ref('x') }} as 'c'",
        "select k from {{ ref('x') }} join {{ ref('y') }} using (k)",
        "select k, {{ more_columns() }} from {{ ref('x') }}",
        "select k, {{ more_columns() }}, v from {{ ref('x') }}",
        "select {{ col }} as k from {{ ref('x') }}",
        "select top 10 k from {{ ref('x') }}",
        "select all k from {{ ref('x') }}",
        "select as struct k from {{ ref('x') }}",
        "select k from ({{ ref('x') }})",
        "select from {{ ref('x') }}",
    ],
    ids=[
        "order-by",
        "time-travel",
        "as-at-the-end",
        "string-alias",
        "join",
        "jinja-after-a-trailing-comma",
        "jinja-column",
        "jinja-expression",
        "top",
        "all",
        "as-struct",
        "parenthesized-relation",
        "no-columns",
    ],
)
def test_a_body_that_is_not_select_columns_from_a_relation_has_no_import_shape(body):
    (cte,) = parse_source_model(f"with a as ({body}) select 1".encode()).ctes

    assert (cte.import_shape, cte.ref_call) == (None, None)


def test_a_wildcard_that_scan_cannot_read_as_an_import_is_not_narrowed():
    raw = b"with a as (select * from {{ ref('x') }} order by k) select k from a"

    assert plan_pruning(parse_source_model(raw), "postgres") == ()


def test_a_wildcard_that_cannot_be_narrowed_names_the_wildcard():
    # The final query's own wildcard means no consumer names its columns.
    raw = CORPUS["t01_two_star_imports"].replace("select a.k from", "select * from")
    findings = _scan_one(raw)

    assert [(f.reason_codes, f.status, f.detail) for f in findings] == [((NCA,), BY_HAND, "a selects *")]


def _scan_one(body: str):
    from dbt_refmerge.orchestrator import scan_model

    return scan_model(body.encode(), None, "model.p.m", Path("m.sql"), "upper", "snowflake")


# ---------------------------------------------------------------- refs that read nothing


@pytest.mark.parametrize(
    ("dialect", "hidden"),
    [
        (None, "-- left join {{ ref('x') }} as c on t.k = c.k\n"),
        (None, "/* left join {{ ref('x') }} as c on t.k = c.k */"),
        ("snowflake", "// left join {{ ref('x') }} as c on t.k = c.k\n"),
        (None, "where t.note <> '{{ ref('x') }}'"),
    ],
    ids=["line-comment", "block-comment", "snowflake-comment", "string"],
)
def test_a_ref_that_is_not_sql_is_not_a_read(dialect, hidden):
    raw = (
        f"with a as (select t.k from {{{{ this }}}} as t {hidden})\n"
        ", b as (select k from {{ ref('x') }})\nselect a.k from a join b on a.k = b.k\n"
    ).encode()
    model = parse_source_model(raw, dialect=dialect)

    assert [cte_relation(model, cte) for cte in model.ctes][0] is None
    assert not has_unsupported_duplicate_candidates(model)


def test_a_cte_that_also_reads_the_relation_through_sql_still_reads_it():
    raw = (
        b"with a as (select t.k from {{ this }} as t\n  -- an old note about {{ ref('x') }}\n"
        b"  join {{ ref('x') }} as c on t.k = c.k)\n, b as (select k from {{ ref('x') }})\nselect 1\n"
    )
    model = parse_source_model(raw)

    assert [cte_relation(model, cte) is not None for cte in model.ctes] == [True, True]


# ---------------------------------------------------------------- conditional bodies


def test_a_body_wholly_inside_a_jinja_if_is_not_an_import():
    model = parse_source_model(CORPUS["t12_transform_inside_jinja_if"].encode())

    assert [is_transform_cte(model, cte) for cte in model.ctes] == [False, True]
    assert not has_unsupported_duplicate_candidates(model)


def test_a_body_wholly_inside_a_jinja_if_without_else_is_not_an_import():
    raw = (
        b"with a as (select k from {{ ref('x') }})\n"
        b", b as ({% if var('on') %} select k, v from {{ ref('x') }} {% endif %})\nselect 1\n"
    )

    assert [f.reason_codes for f in _scan_one(raw.decode())] == [(ReasonCode.TRANSFORM_SHARES_UPSTREAM,)]


def test_a_jinja_if_around_a_whole_cte_does_not_hide_its_transform():
    raw = (
        "with a as (select k from {{ ref('x') }})\n"
        "{% if is_incremental() %}\n, b as (select k, count(*) as n from {{ ref('x') }} group by 1)\n{% endif %}\n"
        "select 1\n"
    )

    assert [(f.reason_codes, f.cte_names, f.line) for f in _scan_one(raw)] == [
        ((ReasonCode.TRANSFORM_SHARES_UPSTREAM,), ("a", "b"), 3)
    ]


def test_a_conditional_clause_in_a_static_body_is_still_not_evidence():
    raw = (
        "with a as (select k from {{ ref('x') }})\n"
        ", b as (select k from {{ ref('x') }} {% if var('dedupe') %} qualify k = 1 {% endif %})\nselect 1\n"
    )

    assert [f.reason_codes for f in _scan_one(raw)] == [(ReasonCode.UNSUPPORTED_IMPORT_SHAPE,)]


# ---------------------------------------------------------------- disabled models


@pytest.mark.parametrize(
    ("config", "enabled"),
    [
        ("{{ config(enabled=false) }}", False),
        ("{{config( materialized = 'table' ,enabled  =  False )}}", False),
        ("{{- config(enabled=false) -}}", False),
        ("{{ config({'enabled': false}) }}", False),
        ('{{ config(**{"enabled": False}) }}', False),
        ("{{ config(materialized='view') }}\n{{ config(enabled=false) }}", False),
        ("{{ config(enabled=true) }}\n{{ config(enabled=false) }}", False),
        ("{% if var('x') %}{{ config(enabled=true) }}{% endif %}\n{{ config(enabled=false) }}", True),
        ("{{ config(enabled=false) }}\n{{ config(enabled=true) }}", True),
        ("{{ config(enabled=false) }}\n{{ config(materialized='view') }}", False),
        ("{{ config(enabled=true) }}", True),
        ("{{ config(enabled=0) }}", True),
        ("{{ config(enabled=FALSE) }}", True),
        ("{{ config(enabled=var('on', false)) }}", True),
        ("{{ config(enabled=target.name == 'prod') }}", True),
        ("{{ config({key: false}) }}", True),
        ("{{ config(settings) }}", True),
        ("{{ config(**settings) }}", True),
        ("{{ config(*settings) }}", True),
        ("{{ config(enabled=false) ~ '' }}", True),
        ("{{ config(x)(enabled=false) }}", True),
        ("{{ config(enabled=false }}", True),
        ("{% if target.name == 'dev' %}{{ config(enabled=false) }}{% endif %}", True),
        ("{% for x in [1] %}{{ config(enabled=false) }}{% endfor %}", True),
        ("{% set header %}{{ config(enabled=false) }}{% endset %}", True),
        ("{% macro m() %}{{ config(enabled=false) }}{% endmacro %}", True),
        ("{% endif %}{{ config(enabled=false) }}", True),
        ("{% if var('x') %}{{ config(materialized='view') }}{% endif %}", None),
        ("{{ config(materialized='view', tags=['a']) }}", None),
        ("{{ config({'materialized': 'view'}) }}", None),
        ("{# {{ config(enabled=false) }} #}", None),
        ("{{ config(enabled=false)", None),
    ],
    ids=[
        "literal",
        "spacing-and-False",
        "whitespace-control",
        "dict",
        "dict-kwargs",
        "second-config",
        "false-after-true",
        "false-after-a-conditional-true",
        "true-after-false",
        "false-then-other-settings",
        "true",
        "zero",
        "upper-case-name",
        "var",
        "expression",
        "dict-with-a-variable-key",
        "computed-mapping",
        "computed-kwargs",
        "computed-args",
        "not-a-call",
        "call-of-a-call",
        "unparseable",
        "inside-if",
        "inside-for",
        "inside-set-block",
        "inside-macro",
        "after-a-stray-endif",
        "other-settings-inside-if",
        "other-settings",
        "other-settings-in-a-dict",
        "jinja-comment",
        "unterminated",
    ],
)
def test_a_model_disables_itself_only_with_a_literal_false_that_is_sure_to_run_last(config, enabled):
    assert model_enabled_in_file(f"{config}\nselect 1\n".encode()) is enabled


def test_scan_skips_a_disabled_model_and_reads_one_enabled_by_jinja(make_project):
    enabled_by_var = CORPUS["t09_disabled"].replace("enabled = false", "enabled = var('on', false)")
    root = make_project({"models/off.sql": CORPUS["t09_disabled"], "models/maybe.sql": enabled_by_var})

    assert [(f.source_path.name, f.reason_codes) for f in _scan(root)] == [("maybe.sql", (NCA,))]
