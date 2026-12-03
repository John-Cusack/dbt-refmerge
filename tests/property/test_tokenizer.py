"""Property tests: parens, quotes and comment markers inside strings, comments and Jinja comments never move
the CTE boundaries of a well-formed model. Each generated model must split into exactly its two CTEs, at the
exact bytes they were written, with the second still read as an import."""

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from dbt_refmerge.source import parse_source_model

# Characters that confuse a naive scanner. Jinja opening delimiters are left out of SQL strings and comments:
# Jinja is rendered before SQL is read, so they open a Jinja tag wherever they appear, in dbt as here.
_TRICKY = ["(", ")", "'", '"', "`", "--", "/*", "*/", "{#", "#}", "//", "#", "$$", "\\", ";", ",", " ", "x", "\n"]
payload = st.lists(st.sampled_from(_TRICKY), max_size=12).map("".join)


def _no_jinja(text: str) -> str:
    return text.replace("{", "").replace("}", "")


def _sql_string(text: str, backslash: bool) -> str:
    body = _no_jinja(text)
    if backslash:
        body = body.replace("\\", "\\\\").replace("'", "\\'")
    else:
        body = body.replace("'", "''")
    return f"'{body}'"


def _quoted_identifier(text: str) -> str:
    return '"' + _no_jinja(text).replace('"', '""').replace("\n", " ") + '"'


def _line_comment(text: str, marker: str = "--") -> str:
    return f"{marker} {_no_jinja(text).replace(chr(10), ' ')}\n"


def _block_comment(text: str) -> str:
    # PostgreSQL nests block comments, so an inner "/*" would leave the comment open there.
    return "/* " + _no_jinja(text).replace("*/", "* /").replace("/*", "/ *") + " */"


def _jinja_comment(text: str) -> str:
    return "{# " + text.replace("#}", "# }") + " #}"


_SECOND_CTE = "b as (select k, v from {{ ref('x') }})"


def _model(string_literal: str, comments: list[str], identifier: str) -> tuple[str, str]:
    """A two-CTE model, and the exact text of its first CTE."""
    first, second, third = comments
    first_cte = f"a as (select k, {string_literal} as {identifier} from {{{{ ref('x') }}}})"
    sql = f"{first}with {first_cte}\n{second}, {_SECOND_CTE} {third}\nselect a.k, b.v from a join b on a.k = b.k\n"
    return sql, first_cte


def _assert_splits(generated: tuple[str, str], dialect: str | None) -> None:
    sql, first_cte = generated
    data = sql.encode()
    model = parse_source_model(data, dialect=dialect)

    def text(span) -> str:
        return data[span.start_byte : span.end_byte].decode()

    # Exactly two CTEs, each spanning exactly the text it was written as.
    assert [text(cte.cte_span) for cte in model.ctes] == [first_cte, _SECOND_CTE]
    # The second is still a plain import of ref('x') with both its columns.
    second = model.ctes[1]
    assert second.ref_call is not None and second.ref_call.name == "x"
    assert [p.output_identifier.source_text for p in second.projections] == ["k", "v"]
    # The main query's references to both CTEs are found after the list.
    assert sorted(ref.cte_identity.value for ref in model.downstream_refs) == ["a", "b"]


def _comments(texts: list[str], extra_markers: tuple[str, ...] = ()) -> list[str]:
    makers = [_line_comment, _block_comment, _jinja_comment] + [
        (lambda text, marker=marker: _line_comment(text, marker)) for marker in extra_markers
    ]
    return [makers[i % len(makers)](text) for i, text in enumerate(texts)]


@given(payload, st.lists(payload, min_size=3, max_size=3), payload, st.integers(0, 2))
@settings(max_examples=300)
@pytest.mark.parametrize("dialect", [None, "postgres", "duckdb", "trino", "athena"])
def test_quote_doubling_dialects_split_well_formed_models(dialect, text, comment_texts, identifier_text, rotate):
    comments = _comments(comment_texts[rotate:] + comment_texts[:rotate])
    _assert_splits(_model(_sql_string(text, backslash=False), comments, _quoted_identifier(identifier_text)), dialect)


@given(payload, st.lists(payload, min_size=3, max_size=3), payload, st.integers(0, 3))
@settings(max_examples=300)
def test_snowflake_splits_well_formed_models(text, comment_texts, identifier_text, rotate):
    # Snowflake strings escape with a backslash, and `//` starts a comment.
    comments = _comments(comment_texts[rotate % 3 :] + comment_texts[: rotate % 3], ("//",))
    literal = _sql_string(text, backslash=True) if rotate % 2 else "$$" + text.replace("$", "") + "$$"
    if "{" in literal or "}" in literal:
        literal = _sql_string(text, backslash=True)
    _assert_splits(_model(literal, comments, _quoted_identifier(identifier_text)), "snowflake")


@given(payload, st.lists(payload, min_size=3, max_size=3))
@settings(max_examples=200)
def test_bigquery_splits_well_formed_models(text, comment_texts):
    comments = _comments(comment_texts, ("#",))
    _assert_splits(_model(_sql_string(text, backslash=True), comments, "`v`"), "bigquery")


@given(payload, st.from_regex(r"[a-z_]{0,4}", fullmatch=True))
@settings(max_examples=200)
def test_postgres_dollar_quoted_strings_split(text, tag):
    body = _no_jinja(text).replace("$", "")
    _assert_splits(_model(f"${tag}${body}${tag}$", ["", "", ""], "v"), "postgres")


def _triple_quoted(text: str, quote: str) -> str:
    # BigQuery escapes with a backslash; a quote may stand alone, but three in a row would end the string.
    body = _no_jinja(text).replace("\\", "\\\\").replace(quote, "\\" + quote)
    return quote * 3 + body + quote * 3


@given(payload, st.lists(payload, min_size=3, max_size=3), st.sampled_from(["'", '"']))
@settings(max_examples=200)
def test_bigquery_triple_quoted_strings_split(text, comment_texts, quote):
    _assert_splits(_model(_triple_quoted(text, quote), _comments(comment_texts, ("#",)), "`v`"), "bigquery")


@given(payload, st.sampled_from(["postgres", "duckdb", "materialize"]), st.sampled_from(["E", "e"]))
@settings(max_examples=200)
def test_postgres_escape_strings_split(text, dialect, prefix):
    literal = prefix + _sql_string(text, backslash=True)
    _assert_splits(_model(literal, ["", "", ""], "v"), dialect)


@given(payload, st.sampled_from(["[]", "{}", "()", "<>", "!!", "##", "~~"]), st.sampled_from(["q", "Q", "nq", "Nq"]))
@settings(max_examples=200)
def test_oracle_q_quoted_strings_split(text, delimiters, prefix):
    opening, closing = delimiters
    body = _no_jinja(text).replace(closing + "'", closing + " '")  # the only sequence that ends the string
    if opening == "{":
        body = " " + body  # `{#` or `{%` would open a Jinja tag, in dbt as here
    _assert_splits(_model(f"{prefix}'{opening}{body}{closing}'", ["", "", ""], '"V"'), "oracle")
