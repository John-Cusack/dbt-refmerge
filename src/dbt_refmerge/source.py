"""Source frontend: decode, Jinja masking, CTE splitting, import parsing. Safety kernel."""

from __future__ import annotations

import functools
import hashlib
import re
from dataclasses import dataclass, field
from typing import Literal

from jinja2 import Environment
from jinja2 import nodes as _jnodes

from dbt_refmerge.adapters import FoldRule, fold_identity
from dbt_refmerge.domain import (
    Identifier,
    IdentifierIdentity,
    ImportColumn,
    ImportShape,
    JinjaSpan,
    Projection,
    ReasonCode,
    RefCall,
    SourceCTE,
    SourceSpan,
)
from dbt_refmerge.errors import SourceParseError

SENTINEL_PREFIX = "__r"
SENTINEL_SUFFIX = "__"


def _sentinel_name(counter: int) -> str:
    return f"{SENTINEL_PREFIX}{counter}{SENTINEL_SUFFIX}"


def make_identifier(source_text: str, quoted: bool, fold_unquoted: FoldRule = "lower") -> Identifier:
    # strip surrounding quotes for value but keep identity rules
    value = source_text
    if quoted and len(source_text) >= 2 and source_text[0] in ('"', "`") and source_text[-1] == source_text[0]:
        quote = source_text[0]
        value = source_text[1:-1].replace(quote * 2, quote)
    return Identifier(
        source_text=source_text,
        value=value,
        quoted=quoted,
        identity=IdentifierIdentity(fold_identity(value, quoted, fold_unquoted)),
    )


@dataclass(frozen=True)
class DecodedSource:
    original_bytes: bytes
    text: str
    had_bom: bool
    newline_style: str  # "lf" | "crlf" | "mixed" | "none"
    char_to_byte: tuple[int, ...]  # byte offset of each char index; len = len(text)+1


def decode_source(data: bytes) -> DecodedSource:
    had_bom = data.startswith(b"\xef\xbb\xbf")
    body = data[3:] if had_bom else data
    try:
        text = body.decode("utf-8")  # strict
    except UnicodeDecodeError as exc:
        raise SourceParseError(ReasonCode.INTERNAL_ERROR, f"invalid UTF-8 source: {exc}") from exc
    # newline detection
    has_crlf = "\r\n" in text
    without_crlf = text.replace("\r\n", "")
    has_lf = "\n" in without_crlf
    has_cr = "\r" in without_crlf
    if has_crlf and (has_lf or has_cr):
        style = "mixed"
    elif has_crlf:
        style = "crlf"
    elif has_lf or has_cr:
        style = "lf"
    else:
        style = "none"
    # char -> byte table
    table: list[int] = []
    offset = 3 if had_bom else 0
    for ch in text:
        table.append(offset)
        offset += len(ch.encode("utf-8"))
    table.append(offset)
    return DecodedSource(
        original_bytes=data,
        text=text,
        had_bom=had_bom,
        newline_style=style,
        char_to_byte=tuple(table),
    )


def byte_span_of(decoded: DecodedSource, start_char: int, end_char: int) -> SourceSpan:
    return SourceSpan(start_byte=decoded.char_to_byte[start_char], end_byte=decoded.char_to_byte[end_char])


# ---------------------------------------------------------------- Jinja scanner

_JINJA_ENV = Environment(autoescape=False)  # noqa: S701 -- parse-only; never rendered


@dataclass
class MaskedSource:
    decoded: DecodedSource
    masked_bytes: bytes
    masked_text: str
    jinja_spans: list[JinjaSpan]
    ref_calls: dict[str, RefCall]  # sentinel identifier -> call


_SIMPLE_CALL_RE = re.compile(
    r"""\s*(ref|source)\(\s*'([^'\\]+)'\s*(,\s*'([^'\\]+)')?\s*\)\s*""",
    flags=re.DOTALL,
)


def _parse_simple_call(inner: str) -> tuple[str, tuple[str | int, ...], dict[str, str | int]] | None:
    """Fast path for the overwhelmingly common single-quoted literal forms.

    Returns None for anything else (double quotes, kwargs, expressions), in
    which case the caller falls back to the Jinja AST parser. Only accepts
    full-string matches, so behavior agrees with the AST path by construction.
    """
    if '"' in inner or "=" in inner:
        return None
    match = _SIMPLE_CALL_RE.fullmatch(inner)
    if match is None:
        return None
    func, first, _, second = match.groups()
    if func == "source":
        if second is None:
            return None
        return func, (first, second), {}
    return func, (first,) if second is None else (first, second), {}


def _parse_literal_call(inner: str) -> tuple[str, tuple[str | int, ...], dict[str, str | int]] | None:
    """Return (func_name, args, kwargs) for a ref()/source() call whose arguments are all constants."""
    fast = _parse_simple_call(inner)
    if fast is not None:
        return fast
    try:
        template = _JINJA_ENV.parse("{{ " + inner + " }}")
    except Exception:
        return None
    # Invariant: the scanner ends an expression at its first "}}", so `inner` never contains one and
    # a template that parses is a single {{ }} holding a single expression.
    output = template.body[0]
    assert isinstance(output, _jnodes.Output) and len(template.body) == len(output.nodes) == 1
    call = output.nodes[0]
    if not (isinstance(call, _jnodes.Call) and isinstance(call.node, _jnodes.Name)):
        return None
    if call.node.name not in ("ref", "source") or call.dyn_args is not None or call.dyn_kwargs is not None:
        return None  # *args / **kwargs are runtime values
    args = [a.value for a in call.args if isinstance(a, _jnodes.Const) and isinstance(a.value, (str, int))]
    kwargs = {
        kw.key: kw.value.value
        for kw in call.kwargs
        if isinstance(kw.value, _jnodes.Const) and isinstance(kw.value.value, (str, int))
    }
    if len(args) != len(call.args) or len(kwargs) != len(call.kwargs):
        return None
    return call.node.name, tuple(args), kwargs


def _interpret_ref_call(
    func: str, args: tuple[str | int, ...], kwargs: dict[str, str | int], span: SourceSpan
) -> RefCall | None:
    names = [a for a in args if isinstance(a, str)]
    if len(names) != len(args) or any(isinstance(value, bool) for value in kwargs.values()):
        return None  # a bool version would group with its int twin (True == 1)
    if func == "source":
        # dbt's source() takes exactly (source_name, table_name) and no kwargs.
        if len(names) != 2 or kwargs:
            return None
        return RefCall(kind="source", package=None, name=names[1], source_name=names[0], version=None, span=span)
    # ref(name) or ref(package, name) with at most one of version= / v=. dbt reads `version or v` and
    # ignores other kwargs, but a project can override ref(): anything else is not a literal call.
    if len(names) not in (1, 2) or not names[-1] or len(kwargs) > 1 or not set(kwargs) <= {"version", "v"}:
        return None
    return RefCall(
        kind="ref",
        package=names[0] if len(names) == 2 else None,
        name=names[-1],
        source_name=None,
        # dbt resolves `version or v`, so 0 and "" mean unversioned.
        version=next(iter(kwargs.values()), None) or None,
        span=span,
    )


def _strip_whitespace_control(inner: str) -> str:
    """Drop Jinja's `{{-` / `{{+` / `-}}` markers from an expression's inner text.

    They only strip template whitespace around the tag, which the rewriter never edits: the tag's
    span still covers the markers, and an import's ref sits strictly inside its CTE body.
    """
    if inner[:1] in ("-", "+"):
        inner = inner[1:]
    if inner[-1:] == "-":
        inner = inner[:-1]
    return inner


_TAG_OPEN = re.compile(r"\{[{%#]")
_TAG_CLOSE = {"{{": "}}", "{%": "%}", "{#": "#}"}
_TAG_KIND: dict[str, Literal["expression", "statement", "comment", "raw"]] = {
    "{{": "expression",
    "{%": "statement",
    "{#": "comment",
}
# Jinja accepts whitespace control on both raw tags: {%- raw %}, {% raw +%}, {%- endraw -%}, ...
_RAW_OPEN_INNER = re.compile(r"[-+]?\s*raw\s*[-+]?")
_RAW_CLOSE = re.compile(r"\{%[-+]?\s*endraw\s*[-+]?%}")
_STRING_TOKEN = re.compile(r"'[^'\\]*(?:\\.[^'\\]*)*'" + r'|"[^"\\]*(?:\\.[^"\\]*)*"', re.DOTALL)
_SENTINEL_LIKE = re.compile(r"__r\d+__")


def _find_tag_close(text: str, tag: str, pos: int) -> int:
    """Index of the delimiter closing ``tag``, or -1. Like Jinja's lexer, a string literal inside an
    expression or statement is one token, so a "}}" or "%}" inside it does not close the tag."""
    close = _TAG_CLOSE[tag]
    if tag == "{#":
        return text.find(close, pos)
    while pos < len(text):
        char = text[pos]
        if char in "'\"":
            string = _STRING_TOKEN.match(text, pos)
            if string is None:
                return -1  # unterminated string: the tag never closes
            pos = string.end()
        elif text.startswith(close, pos):
            return pos
        else:
            pos += 1
    return -1


def mask_jinja(decoded: DecodedSource, *, reject_sentinel_names: bool = True) -> MaskedSource:
    """Blank every Jinja tag, keeping newlines, and write a sentinel over each literal ref()/source().

    ``reject_sentinel_names=False`` skips the refusal of SQL that spells a sentinel, for callers that only
    count the literal calls and never parse the masked SQL.
    """
    text = decoded.text
    masked_chars = list(text)
    jinja_spans: list[JinjaSpan] = []
    ref_calls: dict[str, RefCall] = {}
    in_tag = [False] * len(text)
    pos = 0
    while (opening := _TAG_OPEN.search(text, pos)) is not None:
        start, tag = opening.start(), opening.group()
        kind = _TAG_KIND[tag]
        close = _find_tag_close(text, tag, start + 2)
        if close == -1:
            raise SourceParseError(ReasonCode.INTERNAL_ERROR, f"unterminated Jinja {kind}")
        inner = text[start + 2 : close]
        pos = close + 2
        if tag == "{%" and _RAW_OPEN_INNER.fullmatch(inner):
            raw_close = _RAW_CLOSE.search(text, pos)
            if raw_close is None:
                raise SourceParseError(ReasonCode.INTERNAL_ERROR, "unterminated raw block")
            pos, kind = raw_close.end(), "raw"
        span = byte_span_of(decoded, start, pos)
        jinja_spans.append(
            JinjaSpan(span=span, kind=kind, text=decoded.original_bytes[span.start_byte : span.end_byte])
        )
        for j in range(start, pos):
            in_tag[j] = True
            if masked_chars[j] not in ("\n", "\r"):
                masked_chars[j] = " "
        parsed = _parse_literal_call(_strip_whitespace_control(inner)) if tag == "{{" else None
        call = _interpret_ref_call(*parsed, span) if parsed is not None else None
        if call is None:
            continue
        sentinel = _sentinel_name(len(ref_calls))
        # The shortest literal call, {{ref('m')}}, is 12 chars; a sentinel is 13 from the 10**7th call.
        if len(sentinel) > pos - start:  # pragma: no cover -- needs 10**7 calls in one file
            continue  # left blank: a dynamic expression, so never an import
        masked_chars[start : start + len(sentinel)] = sentinel
        ref_calls[sentinel] = call
    # Refuse SQL that already spells a sentinel: it could be read as another CTE's ref(). Only text outside
    # Jinja tags counts (masked chars differ from the original there, or are blanks written over tags).
    sql_only = "".join(" " if span_char else char for char, span_char in zip(text, in_tag, strict=True))
    if reject_sentinel_names and _SENTINEL_LIKE.search(sql_only):
        raise SourceParseError(ReasonCode.UNSUPPORTED_IMPORT_SHAPE, "SQL contains a name reserved for ref sentinels")
    masked_text = "".join(masked_chars)
    return MaskedSource(
        decoded=decoded,
        # Positional over chars, not bytes: source spans in original bytes stay authoritative.
        masked_bytes=masked_text.encode("utf-8"),
        masked_text=masked_text,
        jinja_spans=jinja_spans,
        ref_calls=ref_calls,
    )


# ---------------------------------------------------------------- Tokenizer (masked SQL, char offsets)


@dataclass(frozen=True)
class Token:
    kind: str  # "space", "comment", "string", "word" or "punct" (any other single char)
    text: str
    start: int
    end: int


@dataclass(frozen=True)
class _Lexicon:
    """One dialect's lexical rules for strings and comments.

    ``line_comments`` are the markers that start a comment running to the end of the line.
    ``backslash_quotes`` lists the string quote characters inside which a backslash escapes the next
    character. ``dollar_strings`` is "raw" for Snowflake's ``$$...$$`` and "tagged" for PostgreSQL's
    ``$tag$...$tag$``; neither escapes anything inside. ``triple_quotes`` reads BigQuery's strings between
    three single or three double quotes, ``escape_strings`` PostgreSQL's ``E'...'`` (where a backslash
    escapes), and ``q_quotes`` Oracle's ``q'[...]'`` with any delimiter.
    """

    line_comments: tuple[str, ...] = ("--",)
    backslash_quotes: str = ""
    dollar_strings: Literal["", "raw", "tagged"] = ""
    triple_quotes: bool = False
    escape_strings: bool = False
    q_quotes: bool = False


def _token_re(lexicon: _Lexicon = _Lexicon()) -> re.Pattern[str]:
    """The masked-SQL tokenizer for one dialect's lexical rules."""

    def quoted(quote: str, backslash: bool) -> str:
        q = re.escape(quote)
        if backslash:
            return rf"{q}(?:[^{q}\\]|{q}{q}|\\.)*(?:{q}|\\?\Z)"
        return rf"{q}(?:[^{q}]|{q}{q})*{q}?"

    comments = [re.escape(marker) + r"[^\n]*" for marker in sorted(lexicon.line_comments, key=len, reverse=True)]
    comments.append(r"/\*.*?\*/")
    strings = [quoted(quote, quote in lexicon.backslash_quotes) for quote in ("'", '"', "`")]
    if lexicon.dollar_strings == "raw":
        strings.insert(0, r"\$\$.*?\$\$")
    elif lexicon.dollar_strings == "tagged":
        # The tag group always takes part (possibly empty): a backreference to a group that didn't never matches.
        strings.insert(0, r"\$(?P<dollar_tag>(?:[A-Za-z_][A-Za-z0-9_]*)?)\$.*?\$(?P=dollar_tag)\$")
    if lexicon.triple_quotes:
        # Before the one-quote forms, which would read ''' as an empty string and an opening quote.
        strings[:0] = [rf"{q * 3}(?:[^{q}\\]|\\.|{q}(?!{q}{q}))*(?:{q * 3}|\\?\Z)" for q in ("'", '"')]
    if lexicon.escape_strings:
        # Before words, which would read the E as an identifier; inside a word, the word's match comes first.
        strings.insert(0, "[Ee]" + quoted("'", backslash=True))
    if lexicon.q_quotes:
        # q'[...]', q'{...}', q'(...)', q'<...>', or any other character repeated before the closing quote.
        strings.insert(
            0,
            r"[Nn]?[Qq]'(?:\[.*?\]|\{.*?\}|\(.*?\)|<.*?>|(?P<q_delimiter>[^\s\[{(<]).*?(?P=q_delimiter))'",
        )
    return re.compile(
        r"(?P<space>\s+)"
        rf"|(?P<comment>{'|'.join(comments)})"
        rf"|(?P<string>{'|'.join(strings)})"
        r"|(?P<word>__r\d+__|[A-Za-z_\u0080-\uFFFF][A-Za-z0-9_$\u0080-\uFFFF]*)"
        r"|(?P<punct>.)",
        flags=re.DOTALL,
    )


_TOKEN_RE = _token_re()


# Each warehouse's own string and comment rules, by sqlglot dialect name. Written out rather than read from
# sqlglot, whose tokenizers vary between releases and mix in other engines' rules (Athena's lists Hive's
# backslash escapes, but Athena queries run on Trino, where a backslash is an ordinary character).
# PostgreSQL standard strings, and every dialect not listed, keep a backslash literal.
_LEXICONS: dict[str, _Lexicon] = {
    "snowflake": _Lexicon(("--", "//"), "'", "raw"),
    "bigquery": _Lexicon(("--", "#"), "'\"", triple_quotes=True),
    "databricks": _Lexicon(("--",), "'\""),
    "spark": _Lexicon(("--",), "'\""),
    "redshift": _Lexicon(("--",), "'", "tagged"),
    "clickhouse": _Lexicon(("--", "#"), "'", "tagged"),
    "postgres": _Lexicon(("--",), "", "tagged", escape_strings=True),
    "duckdb": _Lexicon(("--",), "", "tagged", escape_strings=True),
    "materialize": _Lexicon(("--",), "", "tagged", escape_strings=True),
    "oracle": _Lexicon(q_quotes=True),
}


@functools.cache
def _dialect_token_re(dialect: str) -> re.Pattern[str]:
    return _token_re(_LEXICONS.get(dialect, _Lexicon()))


def tokenize_masked(masked_text: str, dialect: str | None = None) -> list[Token]:
    """Tokens of masked SQL. Without a dialect, only ``--`` and ``/* */`` comments and quote-doubling
    escapes are known; pass the sqlglot dialect to lex the warehouse's own strings and comments
    (Snowflake ``//`` comments and ``$$...$$`` strings, BigQuery triple-quoted strings, PostgreSQL ``E''``
    strings, Oracle ``q''`` strings, backslash escapes where the warehouse has them)."""
    pattern = _TOKEN_RE if dialect is None else _dialect_token_re(dialect)
    # Every char matches some group, so the tokens tile the text. lastgroup is the outermost group that
    # matched, which closes last, so a dollar-quote tag or q-quote delimiter group never names the token.
    return [
        Token(kind=m.lastgroup or "punct", text=m.group(), start=m.start(), end=m.end())
        for m in pattern.finditer(masked_text)
    ]


def _significant(tokens: list[Token]) -> list[Token]:
    return [t for t in tokens if t.kind not in ("space", "comment")]


def _is_word(tokens: list[Token], idx: int, upper: str) -> bool:
    return 0 <= idx < len(tokens) and tokens[idx].kind == "word" and tokens[idx].text.upper() == upper


def _is_punct(tokens: list[Token], idx: int, text: str) -> bool:
    return 0 <= idx < len(tokens) and tokens[idx].kind == "punct" and tokens[idx].text == text


def _identity_for_token(token: Token | None, fold_unquoted: FoldRule) -> str | None:
    """Identity of a bare, double-quoted or backtick-quoted identifier token."""
    if token is None or not (token.kind == "word" or token.text.startswith(('"', "`"))):
        return None
    return make_identifier(token.text, token.kind == "string", fold_unquoted).identity.value


# ---------------------------------------------------------------- CTE splitter


@dataclass(frozen=True)
class DownstreamRef:
    cte_identity: IdentifierIdentity
    span: SourceSpan
    has_alias: bool
    context_cte: str | None  # enclosing CTE name if inside another CTE body
    binding_ambiguous: bool = False
    star_expansion: bool = False
    multi_relation: bool = False
    unqualified_identities: frozenset[str] = frozenset()


@dataclass
class ParsedSourceModel:
    decoded: DecodedSource
    masked: MaskedSource
    tokens: list[Token]
    ctes: tuple[SourceCTE, ...]
    downstream_refs: tuple[DownstreamRef, ...]
    nested_names: frozenset[str] = frozenset()
    sentinel_to_span: dict[str, SourceSpan] = field(default_factory=dict)
    fold_unquoted: FoldRule = "lower"
    dialect: str | None = None


_MAIN_QUERY_KEYWORDS = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "TABLE", "VALUES"})
# Block tags whose body is not model SQL: `{% set x %}...{% endset %}` captures text into a variable, and
# macro and call bodies render only where they are called.
_NON_OUTPUT_BLOCK = re.compile(rb"\{%[-+]?\s*(?:(set)\s+[\w.,\s]+?[-+]?%\}|(macro|call)\b|(endset|endmacro|endcall)\b)")


def _non_output_ranges(masked: MaskedSource) -> list[tuple[int, int]]:
    """Byte ranges of the bodies of ``{% set %}`` blocks, macros and calls: SQL text that isn't the model's."""
    hidden: list[tuple[int, int]] = []
    open_blocks: list[int] = []
    for jinja in masked.jinja_spans:
        tag = _NON_OUTPUT_BLOCK.match(jinja.text) if jinja.kind == "statement" else None
        if tag is None:
            continue
        if tag.group(3) is None:
            open_blocks.append(jinja.span.end_byte)
        else:  # a stray end tag hides nothing
            hidden.append((open_blocks.pop() if open_blocks else jinja.span.start_byte, jinja.span.start_byte))
    return hidden


def parse_source_model(
    data: bytes, *, fold_unquoted: FoldRule = "lower", dialect: str | None = None
) -> ParsedSourceModel:
    """Split a model's top-level CTE list. ``dialect`` (sqlglot's name) sets how strings and comments are
    lexed; without it only ANSI ``--``/``/* */`` comments and quote-doubling escapes are known."""
    decoded = decode_source(data)
    masked = mask_jinja(decoded)
    tokens = tokenize_masked(masked.masked_text, dialect)
    sig = _significant(tokens)
    # SQL in a `{% set %}` block, macro or call body (a grant, a header, an introspection query) is not the model's
    # query, so its words never start or end the CTE list.
    if hidden := _non_output_ranges(masked):
        sig = [t for t in sig if not any(start <= decoded.char_to_byte[t.start] < end for start, end in hidden)]
    # The CTE list follows the first WITH, unless a SELECT comes first.
    with_idx = next(
        (idx for idx, tok in enumerate(sig) if tok.kind == "word" and tok.text.upper() in ("WITH", "SELECT")),
        None,
    )
    ctes: list[SourceCTE] = []
    seen_identities: dict[str, Token] = {}
    pos = len(sig) if with_idx is None or not _is_word(sig, with_idx, "WITH") else with_idx + 1
    # A main-query keyword (or the end) right after WITH or a comma ends the list: the CTEs in
    # between, if any, come from masked Jinja.
    while pos < len(sig) and not (sig[pos].kind == "word" and sig[pos].text.upper() in _MAIN_QUERY_KEYWORDS):
        name = sig[pos]
        if _is_word(sig, pos, "RECURSIVE"):
            raise SourceParseError(ReasonCode.UNSUPPORTED_IMPORT_SHAPE, "WITH RECURSIVE unsupported")
        if _identity_for_token(name, fold_unquoted) is None:
            raise SourceParseError(ReasonCode.UNSUPPORTED_IMPORT_SHAPE, f"unexpected token in CTE list: {name.text!r}")
        ident = make_identifier(name.text, name.kind == "string", fold_unquoted)
        if ident.identity.value in seen_identities:
            first = seen_identities[ident.identity.value]
            if _in_alternative_branches(masked, decoded.char_to_byte[first.start], decoded.char_to_byte[name.start]):
                raise SourceParseError(
                    ReasonCode.JINJA_BRANCH_CTE,
                    f"CTE {name.text} is defined in alternative branches of a Jinja if block",
                    cte_names=(name.text,),
                )
            first_line, second_line = (decoded.text.count("\n", 0, tok.start) + 1 for tok in (first, name))
            raise SourceParseError(
                ReasonCode.DUPLICATE_CTE_NAME,
                f"CTE {name.text} is defined twice, on lines {first_line} and {second_line}",
                cte_names=(name.text,),
            )
        seen_identities[ident.identity.value] = name
        if not (_is_word(sig, pos + 1, "AS") and _is_punct(sig, pos + 2, "(")):
            raise SourceParseError(
                ReasonCode.UNSUPPORTED_IMPORT_SHAPE,
                "expected `name AS (`; CTE column lists and materialization hints are unsupported",
            )
        depth = 0
        for close_idx in range(pos + 2, len(sig)):
            paren = sig[close_idx].text if sig[close_idx].kind == "punct" else ""
            depth += (paren == "(") - (paren == ")")
            if depth == 0:
                break
        else:
            raise SourceParseError(ReasonCode.UNSUPPORTED_IMPORT_SHAPE, "unbalanced CTE parens")
        separator = sig[close_idx + 1] if _is_punct(sig, close_idx + 1, ",") else None
        ctes.append(
            _parse_import_body(
                decoded=decoded,
                masked=masked,
                tokens=tokens,
                ident=ident,
                ordinal=len(ctes),
                cte_span=byte_span_of(decoded, name.start, sig[close_idx].end),
                body_char_range=(sig[pos + 2].end, sig[close_idx].start),
                separator_span=byte_span_of(decoded, separator.start, separator.end) if separator else None,
                fold_unquoted=fold_unquoted,
            )
        )
        if separator is None:
            break
        pos = close_idx + 2
    downstream, nested = _find_downstream_refs(decoded, sig, tuple(ctes), fold_unquoted) if ctes else ((), frozenset())
    return ParsedSourceModel(
        decoded=decoded,
        masked=masked,
        tokens=tokens,
        ctes=tuple(ctes),
        downstream_refs=downstream,
        nested_names=nested,
        fold_unquoted=fold_unquoted,
        dialect=dialect,
    )


_BRANCH_TAG = re.compile(rb"\{%[-+]?\s*(if|for|elif|else|endif|endfor)\b")


def _branch_path(masked: MaskedSource, byte_offset: int) -> dict[int, int] | None:
    """The Jinja ``if`` blocks open at ``byte_offset``, as {block number: branch number}.

    Loops are tracked to attribute their ``else`` tags, but are not alternatives. Branch 0 is an ``if``
    block's body; each ``elif``/``else`` starts the next branch. None when tags do not nest.
    """
    stack: list[tuple[int, int, bytes]] = []  # (block number, branch number, block kind), innermost last
    blocks = 0
    for jinja in masked.jinja_spans:
        if jinja.span.start_byte >= byte_offset:
            break
        tag = _BRANCH_TAG.match(jinja.text) if jinja.kind == "statement" else None
        keyword = tag.group(1) if tag else b""
        if keyword == b"if":
            stack.append((blocks, 0, b"if"))
            blocks += 1
        elif keyword == b"for":
            stack.append((blocks, 0, b"for"))
            blocks += 1
        elif keyword == b"elif":
            if not stack or stack[-1][2] != b"if":
                return None
            block, branch, kind = stack[-1]
            stack[-1] = (block, branch + 1, kind)
        elif keyword == b"else":
            if not stack:
                return None
            block, branch, kind = stack[-1]
            if kind == b"if":
                stack[-1] = (block, branch + 1, kind)
        elif keyword in (b"endif", b"endfor"):
            expected_kind = b"if" if keyword == b"endif" else b"for"
            if not stack or stack[-1][2] != expected_kind:
                return None
            stack.pop()
    return {block: branch for block, branch, kind in stack if kind == b"if"}


def _in_alternative_branches(masked: MaskedSource, first_byte: int, second_byte: int) -> bool:
    """Whether two offsets sit in different branches of one Jinja block, so at most one is ever compiled."""
    first, second = _branch_path(masked, first_byte), _branch_path(masked, second_byte)
    if first is None or second is None:
        return False
    return any(block in second and second[block] != branch for block, branch in first.items())


@dataclass(frozen=True)
class _Branch:
    start_byte: int  # the branch's content, between its opening tag and the next tag of its block
    end_byte: int
    blocks: tuple[_Block, ...]  # blocks nested in this branch


@dataclass(frozen=True)
class _Block:
    branches: tuple[_Branch, ...]  # one per if/elif/else; a loop, or an if without alternatives, has one


def _jinja_blocks(masked: MaskedSource) -> tuple[_Block, ...] | None:
    """The source's top-level Jinja ``if`` and ``for`` blocks with their branches, or None when tags don't nest.

    A loop's ``else`` stays part of the loop's one branch: it is not an alternative to the loop body.
    """
    root: list[_Block] = []
    # (kind, finished branches, current branch's start byte, current branch's nested blocks), innermost last
    stack: list[tuple[bytes, list[_Branch], int, list[_Block]]] = []
    for jinja in masked.jinja_spans:
        tag = _BRANCH_TAG.match(jinja.text) if jinja.kind == "statement" else None
        keyword = tag.group(1) if tag else b""
        if keyword in (b"if", b"for"):
            stack.append((keyword, [], jinja.span.end_byte, []))
        elif keyword in (b"elif", b"else"):
            if not stack or (keyword == b"elif" and stack[-1][0] != b"if"):
                return None
            kind, branches, start, nested = stack[-1]
            if kind == b"if":
                branches.append(_Branch(start, jinja.span.start_byte, tuple(nested)))
                stack[-1] = (kind, branches, jinja.span.end_byte, [])
        elif keyword in (b"endif", b"endfor"):
            if not stack or stack[-1][0] != keyword[3:]:
                return None
            _kind, branches, start, nested = stack.pop()
            block = _Block((*branches, _Branch(start, jinja.span.start_byte, tuple(nested))))
            (stack[-1][3] if stack else root).append(block)
    return None if stack else tuple(root)


def _blanked_ranges(blocks: tuple[_Block, ...], limit: int) -> list[list[tuple[int, int]]] | None:
    """For each way to pick one branch of every block (and of the blocks nested in the picked branches), the
    byte ranges of the branches not picked. None past ``limit`` ways."""
    ways: list[list[tuple[int, int]]] = [[]]
    for block in blocks:
        options: list[list[tuple[int, int]]] = []
        for picked in block.branches:
            others = [(b.start_byte, b.end_byte) for b in block.branches if b is not picked]
            nested = _blanked_ranges(picked.blocks, limit)
            if nested is None:
                return None
            options.extend(others + ranges for ranges in nested)
        ways = [way + option for way in ways for option in options]
        if len(ways) > limit:
            return None
    return ways


_NOT_A_LINE_BREAK = re.compile(rb"[^\r\n]")


def jinja_alternatives(data: bytes, limit: int = 16) -> tuple[bytes, ...]:
    """The source as each combination of Jinja ``if``/``elif``/``else`` branches would render it.

    Every other branch's content is blanked byte for byte, keeping line breaks, so offsets and line numbers
    are those of ``data``. Returns nothing when the source has no alternative branches, its tags don't nest,
    or it has more than ``limit`` combinations. Only ``scan`` reads these: a rewrite must keep every branch.
    """
    try:
        masked = mask_jinja(decode_source(data), reject_sentinel_names=False)
    except SourceParseError:
        return ()
    blocks = _jinja_blocks(masked)
    ways = _blanked_ranges(blocks, limit) if blocks is not None else None
    if ways is None or len(ways) < 2:
        return ()
    alternatives: list[bytes] = []
    for ranges in ways:
        rendered = bytearray(data)
        for start, end in ranges:
            rendered[start:end] = _NOT_A_LINE_BREAK.sub(b" ", data[start:end])
        alternatives.append(bytes(rendered))
    return tuple(alternatives)


# Clauses that can follow a WHERE predicate in some supported dialect. A predicate has no end
# marker, so these words (any depth) end it. Two-word entries match only as a pair, which keeps
# columns named `start`, `sort` or `cluster` usable in a predicate.
_CLAUSES_AFTER_WHERE: tuple[tuple[str, ...], ...] = (
    ("GROUP",),
    ("HAVING",),
    ("WINDOW",),
    ("QUALIFY",),
    ("ORDER",),
    ("LIMIT",),
    ("OFFSET",),
    ("FETCH",),
    ("UNION",),
    ("INTERSECT",),
    ("EXCEPT",),
    ("MINUS",),
    ("FOR",),
    ("INTO",),
    ("CONNECT", "BY"),
    ("START", "WITH"),
    ("CLUSTER", "BY"),
    ("DISTRIBUTE", "BY"),
    ("SORT", "BY"),
    ("USING", "SAMPLE"),
)

# Column shapes by which tokens are the keyword AS: `col`, `col alias`, `col AS alias`.
_COLUMN_SHAPES = ([False], [False, False], [False, True, False])
# Words that read as identifiers but are literal values, so a select item made of one is derived.
_LITERAL_WORDS = frozenset({"NULL", "TRUE", "FALSE"})


def _identifier(token: Token, fold_unquoted: FoldRule) -> Identifier:
    return make_identifier(token.text, token.kind == "string", fold_unquoted)


def _snippet(text: str, limit: int = 40) -> str:
    """``text`` on one line, cut to ``limit`` characters, for a lead's detail."""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def _import_column(
    decoded: DecodedSource, part: list[Token], alias: Identifier | None, fold_unquoted: FoldRule
) -> ImportColumn | None:
    """The kind and output name of one select-list item of an import, or None when it can't be read: an empty
    item or one that starts with ``AS``, which is what an item spelled by a Jinja expression leaves behind."""
    if not part or _is_word(part, 0, "AS"):
        return None
    span = byte_span_of(decoded, part[0].start, part[-1].end)
    as_flags = [_is_word(part, k, "AS") for k in range(len(part))]
    named = _identity_for_token(part[-1], fold_unquoted) is not None
    output = _identifier(part[-1], fold_unquoted) if named and len(part) >= 2 and as_flags[-2] else None
    if _is_punct(part, 0, "*") or (_is_punct(part, 1, ".") and _is_punct(part, 2, "*")):
        return ImportColumn(kind="star", span=span, output=None)
    qualifier = _identity_for_token(part[0], fold_unquoted) if _is_punct(part, 1, ".") else None
    column = part[2:] if qualifier is not None else part
    readable = (
        bool(column)
        and all(_identity_for_token(t, fold_unquoted) is not None for t in column)
        and not (column[0].kind == "word" and column[0].text.upper() in _LITERAL_WORDS)
    )
    if readable and [_is_word(column, k, "AS") for k in range(len(column))] in _COLUMN_SHAPES:
        if qualifier is None:
            return ImportColumn(kind="column", span=span, output=_identifier(column[-1], fold_unquoted))
        if alias is not None and qualifier == alias.identity.value:
            return ImportColumn(kind="qualified", span=span, output=_identifier(column[-1], fold_unquoted))
    return ImportColumn(kind="derived", span=span, output=output)


def _parse_import_body(
    *,
    decoded: DecodedSource,
    masked: MaskedSource,
    tokens: list[Token],
    ident: Identifier,
    ordinal: int,
    cte_span: SourceSpan,
    body_char_range: tuple[int, int],
    separator_span: SourceSpan | None,
    fold_unquoted: FoldRule,
) -> SourceCTE:
    """Read `SELECT columns FROM <literal ref> [[AS] alias] [WHERE predicate]` into the CTE's import shape.

    Anything else has no import shape. ``ref_call`` and ``projections`` are set only when the shape has no
    blocker: every column a bare `col`, `col alias` or `col AS alias`, no from-alias, and no comment that
    can't move with a column.
    """
    body_start, body_end = body_char_range
    body_span = byte_span_of(decoded, body_start, body_end)
    in_body = [t for t in tokens if body_start <= t.start and t.end <= body_end]
    sig = _significant(in_body)
    not_an_import = SourceCTE(
        identifier=ident,
        ordinal=ordinal,
        cte_span=cte_span,
        body_span=body_span,
        select_list_span=body_span,
        separator_span=separator_span,
        ref_call=None,
        projections=(),
        predicate_source_span=None,
    )
    # The first FROM outside parentheses: `extract(year from d)` is a derived column.
    from_idx, depth = 0, 0
    for idx, t in enumerate(sig):
        depth += _is_punct(sig, idx, "(") - _is_punct(sig, idx, ")")
        if depth == 0 and t.kind == "word" and t.text.upper() == "FROM":
            from_idx = idx
            break
    columns = sig[1:from_idx]
    relation_token = sig[from_idx + 1] if from_idx and from_idx + 1 < len(sig) else None
    ref_call = masked.ref_calls.get(relation_token.text) if relation_token and relation_token.kind == "word" else None
    # `select top 10 *`, `select distinct`, `select all`, BigQuery's `select as struct`: not a column list.
    top_n = _is_word(columns, 0, "TOP") and len(columns) > 1 and (columns[1].text == "(" or columns[1].text.isdigit())
    if (
        ref_call is None
        or not _is_word(sig, 0, "SELECT")
        or top_n
        or any(_is_word(columns, 0, word) for word in ("DISTINCT", "ALL", "AS"))
    ):
        return not_an_import
    rest = sig[from_idx + 2 :]
    alias: Identifier | None = None
    alias_token = (rest[1] if len(rest) > 1 else None) if _is_word(rest, 0, "AS") else rest[0] if rest else None
    if (
        alias_token is not None
        and not (alias_token is rest[0] and alias_token.kind == "word" and alias_token.text.upper() in _ALIAS_STOPPERS)
        and _identity_for_token(alias_token, fold_unquoted) is not None
    ):
        alias = _identifier(alias_token, fold_unquoted)
        rest = rest[rest.index(alias_token) + 1 :]
    elif _is_word(rest, 0, "AS"):
        return not_an_import
    predicate_words = [t.text.upper() if t.kind == "word" else "" for t in rest[1:]]
    if rest and (
        not _is_word(rest, 0, "WHERE")
        or any(
            tuple(predicate_words[k : k + len(clause)]) == clause
            for k in range(len(predicate_words))
            for clause in _CLAUSES_AFTER_WHERE
        )
    ):
        return not_an_import
    parts: list[list[Token]] = [[]]
    depth = 0
    for t in columns:
        depth += _is_punct([t], 0, "(") - _is_punct([t], 0, ")")
        if depth == 0 and _is_punct([t], 0, ","):
            parts.append([])
        else:
            parts[-1].append(t)
    if len(parts) > 1 and not parts[-1]:
        # A trailing comma before FROM (BigQuery style), unless a Jinja tag after it may spell a column.
        comma, from_byte = decoded.char_to_byte[columns[-1].start], decoded.char_to_byte[sig[from_idx].start]
        if any(j.kind != "comment" and comma < j.span.start_byte < from_byte for j in masked.jinja_spans):
            return not_an_import
        parts.pop()
    items = [_import_column(decoded, part, alias, fold_unquoted) for part in parts]
    if not columns or any(item is None for item in items):
        return not_an_import
    import_columns = tuple(item for item in items if item is not None)
    comments = [t for t in in_body if t.kind == "comment" and columns[0].start <= t.start <= columns[-1].end]
    projections: list[Projection] = []
    for part, item in zip(parts, import_columns, strict=True):
        if item.kind != "column":
            continue
        column, output = part[0], part[-1]
        projections.append(
            Projection(
                upstream_identifier=_identifier(column, fold_unquoted),
                output_identifier=_identifier(output, fold_unquoted),
                span=item.span,
                attached_comment_spans=tuple(
                    byte_span_of(decoded, c.start, c.end) for c in comments if part[0].start <= c.start <= part[-1].end
                ),
            )
        )
    derived = next((item for item in import_columns if item.kind == "derived"), None)
    blocker = (
        "computes " + _snippet(decoded.original_bytes[derived.span.start_byte : derived.span.end_byte].decode())
        if derived is not None
        else "selects *"
        if any(item.kind == "star" for item in import_columns)
        else f"reads its relation through the alias {alias.source_text}"
        if alias is not None
        else "has a comment between its columns"
        if sum(len(p.attached_comment_spans) for p in projections) != len(comments)
        else None
    )
    predicate_span = byte_span_of(decoded, rest[0].start, rest[-1].end) if rest else None
    shape = ImportShape(
        relation=ref_call, alias=alias, columns=import_columns, predicate_span=predicate_span, blocker=blocker
    )
    return SourceCTE(
        identifier=ident,
        ordinal=ordinal,
        cte_span=cte_span,
        body_span=body_span,
        select_list_span=byte_span_of(decoded, columns[0].start, columns[-1].end) if blocker is None else body_span,
        separator_span=separator_span,
        ref_call=ref_call if blocker is None else None,
        projections=tuple(projections) if blocker is None else (),
        predicate_source_span=predicate_span if blocker is None else None,
        import_shape=shape,
    )


_ALIAS_STOPPERS = frozenset(
    {
        "LEFT",
        "RIGHT",
        "FULL",
        "INNER",
        "OUTER",
        "CROSS",
        "NATURAL",
        "JOIN",
        "ON",
        "USING",
        "WHERE",
        "GROUP",
        "ORDER",
        "LIMIT",
        "HAVING",
        "WINDOW",
        "QUALIFY",
        "FETCH",
        "OFFSET",
        "UNION",
        "INTERSECT",
        "EXCEPT",
        "SELECT",
        "WITH",
    }
)

_FROM_CLAUSE_ENDERS = frozenset(
    {
        "WHERE",
        "GROUP",
        "ORDER",
        "LIMIT",
        "HAVING",
        "WINDOW",
        "QUALIFY",
        "FETCH",
        "OFFSET",
        "UNION",
        "INTERSECT",
        "EXCEPT",
    }
)


def _nested_cte_names(
    decoded: DecodedSource, sig: list[Token], ctes: tuple[SourceCTE, ...], fold_unquoted: FoldRule
) -> frozenset[str]:
    """Identities of CTEs declared anywhere except the top-level WITH list.

    A nested CTE can shadow a top-level one, and neither the rewriter nor the compiled delta gate
    resolves scopes. So every declaration counts, wherever it is (fail closed): ``name AS (``,
    ``name AS [NOT] MATERIALIZED (`` and ``name (columns) AS (``. That covers ``WITH RECURSIVE``,
    every CTE of a nested list, and nested WITHs in the main query. A declaration whose name is
    not visible (masked Jinja) is refused, since it could shadow anything.
    """
    top_level_starts = {cte.cte_span.start_byte for cte in ctes}
    opener: dict[int, int] = {}
    stack: list[int] = []
    for idx in range(len(sig)):
        if _is_punct(sig, idx, "("):
            stack.append(idx)
        elif _is_punct(sig, idx, ")"):
            opener[idx] = stack.pop() if stack else -1
    names: set[str] = set()
    for as_idx in range(len(sig)):
        if not _is_word(sig, as_idx, "AS"):
            continue
        body = as_idx + 1
        while _is_word(sig, body, "NOT") or _is_word(sig, body, "MATERIALIZED"):
            body += 1
        if not _is_punct(sig, body, "("):
            continue
        name_idx = opener.get(as_idx - 1, as_idx) - 1  # step back over a column list
        name = sig[name_idx] if name_idx >= 0 else None
        if name is not None and decoded.char_to_byte[name.start] in top_level_starts:
            continue
        identity = _identity_for_token(name, fold_unquoted)
        if name is None or identity is None or name.text.upper() in ("WITH", "RECURSIVE"):
            raise SourceParseError(ReasonCode.UNSUPPORTED_IMPORT_SHAPE, "nested CTE name is not visible")
        names.add(identity)
    return frozenset(names)


def _comma_relation_indexes(tokens: list[Token]) -> frozenset[int]:
    """Indexes of commas that separate FROM items, tracked per parenthesis depth."""
    indexes: set[int] = set()
    depth = 0
    in_from: dict[int, bool] = {}
    for idx, token in enumerate(tokens):
        keyword = token.text.upper() if token.kind == "word" else ""
        if _is_punct(tokens, idx, "("):
            depth += 1
        elif _is_punct(tokens, idx, ")"):
            in_from.pop(depth, None)
            depth = max(depth - 1, 0)
        elif keyword in ("SELECT", "FROM") or keyword in _FROM_CLAUSE_ENDERS:
            in_from[depth] = keyword == "FROM"
        elif _is_punct(tokens, idx, ",") and in_from.get(depth, False):
            indexes.add(idx)
    return frozenset(indexes)


def _alias_details(tokens: list[Token], name_idx: int, fold_unquoted: FoldRule) -> tuple[bool, str | None]:
    """(has_alias, identity the relation at name_idx is referred to by; None if unreadable)."""
    after = tokens[name_idx + 1 : name_idx + 3]
    if _is_word(after, 0, "AS"):
        return True, _identity_for_token(after[1] if len(after) > 1 else None, fold_unquoted)
    if after and after[0].kind in ("word", "string") and after[0].text.upper() not in _ALIAS_STOPPERS:
        return True, _identity_for_token(after[0], fold_unquoted)
    return False, _identity_for_token(tokens[name_idx], fold_unquoted)


def _qualified_star(tokens: list[Token], alias_identity: str | None, fold_unquoted: FoldRule) -> bool:
    """Whether the scope selects `alias.*`; an alias or qualifier that cannot be read counts."""
    return any(
        _is_punct(tokens, idx + 1, ".")
        and _is_punct(tokens, idx + 2, "*")
        and (alias_identity is None or _identity_for_token(tokens[idx], fold_unquoted) in (alias_identity, None))
        for idx in range(len(tokens))
    )


def _find_downstream_refs(
    decoded: DecodedSource, sig: list[Token], ctes: tuple[SourceCTE, ...], fold_unquoted: FoldRule
) -> tuple[tuple[DownstreamRef, ...], frozenset[str]]:
    """References to top-level CTEs from other CTE bodies and the main query, plus nested CTE names."""
    cte_identities = {cte.identifier.identity.value for cte in ctes}
    # Scopes: each non-import CTE body, then the main query. An import's only relation is its ref, so
    # a FROM in its body (e.g. `extract(year from x)`) names no relation.
    scopes: dict[str | None, list[Token]] = {
        cte.identifier.source_text: [
            t for t in sig if cte.body_span.start_byte <= decoded.char_to_byte[t.start] < cte.body_span.end_byte
        ]
        for cte in ctes
        if cte.ref_call is None
    }
    main_start = ctes[-1].cte_span.end_byte
    scopes[None] = [t for t in sig if decoded.char_to_byte[t.start] >= main_start]
    features: dict[str | None, tuple[bool, bool, frozenset[str], bool, frozenset[int]]] = {}
    for scope, tokens in scopes.items():
        comma_indexes = _comma_relation_indexes(tokens)
        unqualified: set[str] = set()
        for idx, token in enumerate(tokens):
            identity = _identity_for_token(token, fold_unquoted)
            if identity is not None and not (_is_punct(tokens, idx - 1, ".") or _is_punct(tokens, idx + 1, ".")):
                unqualified.add(identity)
        features[scope] = (
            any(_is_word(tokens, idx, "NATURAL") for idx in range(len(tokens))),
            bool(comma_indexes) or any(_is_word(tokens, idx, "JOIN") for idx in range(len(tokens))),
            frozenset(unqualified),
            any(_is_punct(tokens, idx, "*") and _is_word(tokens, idx - 1, "SELECT") for idx in range(len(tokens))),
            comma_indexes,
        )
    refs: list[DownstreamRef] = []
    # FROM/JOIN-bound references first, then comma-bound ones. A comma-bound relation has no FROM or
    # JOIN before it; it is recorded as an ambiguous binding so qualification refuses rather than
    # deleting a donor and leaving a dangling or externally rebound name.
    for comma_bound in (False, True):
        for scope, tokens in scopes.items():
            has_natural, multi_relation, unqualified_identities, bare_star, comma_indexes = features[scope]
            for idx in range(1, len(tokens)):
                bound = (
                    idx - 1 in comma_indexes
                    if comma_bound
                    else _is_word(tokens, idx - 1, "FROM") or _is_word(tokens, idx - 1, "JOIN")
                )
                identity = _identity_for_token(tokens[idx], fold_unquoted)
                if not bound or identity is None or identity not in cte_identities:
                    continue
                has_alias, alias_identity = _alias_details(tokens, idx, fold_unquoted)
                refs.append(
                    DownstreamRef(
                        cte_identity=IdentifierIdentity(identity),
                        span=byte_span_of(decoded, tokens[idx].start, tokens[idx].end),
                        has_alias=has_alias,
                        context_cte=scope,
                        binding_ambiguous=has_natural or comma_bound,
                        star_expansion=bare_star or _qualified_star(tokens, alias_identity, fold_unquoted),
                        multi_relation=multi_relation,
                        unqualified_identities=unqualified_identities,
                    )
                )
    return tuple(refs), _nested_cte_names(decoded, sig, ctes, fold_unquoted)


def source_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def cte_relation(model: ParsedSourceModel, cte: SourceCTE) -> RefCall | None:
    """The relation a CTE reads: its import's ref, or else the one literal call in its body (None if not one).

    Only a call that is SQL counts: dbt renders a ``ref()`` inside a SQL comment or string literal, but the
    CTE reads nothing through it.
    """
    if cte.import_shape is not None:
        return cte.import_shape.relation
    char_to_byte = model.decoded.char_to_byte
    contained = [
        model.masked.ref_calls[token.text]
        for token in model.tokens
        if token.kind == "word"
        and token.text in model.masked.ref_calls
        and cte.body_span.start_byte <= char_to_byte[token.start] < cte.body_span.end_byte
    ]
    return contained[0] if len(contained) == 1 else None


def _call_key(call: RefCall, project_name: str | None = None) -> tuple[object, ...]:
    package = call.package or project_name if call.kind == "ref" else call.package
    return (call.kind, package, call.name, call.source_name, call.version)


def shared_relation_groups(
    model: ParsedSourceModel, project_name: str | None = None
) -> tuple[tuple[SourceCTE, ...], ...]:
    """CTEs grouped by the literal relation they read, for every relation two or more CTEs read.

    An unsupported CTE counts only when exactly one literal call could be its input. Groups and their
    members are in source order. Dynamic Jinja is not treated as evidence.
    """
    grouped: dict[tuple[object, ...], list[SourceCTE]] = {}
    for cte in model.ctes:
        call = cte_relation(model, cte)
        if call is not None:
            grouped.setdefault(_call_key(call, project_name), []).append(cte)
    return tuple(tuple(group) for group in grouped.values() if len(group) >= 2)


# Clauses that, at the top level of a CTE body after its FROM, make it a transformation of its input rather
# than an import of it: joins, aggregation, windows, set operations and row limits. Words inside parentheses,
# such as a subquery in a filter, don't count: `where updated_at > (select max(updated_at) from ...)` still
# filters an import.
_TRANSFORM_CLAUSES = frozenset(
    {
        "JOIN",
        "GROUP",
        "HAVING",
        "QUALIFY",
        "WINDOW",
        "UNION",
        "INTERSECT",
        "EXCEPT",
        "MINUS",
        "LIMIT",
        "FETCH",
        "PIVOT",
        "UNPIVOT",
        "LATERAL",
        "MATCH_RECOGNIZE",
    }
)
# Aggregate functions, recognized as a name followed by "(": an aggregate without GROUP BY still
# collapses the input to one row.
_AGGREGATE_FUNCTIONS = frozenset(
    {
        "ANY_VALUE",
        "APPROX_COUNT_DISTINCT",
        "ARRAY_AGG",
        "ARRAY_UNION_AGG",
        "AVG",
        "BIT_AND",
        "BIT_OR",
        "BITAND_AGG",
        "BITOR_AGG",
        "BOOL_AND",
        "BOOL_OR",
        "BOOLAND_AGG",
        "BOOLOR_AGG",
        "COUNT",
        "COUNT_IF",
        "COUNTIF",
        "EVERY",
        "HLL",
        "LISTAGG",
        "LOGICAL_AND",
        "LOGICAL_OR",
        "MAX",
        "MAX_BY",
        "MEDIAN",
        "MIN",
        "MIN_BY",
        "MODE",
        "OBJECT_AGG",
        "PERCENTILE_CONT",
        "PERCENTILE_DISC",
        "STDDEV",
        "STDDEV_POP",
        "STDDEV_SAMP",
        "STRING_AGG",
        "SUM",
        "VAR_POP",
        "VAR_SAMP",
        "VARIANCE",
    }
)


def is_transform_cte(model: ParsedSourceModel, cte: SourceCTE) -> bool:
    """Whether a CTE is not an import of the relation it reads, because it transforms it.

    A transformation is `select distinct` or `select top n`; an aggregate call or a window (`over`) in the
    select list outside a subquery; or, outside a Jinja ``if`` block at the top level after FROM, a join, a
    second relation, `group by`, `having`, `qualify`, a set operation or a row limit. Transform evidence inside
    a Jinja ``if`` block opened in the CTE's body does not count, so a conditional clause in an otherwise
    static body is not evidence; a block around the whole CTE doesn't make its body conditional. A body that
    is entirely inside ``if`` blocks is read by branch: one branch holds the body's one literal call, so either
    that branch transforms the relation or the other branches read something else (or nothing), and either way
    the CTE is not a static import of it. Otherwise an import mergeable as written never is a transformation.
    Anything else, such as a filtered, aliased or cast import, `select *`, or a subquery in a filter, counts as an
    import.
    """
    body_start, body_end = cte.body_span.start_byte, cte.body_span.end_byte
    body = [t for t in _significant(model.tokens) if body_start <= model.decoded.char_to_byte[t.start] < body_end]
    words = [t.text.upper() if t.kind == "word" else "" for t in body]
    depths: list[int] = []
    depth = 0
    for token in body:
        depth -= _is_punct([token], 0, ")")
        depths.append(depth)
        depth += _is_punct([token], 0, "(")
    from_idx = next((idx for idx, word in enumerate(words) if word == "FROM" and depths[idx] == 0), len(body))
    select_list = range(1, from_idx)
    conditional_ranges: list[tuple[int, int]] = []
    open_ifs: list[tuple[int, int]] = []  # (opening tag's start, its end)
    for jinja in model.masked.jinja_spans:
        if jinja.kind != "statement":
            continue
        if re.match(rb"\{%[-+]?\s*if\b", jinja.text):
            open_ifs.append((jinja.span.start_byte, jinja.span.end_byte))
        elif re.match(rb"\{%[-+]?\s*endif\b", jinja.text):  # a stray endif makes nothing conditional
            opened_at, start = open_ifs.pop() if open_ifs else (jinja.span.start_byte, jinja.span.start_byte)
            if opened_at >= body_start:
                conditional_ranges.append((start, jinja.span.start_byte))

    def inside_conditional(idx: int) -> bool:
        token_byte = model.decoded.char_to_byte[body[idx].start]
        return any(start <= token_byte < end for start, end in conditional_ranges)

    if body and all(inside_conditional(idx) for idx in range(len(body))):
        return True
    if cte.ref_call is not None:
        return False

    # `select top 10` / `select top (n)`, but not a column named `top`.
    top_n = _is_word(body, 1, "TOP") and len(body) > 2 and (body[2].text == "(" or body[2].text.isdigit())
    if len(body) > 1 and not inside_conditional(1) and (_is_word(body, 1, "DISTINCT") or top_n):
        return True
    subquery_stack: list[bool] = []
    subquery_depth = 0
    for idx in select_list:
        if _is_punct(body, idx, ")"):
            if subquery_stack and subquery_stack.pop():
                subquery_depth -= 1
        if (
            subquery_depth == 0
            and not inside_conditional(idx)
            and (words[idx] in _AGGREGATE_FUNCTIONS and not _is_punct(body, idx - 1, ".") or words[idx] == "OVER")
            and _is_punct(body, idx + 1, "(")
        ):
            return True
        if _is_punct(body, idx, "("):
            is_subquery = _is_word(body, idx + 1, "SELECT")
            subquery_stack.append(is_subquery)
            subquery_depth += is_subquery
    comma_joins = _comma_relation_indexes(body)
    return any(
        depths[idx] == 0 and not inside_conditional(idx) and (words[idx] in _TRANSFORM_CLAUSES or idx in comma_joins)
        for idx in range(from_idx, len(body))
    )


@dataclass(frozen=True)
class SharedRelations:
    """The CTEs that read one literal relation, split the way scan reports them and check acts on them.

    Within each group, transformations of the relation (``is_transform_cte``) are not imports of it.
    ``unsupported`` holds the imports of a relation imported two or more times when the source frontend can't
    read one of them as an import (it has no ``import_shape``); ``duplicates`` the imports when it reads them
    all, whether or not ``check`` can merge them as written (see ``merge_blocker``); ``transforms`` the groups
    with fewer than two imports, each with its transformations. Every list is in source order.
    """

    unsupported: tuple[tuple[SourceCTE, ...], ...]
    duplicates: tuple[tuple[SourceCTE, ...], ...]
    transforms: tuple[tuple[tuple[SourceCTE, ...], tuple[SourceCTE, ...]], ...]


def classify_shared_relations(model: ParsedSourceModel, project_name: str | None = None) -> SharedRelations:
    """Split every relation two or more CTEs read into duplicate imports, unsupported imports and transforms."""
    unsupported: list[tuple[SourceCTE, ...]] = []
    duplicates: list[tuple[SourceCTE, ...]] = []
    transforms: list[tuple[tuple[SourceCTE, ...], tuple[SourceCTE, ...]]] = []
    for group in shared_relation_groups(model, project_name):
        imports = tuple(cte for cte in group if not is_transform_cte(model, cte))
        if len(imports) < 2:
            transforms.append((group, tuple(cte for cte in group if cte not in imports)))
        elif all(cte.import_shape is not None for cte in imports):
            duplicates.append(imports)
        else:
            unsupported.append(imports)
    return SharedRelations(tuple(unsupported), tuple(duplicates), tuple(transforms))


def merge_blocker(imports: tuple[SourceCTE, ...]) -> str | None:
    """Why ``check`` can't merge these imports as written, naming the first import in the way; None if it can."""
    for cte in imports:
        if cte.import_shape is not None and cte.import_shape.blocker is not None:
            return f"{cte.identifier.source_text} {cte.import_shape.blocker}"
    return None


def has_unsupported_duplicate_candidates(model: ParsedSourceModel) -> bool:
    """Whether a relation is imported two or more times and one of those imports can't be merged as written.

    Unsupported projection syntax deliberately clears ``SourceCTE.ref_call``. Without this second look, two
    obvious literal imports could be reported as NO_DUPLICATE_IMPORT, which is a fail-open diagnostic even
    though no rewrite occurs. A transformation of the relation is not an import of it, so it neither counts
    here nor blocks merging the imports beside it. Dynamic Jinja is not treated as evidence.
    """
    groups = classify_shared_relations(model)
    return bool(groups.unsupported) or any(merge_blocker(imports) is not None for imports in groups.duplicates)


_QUERY_STARTS = frozenset({"WITH", "SELECT", "FROM", "VALUES"})
_CONFIG_CALL = re.compile(rb"\{\{[-+]?\s*config\s*\(")


def is_query_model(data: bytes, dialect: str | None = None) -> bool:
    """Whether a model may be a query, so scan reads it; False only for DDL-bodied models such as Snowflake
    semantic views (`TABLES(...)`).

    The first SQL word outside Jinja must be ``with``, ``select``, ``from`` or ``values`` (or the SQL starts
    with ``(``), skipping comments and the bodies of ``{% set %}`` blocks, macros and calls. A model whose SQL
    starts after a Jinja expression other than ``config()`` counts as a query too, since the expression may
    render its start, and so does a model whose source cannot be masked, so its own refusal is reported.
    """
    try:
        masked = mask_jinja(decode_source(data), reject_sentinel_names=False)
    except SourceParseError:
        return True
    hidden = _non_output_ranges(masked)
    char_to_byte = masked.decoded.char_to_byte
    first = next(
        (
            token
            for token in _significant(tokenize_masked(masked.masked_text, dialect))
            if not any(start <= char_to_byte[token.start] < end for start, end in hidden)
        ),
        None,
    )
    if first is None or (first.kind == "punct" and first.text == "("):
        return True
    if first.kind == "word" and first.text.upper() in _QUERY_STARTS:
        return True
    return any(
        jinja.kind == "expression"
        and jinja.span.end_byte <= char_to_byte[first.start]
        and not _CONFIG_CALL.match(jinja.text)
        for jinja in masked.jinja_spans
    )


_IF_FOR_TAG = re.compile(rb"\{%[-+]?\s*(if|for|endif|endfor)\b")


def _enabled_in_config_tag(tag: bytes) -> bool | None:
    """What a ``{{ config(...) }}`` tag sets ``enabled`` to: False for the literal ``false``/``False`` (as a
    keyword, in a dict passed as its one argument, or in a ``**{...}`` dict), True for any other value, and None
    when it doesn't set ``enabled``. A tag that may set it in a way that can't be read (an argument or ``**``
    mapping Jinja computes, a dict key that isn't a literal, a tag that isn't one plain call) counts as True: dbt
    may compute ``true``. The last setting in the tag wins, as in dbt."""
    try:
        template = _JINJA_ENV.parse(tag.decode("utf-8"))
    except Exception:
        return True
    output = template.body[0]
    assert isinstance(output, _jnodes.Output)  # the tag is one {{ }}
    call = output.nodes[0]
    if not (isinstance(call, _jnodes.Call) and isinstance(call.node, _jnodes.Name)):  # `{{ config(...) ~ '' }}`
        return True
    if call.dyn_args is not None:  # `config(*settings)`
        return True
    settings: list[tuple[object, _jnodes.Node]] = []
    for mapping in (*call.args[:1], call.dyn_kwargs):
        if mapping is None:
            continue
        if not isinstance(mapping, _jnodes.Dict):
            return True  # `config(settings)` or `config(**settings)`
        for pair in mapping.items:
            if not isinstance(pair.key, _jnodes.Const):
                return True
            settings.append((pair.key.value, pair.value))
    settings.extend((kw.key, kw.value) for kw in call.kwargs)
    values = [value for key, value in settings if key == "enabled"]
    if not values:
        return None
    return not (isinstance(values[-1], _jnodes.Const) and values[-1].value is False)


def model_enabled_in_file(data: bytes) -> bool | None:
    """What the model's own ``{{ config() }}`` calls set ``enabled`` to: False when the model disables itself
    with a literal ``{{ config(enabled=false) }}`` (or ``False``), so dbt never builds it; True when a
    ``config()`` call may set it to anything else; None when none sets it (or the source can't be read), so
    ``dbt_project.yml`` and properties files decide.

    In dbt a later ``config()`` call overrides an earlier one, so the last call that sets ``enabled`` decides.
    Only a call outside every Jinja ``if``/``for`` block, ``{% set %}`` block, macro and call body is sure to
    run where it is written, and only the literal ``false`` is sure to be false: a value Jinja computes may be
    true when the model compiles. So a call inside such a block that sets ``enabled`` at all makes the result
    True, wherever it is.
    """
    try:
        masked = mask_jinja(decode_source(data), reject_sentinel_names=False)
    except SourceParseError:
        return None
    hidden = _non_output_ranges(masked)
    depth = 0
    enabled: bool | None = None
    unsure = False
    for jinja in masked.jinja_spans:
        tag = _IF_FOR_TAG.match(jinja.text) if jinja.kind == "statement" else None
        if tag is not None:
            depth += 1 if tag.group(1) in (b"if", b"for") else -1
            continue
        if jinja.kind != "expression" or not _CONFIG_CALL.match(jinja.text):
            continue
        setting = _enabled_in_config_tag(jinja.text)
        if setting is None:
            continue
        if depth != 0 or any(start <= jinja.span.start_byte < end for start, end in hidden):
            unsure = True
        else:
            enabled = setting
    return True if unsure else enabled


def describe_call(call: RefCall) -> str:
    """A literal call as it reads in source, e.g. ``ref('orders')`` or ``source('raw', 'orders')``."""
    if call.kind == "source":
        return f"source({call.source_name!r}, {call.name!r})"
    args = [repr(part) for part in (call.package, call.name) if part is not None]
    if call.version is not None:
        args.append(f"v={call.version!r}")
    return f"ref({', '.join(args)})"
