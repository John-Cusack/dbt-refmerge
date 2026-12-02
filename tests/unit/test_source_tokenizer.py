"""The masked-SQL tokenizer lexes each dialect's strings and comments, so their contents never reach the CTE
splitter. Regressions for Snowflake models whose parens balanced but did not split."""

import pytest

from dbt_refmerge.adapters import ADAPTER_SPECS
from dbt_refmerge.analyze import FindingSeverity
from dbt_refmerge.config import AppConfig
from dbt_refmerge.domain import ReasonCode
from dbt_refmerge.errors import SourceParseError
from dbt_refmerge.orchestrator import RefmergeService, ScanRequest
from dbt_refmerge.source import parse_source_model, tokenize_masked


def _names(sql: str, dialect: str | None) -> list[str]:
    return [cte.identifier.source_text for cte in parse_source_model(sql.encode(), dialect=dialect).ctes]


def _two_imports(predicate: str) -> str:
    return (
        f"with a as (select k from {{{{ ref('x') }}}} where {predicate})\n"
        ", b as (select k, v from {{ ref('x') }})\n"
        "select a.k, b.v from a join b on a.k = b.k\n"
    )


SNOWFLAKE_BACKSLASH = _two_imports("note <> 'it\\'s (pending'")
SNOWFLAKE_DOLLARS = _two_imports("note <> $$it's (pending$$")
SNOWFLAKE_SLASHES = (
    "with a as (select k from {{ ref('x') }}) // first import (see\n"
    ", b as (select k, v from {{ ref('x') }})\n"
    "select a.k, b.v from a join b on a.k = b.k\n"
)


@pytest.mark.parametrize("sql", [SNOWFLAKE_BACKSLASH, SNOWFLAKE_DOLLARS], ids=["backslash-quote", "dollar-string"])
def test_snowflake_strings_hide_their_parens(sql):
    assert _names(sql, "snowflake") == ["a", "b"]
    # Read with quote-doubling rules alone, the string swallows a paren: the reported parse failure.
    with pytest.raises(SourceParseError, match="unbalanced CTE parens"):
        parse_source_model(sql.encode())


def test_snowflake_double_slash_comment_hides_its_paren():
    assert _names(SNOWFLAKE_SLASHES, "snowflake") == ["a", "b"]
    # Read without `//` comments, the second import silently went missing.
    assert _names(SNOWFLAKE_SLASHES, None) == ["a"]


def test_scan_finds_the_snowflake_duplicate_behind_a_backslash_escape(make_project):
    root = make_project({"models/m.sql": SNOWFLAKE_BACKSLASH})

    findings = RefmergeService().scan(ScanRequest(config=AppConfig(project_dir=root, adapter="snowflake"))).findings

    assert [(f.reason_codes, f.severity, f.cte_names, f.relation) for f in findings] == [
        ((ReasonCode.NEEDS_COMPILED_ANALYSIS,), FindingSeverity.FINDING, ("a", "b"), "ref('x')")
    ]


@pytest.mark.parametrize(
    ("dialect", "predicate"),
    [
        ("postgres", "note <> $$it's (pending$$"),
        ("postgres", "note <> $body$ ) $other$ ( $body$"),
        ("postgres", "note <> 'C:\\' and k > (1)"),
        ("redshift", "note <> 'it\\'s (pending'"),
        ("bigquery", 'note <> "it\\"s (pending"'),
        ("databricks", "note <> 'it\\'s (pending'"),
    ],
)
def test_other_dialects_lex_their_own_strings(dialect, predicate):
    assert _names(_two_imports(predicate), dialect) == ["a", "b"]


def test_bigquery_hash_comment_hides_its_paren():
    sql = "with a as (select k from {{ ref('x') }}) # see (notes\n, b as (select k from {{ ref('x') }}) select 1"
    assert _names(sql, "bigquery") == ["a", "b"]


@pytest.mark.parametrize("dialect", sorted({spec.sqlglot_dialect for spec in ADAPTER_SPECS.values()}))
def test_every_adapter_dialect_tokenizes_a_plain_model(dialect):
    assert _names(_two_imports("v = 'x'"), dialect) == ["a", "b"]


@pytest.mark.parametrize(
    ("dialect", "text", "kinds"),
    [
        ("snowflake", "$$a$$ $1", ["string", "space", "punct", "punct"]),
        ("postgres", "$t$a$t$ $1", ["string", "space", "punct", "punct"]),
        ("postgres", "a$b$", ["word"]),
        ("snowflake", "'unterminated \\", ["string"]),
        ("snowflake", "'unterminated", ["string"]),
        (None, "'a\\' b'", ["string", "space", "word", "string"]),
    ],
    ids=["snowflake-$$", "postgres-tag", "dollar-in-word", "trailing-backslash", "unterminated", "ansi-backslash"],
)
def test_token_kinds(dialect, text, kinds):
    assert [token.kind for token in tokenize_masked(text, dialect)] == kinds
