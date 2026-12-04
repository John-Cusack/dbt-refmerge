# JSON output

`scan --json` (or `--format json`), `check --json` and `fix --json` print one JSON document on stdout. `cleanup` always does. Everything else (progress, errors) goes to stderr.

The `scan` and `check` documents carry `"schema_version": "1"`. Within a schema version, fields are only ever added, never renamed or removed, and [reason codes](reason-codes.md) keep their names. Parse leniently: ignore fields you don't know.

Project-relative paths (`check` and `fix`) use forward slashes on every platform. Absolute paths (`project_dir`, and `scan`'s `source_path`) use the platform's separator.

## scan

```json
{
  "schema_version": "1",
  "command": "scan",
  "project_dir": "/work/analytics",
  "summary": {"findings": 1, "info": 0, "failing": 1},
  "findings": [
    {
      "model_unique_id": "model.analytics.orders",
      "source_path": "/work/analytics/models/orders.sql",
      "upstream_unique_id": "model.analytics.stg_orders",
      "cte_names": ["orders", "order_financials"],
      "status": "needs_compiled_analysis",
      "reason_codes": ["NEEDS_COMPILED_ANALYSIS"],
      "line": 1,
      "severity": "finding",
      "relation": "ref('stg_orders')",
      "detail": ""
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `model_unique_id` | The dbt unique id, when `target/manifest.json` names the file. Otherwise `model.<file stem>`. |
| `source_path` | Absolute path of the model file. |
| `upstream_unique_id` | The imported model or source, when the manifest resolves it. Otherwise `""`. |
| `cte_names` | The CTEs involved, as spelled in the source: duplicate imports, imports that can be narrowed, or every CTE reading a shared relation. For a model that couldn't be parsed, empty, except that a `JINJA_BRANCH_CTE` lead names the CTE defined in alternative branches and a `DUPLICATE_CTE_NAME` lead names the repeated CTE. A column-pruning lead leaves out imports that a duplicate-import lead already names. |
| `status` | `needs_compiled_analysis`, or `not_eligible` when there is nothing for `check` to do: `TRANSFORM_SHARES_UPSTREAM` leads (nothing to merge), imports found by reading a model's Jinja if/else branches (`check` never rewrites such a model), and duplicate imports `check` can't merge as written (`UNSUPPORTED_IMPORT_SHAPE`, or `detail` says why). |
| `reason_codes` | `NEEDS_COMPILED_ANALYSIS` for duplicate imports (followed by `UNUSED_IMPORT_COLUMNS` when `check` narrows them before merging), `UNUSED_IMPORT_COLUMNS` for column pruning, `UNSUPPORTED_IMPORT_SHAPE` when `scan` can't read an import, `TRANSFORM_SHARES_UPSTREAM` when a transformation reads an imported relation, `DUPLICATE_CTE_NAME`, or `JINJA_BRANCH_CTE`. A relation imported twice in every rendering of a model's Jinja if/else branches has two: `NEEDS_COMPILED_ANALYSIS` or `UNSUPPORTED_IMPORT_SHAPE`, then `JINJA_BRANCH_CTE`. See [reason codes](reason-codes.md). |
| `line` | 1-based line of the first CTE involved (the first transformation for `TRANSFORM_SHARES_UPSTREAM`), the first projection that can be narrowed, or, for a model that couldn't be parsed, the first repeated `ref()`/`source()` call. |
| `severity` | `finding`, or `info` for information that `--fail-on finding` never counts: `TRANSFORM_SHARES_UPSTREAM`, and models `scan` couldn't parse. |
| `relation` | The `ref()` or `source()` call involved, as it reads in the source, such as `ref('stg_orders')` or `source('raw', 'orders')`. |
| `detail` | Why a model couldn't be parsed, when it couldn't (also on a lead found by reading its Jinja branches one at a time), or why `check` can't merge duplicate imports as written, such as `b computes v::date as d`. Otherwise `""`. |
| `summary.findings` | The number of leads in `findings`, of either severity. |
| `summary.info` | How many of them have severity `info`. |
| `summary.failing` | How many of them have severity `finding`: `--fail-on finding` exits 2 exactly when this is above 0. |

## check

```json
{
  "schema_version": "1",
  "command": "check",
  "run_id": "20260916T120000_0123456789ab",
  "project_dir": "/work/analytics",
  "dbt": {
    "version": "1.10.4",
    "adapter_type": "postgres",
    "manifest_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json"
  },
  "summary": {
    "models_scanned": 2,
    "findings": 1,
    "fixable": 1,
    "different": 0,
    "unverifiable": 0,
    "errors": 0
  },
  "models": [
    {
      "model_unique_id": "model.analytics.orders",
      "source_path": "models/orders.sql",
      "status": "snapshot_equivalent",
      "reason_codes": ["OK"],
      "warning_codes": [],
      "fixable": true,
      "equality": {
        "schema_equal": true,
        "baseline_rows": 1204,
        "candidate_rows": 1204,
        "baseline_only_occurrences": 0,
        "candidate_only_occurrences": 0
      },
      "diff": "--- a/models/orders.sql\n+++ b/models/orders.sql\n@@ ...",
      "scratch_relations": [
        {"database": "analytics", "schema": "refmerge_scratch", "identifier": "dbt_refmerge_baseline_000_0123456789ab_1a2b3c4d"},
        {"database": "analytics", "schema": "refmerge_scratch", "identifier": "dbt_refmerge_candidate_000_0123456789ab_1a2b3c4d"}
      ]
    }
  ],
  "workspace": null,
  "cleanup": {"complete": true, "objects": []}
}
```

| Field | Meaning |
|---|---|
| `run_id` | Identifies the run's scratch views; pass it to `cleanup --run-id`. |
| `dbt.version` | The dbt version reported by `dbt --version`. |
| `summary.models_scanned` | Models selected and compiled. |
| `summary.findings` | Models whose merge was proven equivalent. |
| `summary.fixable` | Models `fix` would apply (proven, and cleanup completed). |
| `summary.different` / `unverifiable` / `errors` | Models with that status. |
| `models[]` | One entry per selected model, sorted by `model_unique_id`. |
| `models[].source_path` | Relative to the project. |
| `models[].status` | `not_run`, `snapshot_equivalent`, `different`, `unverifiable` or `error`; see [statuses](verification.md#statuses). |
| `models[].fixable` | Whether `fix` would write this model. |
| `models[].equality` | Row counts from the comparison. All zero when the model didn't reach it. |
| `models[].diff` | Unified diff of the rewrite. Empty unless the model reached the warehouse. |
| `models[].scratch_relations` | The views created for this model. They are dropped by the end of the run. |
| `workspace` | Path of the kept workspace with `--keep-workspace`, else `null`. |
| `cleanup.complete` | `false` if any scratch view might remain. If so, run `cleanup --run-id`. |

## fix

```json
{
  "applied": true,
  "dry_run": false,
  "reason": "applied",
  "model_unique_id": "model.analytics.orders",
  "status": "snapshot_equivalent",
  "reason_codes": ["OK"],
  "diff": "--- a/models/orders.sql\n+++ b/models/orders.sql\n@@ ..."
}
```

`reason` is one of:
- `applied`;
- `dry-run`;
- `not fixable` (see `status` and `reason_codes`).

When the model isn't found, `fix` prints `fix: model not found` on stderr and exits 1 without a document.

## cleanup

```json
{
  "run_id": "20260916T120000_0123456789ab",
  "schema": "refmerge_scratch",
  "dropped": ["dbt_refmerge_baseline_000_0123456789ab_1a2b3c4d"],
  "remaining": [],
  "complete": true
}
```

`dropped` lists the views this call dropped, and `remaining` lists views of the run that still exist. `cleanup` exits 1 when `complete` is `false`.
