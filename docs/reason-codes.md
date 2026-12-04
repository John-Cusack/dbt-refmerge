# Reason codes

Every model result and every error carries a stable reason code. The one exception is `fix` for a path that isn't a model in the project: it prints `fix: model not found` and exits 1. Codes appear in three places:
- `reason_codes` in `check --json` and `fix --json`;
- `reason_codes` in `scan --json` findings;
- the prefix of error messages, such as `check failed: [UNSUPPORTED_ADAPTER] …`, which exit 1.

In the headings below:
- **Status** is the `check` status a model gets with this code.
- **Error** means the whole command stops with exit code 1.

Codes are never renamed within a JSON `schema_version`.

## Results

### OK
**Status:** `snapshot_equivalent`. The rewrite was proven. `fix` can apply it, provided cleanup completed.

### NO_DUPLICATE_IMPORT
**Status:** `not_run`. No supported duplicate merge or import column pruning was found. The historical code name is retained for compatibility. `--fail-on` never counts it.

### UNUSED_IMPORT_COLUMNS
**Seen in:** `scan` findings. A direct import can select only the columns its consumers need, replacing a wildcard or removing unused explicit columns. When the imports it would narrow are also duplicate imports of one relation, the code is the second one on that duplicate-import lead (after `NEEDS_COMPILED_ANALYSIS`) instead of a lead of its own: `check` narrows them and then merges them.
**What to do:** on PostgreSQL, run `check` to verify the [column pruning](column-pruning.md), then `fix` to apply it. Other dialects support source-only `scan`.

### NEEDS_COMPILED_ANALYSIS
**Seen in:** `scan` findings. The source has duplicate imports, but whether they can be merged depends on the compiled SQL, for example on whether their `where` predicates match. `scan` decides this for each relation once, after the [column pruning](column-pruning.md) `check` would apply first, so two `select *` imports that can be narrowed are one lead, with `UNUSED_IMPORT_COLUMNS` as its second code.

An import can still be one `check` can't merge as written: it computes a column (a cast, a function call, a literal such as `'A' as kind`), keeps a `select *` that can't be narrowed, reads the relation through an alias (`from {{ ref('x') }} as c`), or has a comment between its columns. Such a lead is still a finding, but its `status` is `not_eligible` and `detail` names the import and the reason, such as `b computes v::date as d`. The shape of an import never changes a lead's severity on its own.
**What to do:** run `check` on the model. For a `not_eligible` lead, merge the imports by hand, or rewrite them as plain column lists and run `check`.

### TRANSFORM_SHARES_UPSTREAM
**Seen in:** `scan` findings, as information (`"severity": "info"`), which `--fail-on finding` never counts. Two or more CTEs read the same `ref()` or `source()`, but at most one of them imports it: the others transform it, with a join, second relation, `group by` or an aggregate or window in that CTE's select list outside subqueries, `qualify`, `distinct`, `top n`, a set operation or a row limit. A nested subquery does not make the outer CTE a transformation. A subquery inside a filter doesn't make an import a transformation. A CTE whose whole body is inside a Jinja `{% if %}` block isn't a static import either: one branch holds its `ref()`, and the others read something else or nothing. That is not a duplicate import, so there is nothing to merge. `cte_names` lists every CTE that reads the relation, and `line` points at the first transformation.
**What to do:** nothing, unless the transformation could read the import CTE instead of the relation.

### SCHEMA_MISMATCH
**Status:** `different`. The merged model's columns differ from the original's in name, order or exact type.
**What to do:** nothing is applied. Report the model as a bug if the rewrite looked correct to you.

### BAG_DIFFERENCE
**Status:** `different`. The merged model returns different rows, or the same rows a different number of times. `baseline_only_occurrences` and `candidate_only_occurrences` count the differing rows.
**What to do:** nothing is applied. Please report it, with the diff, as a bug.

## Refused by static analysis

These refusals happen before anything touches the warehouse. None of them is a malfunction: the model stays as it is.

### UNSUPPORTED_MODEL_TYPE
**Status:** `unverifiable`. The model may import a relation twice, but it is materialized as something other than `table` or `view` (for example `incremental` or `ephemeral`), which dbt-refmerge doesn't rewrite.

### UNSUPPORTED_IMPORT_SHAPE
**Status:** `unverifiable`; also seen in `scan` findings. An import CTE isn't a plain `select col, col as alias from {{ ref(...) }} [where ...]`. Common causes:
- expressions, casts or a table alias in an import of a relation another CTE also imports;
- `select *` expanded downstream;
- unsupported projection formatting, such as CR-only newlines;
- `WITH RECURSIVE`, or CTE column lists;
- a name reserved for internal sentinels (`__r0__`).

In `scan`, a finding with this code names two or more CTEs that read one relation, at least one of which `scan` can't read as an import at all: it isn't `select <columns> from <relation> [[as] alias] [where ...]`, for example because of an `order by`, a time-travel clause, or a column list that Jinja writes. An import it can read but `check` can't merge as written is a `NEEDS_COMPILED_ANALYSIS` finding instead, with the reason in `detail`. A CTE that transforms the relation (a join, aggregate, window, `distinct` and so on) is not counted as an import, in `scan` or in `check`; see `TRANSFORM_SHARES_UPSTREAM`. A transformation beside two plain imports therefore doesn't stop `check` from merging those imports. When `scan` can't parse the model at all, the lead is information only, with the parser's message in `detail`.

**What to do:** merge by hand, or reshape the imports into plain column lists and run `check` again.

### DUPLICATE_CTE_NAME
**Status:** `unverifiable`; also seen in `scan` findings, as information. Two CTEs in one model have the same name (outside alternative branches of a Jinja `if`; see `JINJA_BRANCH_CTE`). That is a defect in the model, often a copy-paste slip, and dbt-refmerge doesn't analyze it. In `scan`, the lead's `cte_names` holds the repeated name and `detail` gives both lines, such as `CTE a is defined twice, on lines 1 and 2`; like any model `scan` can't parse, it is reported only when the model names one relation in two literal `ref()`/`source()` calls.
**What to do:** rename or remove one of the definitions.

### JINJA_BRANCH_CTE
**Status:** `unverifiable`; also seen in `scan` findings, as information. A CTE is defined in two branches of one Jinja `{% if %}` block, such as `{% if is_incremental() %}` and its `{% else %}`. Only one branch is ever compiled, so this is not a duplicate CTE name, but dbt-refmerge reads the source with both branches present and doesn't analyze such a model. Loop bodies and their `{% else %}` blocks are not treated as alternatives.

`scan` reads such a model once for each way its `if`/`elif`/`else` branches can render (up to 16). A relation imported twice in every rendering is a finding with the codes `NEEDS_COMPILED_ANALYSIS` (or `UNSUPPORTED_IMPORT_SHAPE`) and `JINJA_BRANCH_CTE`. A model that imports no relation twice in any rendering has no lead. Otherwise the lead is information only, and only when the model names one relation in two literal `ref()`/`source()` calls.
**What to do:** for a finding, merge the imports it names by hand: `check` and `fix` never rewrite a model with a CTE in alternative branches. For information, nothing is required. To have the imports analyzed by `check`, define the CTE once and branch inside it.

### DIFFERENT_PREDICATE
**Status:** `unverifiable`. The imports filter the relation differently, so merging them would change results.

### PROJECTION_COLLISION
**Status:** `unverifiable`. The merged column list would give one output name to two different upstream columns (`a as x` in one import, `b as x` in another), or one import repeats an output name.

### SOURCE_MAPPING_AMBIGUOUS
**Status:** `unverifiable`. dbt-refmerge couldn't tie the source to what dbt compiled. Causes:
- the file at the manifest's `original_file_path` isn't in the project;
- a source CTE has no matching compiled CTE, or a different number of columns;
- the imports resolve to different compiled relations;
- a `ref()`/`source()` resolves ambiguously in the manifest.

### REFERENCE_BINDING_AMBIGUOUS
**Status:** `unverifiable`. After the merge, a later reference might bind to a different column or CTE. Causes:
- an unqualified column in a query that joins several relations would now match a column gained from another import;
- a nested CTE shadows an import's name;
- a macro or expression refers to an import in a way that can't be resolved.

**What to do:** qualify the columns (`orders.order_id`) and run `check` again.

### COMMENT_RELOCATION_UNSUPPORTED
**Status:** `unverifiable`. A SQL comment or non-`ref` Jinja sits inside the text the rewrite would delete or extend, and moving it could change its meaning.
**What to do:** move or remove the comment and run `check` again.

### NONDETERMINISTIC
**Status:** `unverifiable`. Something in the model could return different rows from one run to the next, regardless of the merge, so a comparison would prove nothing. Causes:
- a volatile function such as `random()`, `now()` or `nextval()`;
- any function not on dbt-refmerge's list of known deterministic functions, including user-defined functions;
- `TABLESAMPLE`;
- a `ROWS` window frame;
- `LIMIT`, `OFFSET` or `DISTINCT ON` without an `ORDER BY` covering every output column.

### COMPILE_DRIFT
**Status:** `unverifiable`. The rewritten model's compiled SQL didn't change exactly as the merge predicts, or dbt didn't compile it. A macro may render differently for the rewritten source.

### HARNESS_EMBEDDING_UNSAFE
**Status:** `unverifiable`. The compiled SQL can't be embedded safely in the verification views. Causes:
- unrendered Jinja (`{{`, `{%`);
- several statements;
- a backslash or NUL in a name;
- a profile name with unusual characters.

## Environment and configuration

### UNSUPPORTED_MANIFEST_SCHEMA
**Error**, or `unverifiable` for a rewritten model. dbt wrote a manifest schema other than v10–v12.
**What to do:** use dbt 1.6 or later.

### UNSUPPORTED_ADAPTER
**Error.** One of:
- the adapter name is unknown;
- the adapter couldn't be determined;
- `check` was run with an adapter it can't verify (only `postgres`).

**What to do:** pass `--adapter`, or set `adapter` in `.dbt-refmerge.toml`. See [adapters](configuration.md#adapters).

### ADAPTER_MISMATCH
**Error.** `--adapter`, the compiled manifest and `profiles.yml` disagree about the warehouse. Often a stale `target/manifest.json` is the cause.
**What to do:** recompile for the right target, or pass `--adapter` explicitly.

### SCRATCH_BOUNDARY_VIOLATION
**Error**, or `unverifiable` for a model. One of:
- no scratch schema is set;
- the scratch schema is forbidden, too long, or shared with a model's schema;
- the harness manifest contained something other than the expected views in the scratch schema;
- two models' scratch view names would collide.

**What to do:** set `--scratch-schema` to a dedicated schema.

### SOURCE_CHANGED_DURING_SNAPSHOT
**Error.** A project file changed while `check` was copying it.
**What to do:** run again.

### SOURCE_CHANGED_BEFORE_APPLY
**Error** (`fix`). The model file changed between the proof and the write, or is no longer a regular file. Nothing was written.
**What to do:** run `fix` again.

## dbt and the warehouse

### UNSUPPORTED_COMPARISON_TYPE
**Status:** `unverifiable`. A column has a type dbt-refmerge doesn't compare exactly, such as `double precision`, `real`, `json`, `jsonb`, an array, or an interval. The [type list](verification.md#limits) has the full set of supported types.
**What to do:** cast the column to a supported type in the model, or merge by hand.

### DBT_COMMAND_FAILED
**Status:** depends on what failed:
- **`error`:** dbt failed while proving the model, because a verification view couldn't be built or a comparison query failed;
- **`unverifiable`:** a rewritten model didn't compile, or a query returned something malformed;
- **error (exit 1):** dbt failed on the whole project, e.g. `dbt --version` or the baseline compile.

Query timeouts (`warehouse_statement_timeout_ms`) show up here too.
**What to do:** rerun with `--debug` and `--keep-workspace` to see dbt's output and artifacts.

### CLEANUP_FAILED
**Error** (`cleanup`). The run id isn't of the form `20260916T120000_0123456789ab`.

### INTERNAL_ERROR
**Error**, or `unverifiable` for a model. One of:
- a manifest dbt-refmerge can't read (too large, invalid JSON, duplicate keys);
- a model file that isn't UTF-8 or has unterminated Jinja;
- a symbolic link or special file in the project that can't be snapshotted safely.

**What to do:** if none of these apply, please [open an issue](https://github.com/John-Cusack/dbt-refmerge/issues/new/choose).

## Reserved

These codes are defined so JSON consumers can rely on them, but this version doesn't emit them.

### COMPILE_REQUIRES_INTROSPECTION
Reserved for models whose compilation needs warehouse introspection.

### INPUT_ISOLATION_UNAVAILABLE
Reserved for warehouses that can't compare both sides within one snapshot.

### WAREHOUSE_TIMEOUT
Reserved; timeouts are currently reported as `DBT_COMMAND_FAILED`.

### RESOURCE_LIMIT
Reserved for query cost or size limits.
