# 0.4.2 (2026-12-04)
The `scan` JSON stays at `schema_version` "1".

- `scan` now skips models disabled outside the model file, as dbt does: `enabled: false` for the model in a
  properties file under the `model-paths` (`config: enabled: false`), or `+enabled: false` (or the older
  `enabled: false`) in `dbt_project.yml`'s `models:` config, for the whole project, a folder or the model.
  The first place that sets `enabled` decides, in dbt's order: the model's own `config()`, then its properties
  file, then the most specific path in `dbt_project.yml`. So a model in a disabled folder that enables itself
  with `{{ config(enabled=true) }}` is still scanned.
- Only the literal `false` disables a model. A value Jinja computes, in a `config()` call or a YAML file
  (`+enabled: "{{ target.name == 'prod' }}"`), may be true, so the model is scanned. A `config()` call that
  may set `enabled` inside a Jinja `if`/`for` block, a `{% set %}` block or a macro now also keeps the model
  scanned, and in-file `config()` calls are read in order, the last one that sets `enabled` winning: a later
  `{{ config(enabled=true) }}` re-enables a model.
- A model the source parser can't read no longer gets an information lead for one relation named twice when
  one of the calls is inside a SQL comment or string: `-- was: join {{ ref('x') }}` reads nothing. `check`
  no longer refuses such a model for it either; it reports `NO_DUPLICATE_IMPORT`.

# 0.4.1 (2026-12-04)
The `scan` JSON stays at `schema_version` "1".

New reason code:
- `DUPLICATE_CTE_NAME` (information, and a `check` refusal): two CTEs in one model share a name. It used to be
  reported as `UNSUPPORTED_IMPORT_SHAPE` with no CTE names. The `scan` lead names the repeated CTE in
  `cte_names` and gives both lines in `detail`, such as `CTE a is defined twice, on lines 1 and 2`.

Duplicate imports are decided once per relation:
- `scan` and column pruning now read import CTEs through one import model: the relation, its alias, its
  predicate, and the kind of each select item (a column, a column through the alias, `*`, or a computed
  column). `scan` decides each group of imports once, after the column pruning `check` applies first.
- Two `select *` imports of one relation that can be narrowed are one finding with the codes
  `NEEDS_COMPILED_ANALYSIS` and `UNUSED_IMPORT_COLUMNS` (`check` narrows them, then merges them). They used to
  get an `UNSUPPORTED_IMPORT_SHAPE` finding and an `UNUSED_IMPORT_COLUMNS` finding for the same CTEs. A
  column-pruning lead no longer names imports that a duplicate-import lead already names.
- Imports with a table alias (`from {{ ref('x') }} as c`, with `c.k` columns), a cast, a function call or a
  literal column are duplicate imports, `NEEDS_COMPILED_ANALYSIS`, instead of `UNSUPPORTED_IMPORT_SHAPE`.
  `check` can't merge them as written, so the finding's `status` is `not_eligible` and `detail` names the
  import and the reason, such as `a computes v::date as d`; the text output says to merge them by hand.
  `check` still refuses such a model with `UNSUPPORTED_IMPORT_SHAPE`.
- Decision: imports that filter the relation differently and tag their rows with a literal (`'A' as kind`
  where `t = 'a'`, `'B' as kind` where `t = 'b'`) stay a failing finding. Different predicates on plain
  column imports already give `finding NEEDS_COMPILED_ANALYSIS`, since only the compiled SQL can compare
  them, and an import's shape doesn't change a lead's severity on its own.
- `UNSUPPORTED_IMPORT_SHAPE` in `scan` now means one of the imports can't be read as
  `select <columns> from <relation> [[as] alias] [where ...]` at all (an `order by`, a time-travel clause, a
  column list Jinja writes). Its `status` is now `not_eligible`, since `check` refuses such a model.

Other changes:
- A `ref()` inside a SQL comment (`--`, `/* */`, or the dialect's own) or a string no longer makes a CTE read
  that relation. A commented-out join used to turn the CTE into a duplicate import.
- A CTE whose whole body is inside a Jinja `{% if %}` block is no longer counted as an import of the relation
  its one branch reads: that branch may transform it, and the other branches read something else. Beside an
  import of the same relation it is information (`TRANSFORM_SHARES_UPSTREAM`), not a failing finding. A Jinja
  `if` around a whole CTE no longer hides that CTE's joins and aggregates either. A conditional clause inside
  an otherwise static body is still not evidence of a transformation.
- `scan` skips models that disable themselves with a literal `{{ config(enabled=false) }}` (or `False`), which
  dbt never builds. A computed value is still scanned. `enabled` set in `dbt_project.yml` or a properties
  file is not read yet.
- A select list with a Jinja tag after its last comma (`select k, {{ more_columns() }} from ...`) is no
  longer read as the plain import `select k`.

# 0.4.0 (2026-12-03)
The `scan` JSON stays at `schema_version` "1": every change to it adds fields.

New reason codes (`scan` findings):
- `TRANSFORM_SHARES_UPSTREAM` (information): a CTE transforms a relation that another CTE imports (it
  selects `distinct` or `top n`, calls an aggregate or window, or has a join, second relation, `group by`,
  `having`, `qualify`, set operation or row limit). That is not a duplicate import, so these CTEs no longer
  produce an `UNSUPPORTED_IMPORT_SHAPE` finding; the lead names every CTE that reads the relation. A filtered,
  aliased or cast import, including one filtered by a subquery, is still an import, and two imports of one
  relation stay a finding.
- `JINJA_BRANCH_CTE`: a CTE defined in both branches of a Jinja `{% if %}`/`{% else %}` (or `elif`) is no
  longer reported as a duplicate CTE name. It is also the `check` refusal code for such models.
  `scan` reads such a model once per rendering of its `if`/`elif`/`else` branches (up to 16), so the common
  incremental idiom is still checked for duplicate imports: a relation imported twice in every rendering is a
  failing lead with reason codes `NEEDS_COMPILED_ANALYSIS` (or `UNSUPPORTED_IMPORT_SHAPE`) and
  `JINJA_BRANCH_CTE`, to merge by hand; a model whose renderings import nothing twice has no lead.

New `info` severity:
- Scan leads now have a severity, `finding` or `info`. `--fail-on finding` (the pre-commit default) exits 2
  only for `finding` leads; `info` leads never fail it.
- `info` leads print as `path:line: info: ...` in text output and as `::notice` instead of `::warning` in
  `--format github`. The GitHub Action's `findings` output counts warnings only.
- `TRANSFORM_SHARES_UPSTREAM` leads are `info`, and so is a model `scan` can't parse that names one relation in
  two literal calls (it keeps the parser's reason code, such as `UNSUPPORTED_IMPORT_SHAPE` or
  `JINJA_BRANCH_CTE`). Duplicate imports, unmergeable duplicate imports and column pruning stay `finding`.

New JSON fields (`scan --json`):
- `findings[].severity`: `finding` or `info`.
- `findings[].relation`: the `ref()` or `source()` call involved, as it reads in source, e.g. `ref('orders')`.
- `findings[].detail`: the parser's message when a model couldn't be parsed, otherwise `""`.
- `summary.info`: how many leads have severity `info`. `summary.findings` still counts every lead.
- `summary.failing`: how many leads have severity `finding`, so a script can gate on it exactly as
  `--fail-on finding` does.
- `findings[].status` is `not_eligible` for `TRANSFORM_SHARES_UPSTREAM` leads and for imports found in every
  rendering of a model's Jinja branches: there is nothing for `check` to do with either.

Other changes:
- `check` tells imports from transformations the way `scan` does. A CTE that aggregates, joins or otherwise
  transforms a relation no longer makes `check` refuse the model with `UNSUPPORTED_IMPORT_SHAPE`: plain
  imports of that relation beside it are merged and verified, and with fewer than two imports there is
  nothing to merge (`NO_DUPLICATE_IMPORT`). `scan` used to send such models to `check`, which then refused
  them.
- `scan` skips models whose SQL doesn't start like a query, such as Snowflake semantic views, whose
  `TABLES(...)` DDL used to be read as a CTE list. Models whose query starts after a Jinja macro call, a
  `{% set %}` block, a macro or call block, comments or an `{% if %}` are still read.
- Strings and comments are lexed with each warehouse's own rules in `scan`, `check` and `fix`: backslash
  escapes on Snowflake, BigQuery, Databricks, Spark, Redshift and ClickHouse; `//` comments on Snowflake; `#`
  comments on BigQuery and ClickHouse; `$$` strings on Snowflake and `$tag$` strings on PostgreSQL-family
  adapters; triple-quoted strings on BigQuery; `E'...'` strings on PostgreSQL, DuckDB and Materialize; and
  `q'[...]'` strings on Oracle. PostgreSQL standard strings and Athena keep a backslash literal. Parens
  inside strings and comments no longer cause `unbalanced CTE parens` or hide a CTE.
- `UNSUPPORTED_IMPORT_SHAPE` scan findings name the imports involved instead of an empty `cte_names`, and
  informational `JINJA_BRANCH_CTE` leads name the CTE defined in alternative branches.
- Column-pruning leads resolve `upstream_unique_id` through `target/manifest.json`, as duplicate-import
  leads do, instead of leaving it empty.
- A model's duplicate-import lead is no longer replaced by its column-pruning lead; both are reported.
- SQL inside a `{% set %}` block, a macro or a call block (a grant, a SQL header, an introspection query) is no
  longer read as the model's query in `scan`, `check` and `fix`. A model starting with such a block used to
  have its real CTE list ignored, so its duplicate imports were never found.
- `scan` parses each model once instead of twice, which cuts its run time on large projects by about 40%.
- Leads are ordered by file and then by line. In text output, informational leads follow all the leads that
  fail `--fail-on finding`, so those are never buried among them.
- Type annotations in `pruning.py` work with newer sqlglot releases, whose `Column.parts` type made `mypy`
  fail on `main` too.
- The README documents the Python 3.11 requirement and a `uv` install for older system Pythons.

# 0.3.0 (2026-09-17)
- `scan`, `check` and `fix` narrow direct `ref()`/`source()` import wildcards and remove unused plain
  import columns when the final query names its outputs. Requirements include joins, filters,
  calculations and every consumer, and are traced through single-source wildcard CTEs. Single imports
  are supported; narrowed duplicate imports can merge in the same rewrite, including single-line
  projection lists. Ambiguous and schema-dependent SQL is left alone. `scan` reports
  `UNUSED_IMPORT_COLUMNS`; compiled-delta and PostgreSQL equality checks also guard pruning.
- Text-only Snowflake and BigQuery pruning covers import `EXCLUDE`/`EXCEPT`, quoted identifiers,
  qualified nested fields and `UNNEST`/lateral `FLATTEN` inputs. BigQuery quoted column/query aliases
  bind case-insensitively. Dialect fixtures run without warehouse connections; `check`/`fix` remain
  PostgreSQL-only.

# 0.2.0 (2026-09-17)
- `check` verifies every model in one batch: a fixed number of dbt invocations (one candidate compile,
  one harness parse and run, one catalog query, one comparison call, one drop) however many models are
  checked. Failures stay per model: a broken candidate compile is retried alone, a view dbt cannot build
  fails only its model, and a failing comparison is re-run alone.
- `check` and `fix` print progress lines on stderr in human mode (not with `--json`).
- `scan --format github` prints GitHub Actions annotations; `--format text|json|github` (`--json` is
  `--format json`). Text output is now `path:line: message`, and JSON findings carry `line`.
- `scan` no longer reports a model its CTE parser cannot read unless the model names the same relation in two
  literal `ref()`/`source()` calls, so `--fail-on finding` doesn't fail on unrelated models.
- A pre-commit hook (`dbt-refmerge-scan`) and a composite GitHub Action (`uses: John-Cusack/dbt-refmerge@…`).
- `python -m dbt_refmerge` runs the CLI.
- `check` no longer marks a model `unverifiable` for being incremental, ephemeral or unparseable unless it may import a
  relation twice; such models are `not_run` with `NO_DUPLICATE_IMPORT`, so they don't fail `--fail-on`.
- User documentation in `docs/`: CLI reference and exit codes, configuration, verification, every reason code,
  JSON output and integrations, kept in sync with the code by tests.
- Releases publish a GitHub release with the wheel, the sdist and a CycloneDX SBOM; PyPI uploads carry
  attestations.

# 0.1.0 (2026-09-16)
- `scan` lists duplicate import CTEs from source; `check` proves each merge on PostgreSQL (two scratch views,
  exact column types, one-statement multiset comparison, views dropped afterwards); `fix` re-proves and
  applies one model atomically; `cleanup --run-id` drops what an interrupted check left behind.
- Fail-closed safety kernel: dialect-aware parsing, delta gate on the compiled SQL, volatility gate,
  nested-CTE shadowing and relation checks, symlink-safe snapshot and apply.
- `--select` takes dbt selectors; `fix --dry-run` shows the diff; `--fail-on` is a minimum severity;
  `--json` output for every command; `dbt-refmerge --version`.
- Test suite at 100% line and branch coverage across unit, fake-dbt and PostgreSQL lanes.
