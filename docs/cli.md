# Command-line reference

```
dbt-refmerge [--version] COMMAND [OPTIONS]
python -m dbt_refmerge COMMAND [OPTIONS]
```

`python -m dbt_refmerge` runs the same CLI. Use it where the `dbt-refmerge` console script is not on `PATH`.

| Command | What it does | Needs dbt | Needs a warehouse | Edits files |
|---|---|---|---|---|
| [`scan`](#scan) | Lists duplicate imports and imports that can select fewer columns, read from source | no | no | no |
| [`check`](#check) | Rewrites each model in a private copy and proves the rewrite on the warehouse | yes | yes | no |
| [`fix`](#fix) | Re-proves one model's rewrite and writes it only if the proof passes | yes | yes | one model file |
| [`cleanup`](#cleanup) | Drops scratch views an interrupted `check` left behind | yes | yes | no |

`--profiles-dir`, `--profile`, `--target`, `--adapter`, `--dbt-command-part`, `--scratch-schema`, `--json`, `--fail-on`, `--keep-workspace` and `--debug` can also be set in `.dbt-refmerge.toml` or a `DBT_REFMERGE_*` environment variable; see [configuration](configuration.md). A flag you don't pass never overrides those. `--project-dir`, `--format`, `--select`, `--dry-run`, `--run-id` and the model path come only from the command line.

## Options shared by several commands

| Option | Commands | Meaning |
|---|---|---|
| `--project-dir PATH` | all | The dbt project (the directory holding `dbt_project.yml`). Default: the working directory. |
| `--profiles-dir PATH` | all | Where `profiles.yml` lives. Default: dbt's own lookup (`DBT_PROFILES_DIR`, then the project directory, then `~/.dbt`). |
| `--profile NAME` | all | The dbt profile. Default: `profile:` in `dbt_project.yml`. |
| `--target NAME` | all | The profile target. Default: the profile's `target:`. |
| `--adapter NAME` | `scan`, `check`, `fix` | The warehouse, which sets the SQL dialect. Default: read from the compiled manifest or `profiles.yml`. See [adapters](configuration.md#adapters). |
| `--dbt-command-part PART` | `check`, `fix`, `cleanup` | The dbt executable, one argument per flag, e.g. `--dbt-command-part uv --dbt-command-part run --dbt-command-part dbt`. Default: `dbt`. |
| `--scratch-schema NAME` | `check`, `fix`, `cleanup` | The schema that receives the verification views. Required for these commands. See [verification](verification.md). |
| `--json` | `scan`, `check`, `fix` | Machine-readable output on stdout; see [JSON output](json-output.md). (`cleanup` always prints JSON.) |
| `--fail-on LEVEL` | `scan`, `check` | The minimum severity that makes the exit code non-zero; see [exit codes](#exit-codes). |
| `--keep-workspace` | `check`, `fix` | Keep the private working copy (snapshot, candidate files, dbt artifacts) and print its path. |
| `--debug` | all | Print the Python traceback with any error. |

## scan

```
dbt-refmerge scan [--project-dir PATH] [--adapter NAME] [--format text|json|github] [--json] [--fail-on LEVEL]
                  [--profiles-dir PATH] [--profile NAME] [--target NAME] [--debug]
```

Reads every `.sql` file under the project's `model-paths`. It reports a lead for each model where two or more CTEs import the same `ref()` or `source()`, or where a direct import can select fewer columns. No dbt command runs and nothing connects to a warehouse. If `target/manifest.json` exists, `scan` uses it to name the upstream model for duplicate imports. [Column pruning](column-pruning.md) describes supported SQL and conservative limits.

A disabled model is skipped, since dbt never builds it. `scan` reads `enabled` from the same three places dbt does, without rendering Jinja, and the first one that sets it decides:

1. The model's own `config()` calls. The last one that sets `enabled` wins, as in dbt. A call inside a Jinja `if`/`for` block, a `{% set %}` block or a macro may set it, so the model is read.
2. Its entry in a properties file (`.yml` or `.yaml`) under the `model-paths`: `config: enabled: false` for the model's name. A versioned model's entry isn't read.
3. `dbt_project.yml`'s `models:` config, by folder path under the model path: `+enabled` (or the older `enabled`) at the top of `models:`, under the project's name, under a folder, or under the model's name. The most specific path wins.

Only the literal `false` (or `False` in `config()`) skips the model. A value Jinja computes, such as `enabled=var('on', false)` or `+enabled: "{{ target.name == 'prod' }}"`, may be true when the model compiles, so the model is read, and it still overrides the places below it.

A model whose SQL doesn't start like a query, such as a Snowflake semantic view, is skipped. The first SQL word must be `with`, `select`, `from` or `values` (or the SQL starts with `(`), ignoring comments, Jinja tags, and the bodies of `{% set %}` blocks, macros and calls. A model whose SQL starts after a Jinja expression other than `config()` is always read, since the expression may render the start of the query.

Strings and comments are read with the dialect's own rules: backslash escapes in strings on Snowflake, BigQuery, Databricks, Spark, Redshift and ClickHouse; `//` comments on Snowflake; `#` comments on BigQuery and ClickHouse; `$$...$$` strings on Snowflake and `$tag$...$tag$` strings on PostgreSQL-family adapters; triple-quoted strings on BigQuery; `E'...'` strings, with backslash escapes, on PostgreSQL, DuckDB and Materialize; and `q'[...]'` strings (with any delimiter) on Oracle. Everywhere else, including PostgreSQL standard strings and Athena, a backslash is an ordinary character.

Some leads are information only (`info` in the output), and `--fail-on finding` never counts them:

- CTEs that transform a relation another CTE imports, reported as `TRANSFORM_SHARES_UPSTREAM`. A CTE is a transformation when it selects `distinct` or `top n`, calls an aggregate or a window (`over`) in its select list outside subqueries, or has a join, a second relation, `group by`, `having`, `qualify`, a set operation or a row limit after its `from`. Nested subqueries don't count, and transform evidence inside a Jinja `{% if %}` block in a CTE's body is ignored: a filtered, aliased or cast import is still an import, and two imports of one relation stay a finding. A CTE whose whole body is inside an `{% if %}` block is not counted as an import. A `ref()` inside a SQL comment or string doesn't count as a read.
- A model whose CTE list `scan` can't parse (for example `WITH RECURSIVE`, or a CTE column list), reported only when it names the same relation in two literal `ref()`/`source()` calls that are SQL (a call inside a SQL comment or string doesn't count). Its reason code is the parser's, usually `UNSUPPORTED_IMPORT_SHAPE`, `DUPLICATE_CTE_NAME` for two CTEs with one name (the lead names it, and `detail` gives both lines), or `JINJA_BRANCH_CTE` for a CTE defined in both branches of a Jinja `if`, and the parser's message is in the JSON `detail`.

A model that defines a CTE in alternative branches of a Jinja `if` (`{% if is_incremental() %}` and its `{% else %}`, say) is read once for each way its `if`/`elif`/`else` branches can render, up to 16. When one relation is imported twice in every rendering, the lead is a finding with two reason codes, `NEEDS_COMPILED_ANALYSIS` (or `UNSUPPORTED_IMPORT_SHAPE`) and `JINJA_BRANCH_CTE`, naming the imports from every rendering. `check` and `fix` never rewrite such a model, so merge those imports by hand. When no rendering imports a relation twice there is no lead; otherwise (only some renderings, a rendering `scan` can't parse either, or too many renderings) the lead is the information above.

Duplicate imports of one relation are decided once, as `check` would see them after column pruning: two `select *` imports that can be narrowed are one lead, with the codes `NEEDS_COMPILED_ANALYSIS` and `UNUSED_IMPORT_COLUMNS`. Duplicate imports that `check` can't merge as written (a computed column, a `select *` that can't be narrowed, a table alias) are a finding with `not_eligible` status and the reason in `detail`. A model can have two leads: one for duplicate imports and one for narrowing other imports.

`--format` chooses the output:

- `text` (default): one `path:line: message` line per lead, with paths relative to the project. Informational leads read `path:line: info: message` and come after all other leads.
- `json`: the [scan document](json-output.md#scan). `--json` is the same as `--format json`, and combining `--json` with another `--format` is refused.
- `github`: one GitHub Actions `::warning` workflow command per lead (`::notice` for informational leads), at the lead's line. Paths are relative to `GITHUB_WORKSPACE`, or to the working directory outside Actions. See [integrations](integrations.md).

`--fail-on finding` exits 2 when there is at least one lead that isn't information only. `scan` ignores every other level.

## check

```
dbt-refmerge check --scratch-schema NAME [--select SELECTOR] [--project-dir PATH] [--adapter NAME] [--json]
                   [--fail-on LEVEL] [--keep-workspace] [--dbt-command-part PART ...]
                   [--profiles-dir PATH] [--profile NAME] [--target NAME] [--debug]
```

1. Copies the project into a private workspace and compiles it with dbt.
2. Narrows import columns and merges eligible duplicate imports, in the copy only.
3. Compiles the rewritten models, and refuses any whose compiled SQL changed in a way the rewrite doesn't explain.
4. Proves the rest on the warehouse: it builds the original and the rewritten SQL as two views per model, compares their column types and their rows as multisets, then drops the views.

All models share one batch of dbt calls. [Verification](verification.md) covers the details.

`--select SELECTOR` takes any dbt selector (`orders`, `tag:finance`, `path:models/marts`). By default every model is checked.

In human mode, progress lines go to stderr and the per-model report goes to stdout. The report includes the diff for every model that reached the warehouse. With `--json`, stdout carries the [check document](json-output.md#check) and stderr is only used for errors.

## fix

```
dbt-refmerge fix MODEL_PATH --scratch-schema NAME [--dry-run] [--project-dir PATH] [--adapter NAME] [--json]
                 [--keep-workspace] [--dbt-command-part PART ...]
                 [--profiles-dir PATH] [--profile NAME] [--target NAME] [--debug]
```

Runs `check` for the one model at `MODEL_PATH`, which may be absolute, relative to the working directory, or relative to the project. If the merge is proven and the scratch views are gone, `fix` writes the rewritten file atomically. It first confirms the file still has the bytes that were proven; if not, it refuses with `SOURCE_CHANGED_BEFORE_APPLY`.

`--dry-run` proves the merge and prints the diff without writing.

The human output ends with `applied=<bool> dry_run=<bool> <reason>`, where the reason is one of:

- `applied`
- `dry-run`
- `not fixable`
- `model not found`

`applied=false` with a reason is a refusal, not a crash.

## cleanup

```
dbt-refmerge cleanup --run-id RUN_ID --scratch-schema NAME [--project-dir PATH] [--dbt-command-part PART ...]
                     [--profiles-dir PATH] [--profile NAME] [--target NAME] [--debug]
```

Drops the views that the `check` run with `RUN_ID` may have left in the scratch schema. That happens if the run was killed, the machine lost power, or the drop itself failed. The run id is in `check --json` (`run_id`) and has the form `20260916T120000_0123456789ab`.

Only views whose names match that run's naming pattern are dropped. Tables, and views from other runs, are never touched. `cleanup` always prints the [cleanup document](json-output.md#cleanup).

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Success, or nothing at or above `--fail-on` |
| 1 | Operational error: bad configuration, dbt failed on the project, model not found, cleanup left views behind |
| 2 | Policy: a lead that isn't information only (`scan`, or `check --fail-on finding`) or a proven, fixable merge (`check --fail-on fixable`) |
| 3 | A merge changed the model's results (`different`) |
| 4 | A merge could not be verified (`unverifiable` or `error`) |
| 130 | Interrupted (Ctrl-C) |

`check` ranks each model's result, from least to most severe: finding, fixable, different, unverifiable. `--fail-on LEVEL` fails the run when any result ranks at or above `LEVEL`, and the exit code comes from the most severe result:

| Result | `never` | `finding` | `fixable` (default) | `different` | `unverifiable` |
|---|---|---|---|---|---|
| no duplicate imports | 0 | 0 | 0 | 0 | 0 |
| a lead that was not verified (any other `not_run`) | 0 | 2 | 0 | 0 | 0 |
| proven and fixable (`snapshot_equivalent`) | 0 | 2 | 2 | 0 | 0 |
| `different` | 0 | 3 | 3 | 3 | 0 |
| `unverifiable` or `error` | 0 | 4 | 4 | 4 | 4 |

`fix` exits:

- 0 when the merge was applied, or on `--dry-run` when it could be;
- 1 when the model isn't found or an operational error occurs;
- 3 when the merge changed the results;
- 4 for any other refusal.
