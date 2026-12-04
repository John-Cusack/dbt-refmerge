"""``scan`` skips models dbt never builds: ``enabled`` set to the literal ``false`` in ``dbt_project.yml`` (by
folder path), in a properties file, or in the model's own ``config()``, with dbt's precedence. Also refs in SQL
comments for models the source parser refuses. Every project here is synthetic."""

from pathlib import Path

import pytest

from dbt_refmerge.config import AppConfig
from dbt_refmerge.domain import ReasonCode
from dbt_refmerge.orchestrator import RefmergeService, ScanRequest, scan_model

DUPLICATE = (
    "with a as (select k from {{ ref('x') }})\n, b as (select k, v from {{ ref('x') }})\n"
    "select a.k, b.v from a join b on a.k = b.k\n"
)


def _project(name: str = "p", models: str = "", model_paths: str = "") -> str:
    return f"name: {name}\nprofile: p\n{model_paths}" + (f"models:\n{models}" if models else "")


def _scanned(root: Path) -> list[str]:
    """The project-relative model files scan gives a lead for."""
    findings = RefmergeService().scan(ScanRequest(config=AppConfig(project_dir=root, adapter="snowflake"))).findings
    return sorted({f.source_path.relative_to(root).as_posix() for f in findings})


def _models(*paths: str, body: str = DUPLICATE) -> dict[str, str]:
    return dict.fromkeys(paths, body)


# ---------------------------------------------------------------- dbt_project.yml


@pytest.mark.parametrize(
    "models",
    [
        "  p:\n    staging:\n      +enabled: false\n",
        "  p:\n    staging:\n      enabled: false\n",
        "  p:\n    staging:\n      + enabled: false\n",
        "  p:\n    staging:\n      +enabled: no\n",
    ],
    ids=["plus-prefixed", "legacy-unprefixed", "spaced-plus", "yaml-no"],
)
def test_a_folder_disabled_in_dbt_project_yml_is_skipped(make_project, models):
    root = make_project(
        {"dbt_project.yml": _project(models=models), **_models("models/staging/a.sql", "models/marts/b.sql")}
    )

    assert _scanned(root) == ["models/marts/b.sql"]


def test_models_disabled_at_the_top_of_the_models_config_are_all_skipped(make_project):
    root = make_project(
        {
            "dbt_project.yml": _project(models="  +enabled: false\n"),
            **_models("models/a.sql", "models/sub/b.sql"),
        }
    )

    assert _scanned(root) == []


@pytest.mark.parametrize(
    ("models", "scanned"),
    [
        (
            "  p:\n    +enabled: false\n    staging:\n      +enabled: true\n",
            ["models/staging/a.sql", "models/staging/deep/c.sql"],
        ),
        (
            "  p:\n    staging:\n      +enabled: false\n      deep:\n        +enabled: true\n",
            ["models/marts/b.sql", "models/staging/deep/c.sql"],
        ),
        (
            "  p:\n    staging:\n      +enabled: false\n      a:\n        +enabled: true\n",
            ["models/marts/b.sql", "models/staging/a.sql"],
        ),
        (
            "  p:\n    staging:\n      +enabled: false\n      +enabled: true\n",
            ["models/marts/b.sql", "models/staging/a.sql", "models/staging/deep/c.sql"],
        ),
    ],
    ids=["folder-over-project", "subfolder-over-folder", "model-over-folder", "later-key-in-one-level"],
)
def test_the_most_specific_path_in_dbt_project_yml_wins(make_project, models, scanned):
    root = make_project(
        {
            "dbt_project.yml": _project(models=models),
            **_models("models/staging/a.sql", "models/marts/b.sql", "models/staging/deep/c.sql"),
        }
    )

    assert _scanned(root) == scanned


def test_folders_are_read_under_the_model_path_they_are_in(make_project):
    root = make_project(
        {
            "dbt_project.yml": _project(
                model_paths="model-paths: ['dbt/models']\n", models="  p:\n    staging:\n      +enabled: false\n"
            ),
            **_models("dbt/models/staging/a.sql", "dbt/models/b.sql"),
        }
    )

    assert _scanned(root) == ["dbt/models/b.sql"]


def test_only_the_project_s_own_name_reaches_its_folders(make_project):
    other_package = "  other:\n    staging:\n      +enabled: false\n"
    root = make_project({"dbt_project.yml": _project(models=other_package), **_models("models/staging/a.sql")})

    assert _scanned(root) == ["models/staging/a.sql"]


def test_without_a_project_name_only_the_top_of_the_models_config_applies(make_project):
    root = make_project(
        {
            "dbt_project.yml": "profile: p\nmodels:\n  +enabled: false\n  p:\n    +enabled: true\n",
            **_models("models/a.sql"),
        }
    )

    assert _scanned(root) == []


@pytest.mark.parametrize(
    ("models", "skipped"),
    [
        ("  p:\n    enabled:\n      +enabled: false\n", "models/enabled/b.sql"),
        ("  p:\n    staging: false\n", None),
        ("  p:\n    2024:\n      +enabled: false\n", None),
    ],
    ids=["folder-named-enabled", "level-not-a-mapping", "non-string-folder-key"],
)
def test_keys_that_are_not_enabled_settings_are_not_read_as_one(make_project, models, skipped):
    # dbt reads `enabled: {...}` as a folder, a level that isn't a mapping as no config, and matches folder
    # names as strings.
    paths = ["models/2024/c.sql", "models/enabled/b.sql", "models/staging/a.sql"]
    root = make_project({"dbt_project.yml": _project(models=models), **_models(*paths)})

    assert _scanned(root) == [path for path in paths if path != skipped]


@pytest.mark.parametrize(
    "value",
    ["\"{{ target.name == 'prod' }}\"", "\"{{ var('on', false) }}\"", "'false'", "0", "null"],
    ids=["jinja-expression", "jinja-var", "string", "zero", "null"],
)
def test_an_enabled_value_that_is_not_the_literal_false_stays_scanned(make_project, value):
    root = make_project(
        {
            "dbt_project.yml": _project(models=f"  p:\n    +enabled: false\n    staging:\n      +enabled: {value}\n"),
            "models/properties.yml": f"version: 2\nmodels:\n  - name: b\n    config:\n      enabled: {value}\n",
            **_models("models/staging/a.sql", "models/b.sql", "models/c.sql"),
        }
    )

    assert _scanned(root) == ["models/b.sql", "models/staging/a.sql"]


def test_an_unreadable_dbt_project_yml_disables_nothing(make_project):
    root = make_project({"dbt_project.yml": "name: p\nmodels: [unclosed\n", **_models("models/a.sql")})

    assert _scanned(root) == ["models/a.sql"]


# ---------------------------------------------------------------- properties files


@pytest.mark.parametrize("filename", ["models/schema.yml", "models/staging/_props.yaml"])
def test_a_model_disabled_in_a_properties_file_is_skipped(make_project, filename):
    props = "version: 2\nmodels:\n  - name: a\n    config:\n      enabled: false\n  - name: b\n"
    root = make_project({filename: props, **_models("models/staging/a.sql", "models/b.sql")})

    assert _scanned(root) == ["models/b.sql"]


def test_properties_files_outside_the_model_paths_are_not_read(make_project):
    props = "version: 2\nmodels:\n  - name: a\n    config:\n      enabled: false\n"
    root = make_project({"other/schema.yml": props, **_models("models/a.sql")})

    assert _scanned(root) == ["models/a.sql"]


@pytest.mark.parametrize(
    "props",
    [
        "version: 2\nmodels:\n  - name: a\n    description: enabled elsewhere\n",
        "version: 2\nmodels:\n  - name: a\n    versions:\n      - v: 1\n    config:\n      enabled: false\n",
        "version: 2\nmodels:\n  - a\n  - name: 1\n    config: {enabled: false}\n  - name: a\n    config: [enabled]\n",
        "version: 2\nmodels: {a: {config: {enabled: false}}}\n",
        "- enabled: false\n",
        "version: 2\nmodels:\n  - name: a\n    config:\n      enabled: false\n  bad: [unclosed\n",
        "version: 2\nmodels:\n  - name: a\n    config:\n      materialized: table\n",
    ],
    ids=[
        "no-config",
        "versioned-model",
        "malformed-entries",
        "models-not-a-list",
        "not-a-mapping",
        "unreadable-yaml",
        "config-without-enabled",
    ],
)
def test_properties_that_do_not_disable_a_model_leave_it_scanned(make_project, props):
    root = make_project({"models/schema.yml": props, **_models("models/a.sql")})

    assert _scanned(root) == ["models/a.sql"]


@pytest.mark.parametrize(
    ("second", "scanned"),
    [("false", []), ("true", ["models/a.sql"])],
    ids=["both-disable-it", "one-enables-it"],
)
def test_a_model_in_two_properties_files_is_disabled_only_when_both_disable_it(make_project, second, scanned):
    props = "version: 2\nmodels:\n  - name: a\n    config:\n      enabled: {}\n"
    root = make_project(
        {
            "models/one.yml": props.format("false"),
            "models/two.yml": props.format(second),
            **_models("models/a.sql"),
        }
    )

    assert _scanned(root) == scanned


# ---------------------------------------------------------------- precedence: config() > properties > project


def _precedence_project(make_project, *, project: str, props: str | None, in_file: str) -> Path:
    files = {
        "dbt_project.yml": _project(models=f"  p:\n    +enabled: {project}\n"),
        "models/a.sql": f"{in_file}\n{DUPLICATE}",
    }
    if props is not None:
        files["models/schema.yml"] = f"version: 2\nmodels:\n  - name: a\n    config:\n      enabled: {props}\n"
    return make_project(files)


@pytest.mark.parametrize(
    ("project", "props", "in_file", "scanned"),
    [
        ("false", None, "{{ config(enabled=true) }}", True),
        ("false", None, "{{ config(enabled=var('on', true)) }}", True),
        ("false", None, "{% if var('on') %}{{ config(enabled=true) }}{% endif %}", True),
        ("false", None, "{{ config(materialized='table') }}", False),
        ("false", "true", "", True),
        ("true", "false", "", False),
        ("false", "\"{{ var('on', true) }}\"", "", True),
        ("true", "false", "{{ config(enabled=true) }}", True),
        ("true", "true", "{{ config(enabled=false) }}", False),
        ("false", "false", "{{ config(enabled=true) }}", True),
    ],
    ids=[
        "in-file-true-over-folder",
        "in-file-jinja-over-folder",
        "in-file-conditional-over-folder",
        "in-file-other-settings-defer",
        "properties-true-over-folder",
        "properties-false-over-folder",
        "properties-jinja-over-folder",
        "in-file-true-over-properties",
        "in-file-false-over-both",
        "in-file-true-over-both",
    ],
)
def test_in_file_config_beats_properties_which_beat_dbt_project_yml(make_project, project, props, in_file, scanned):
    root = _precedence_project(make_project, project=project, props=props, in_file=in_file)

    assert _scanned(root) == (["models/a.sql"] if scanned else [])


# ---------------------------------------------------------------- refs in comments, when the parser refuses


@pytest.mark.parametrize(
    ("dialect", "hidden"),
    [
        (None, "-- was: join {{ ref('x') }} as c on a.k = c.k\n"),
        (None, "/* {{ ref('x') }} */\n"),
        ("snowflake", "// was: join {{ ref('x') }}\n"),
        (None, "where a.note <> '{{ ref('x') }}'\n"),
    ],
    ids=["line-comment", "block-comment", "snowflake-comment", "string"],
)
def test_a_ref_that_is_not_sql_is_not_a_repeated_read_in_a_model_the_parser_refuses(dialect, hidden):
    # The parser refuses `with {{ name() }} as (...)`, so scan falls back to counting literal calls.
    raw = f"with {{{{ name() }}}} as (select k from {{{{ ref('x') }}}})\nselect k from a\n{hidden}".encode()

    assert scan_model(raw, None, "model.p.m", Path("m.sql"), "lower", dialect) == []


def test_two_reads_that_are_sql_still_give_the_info_lead_in_a_model_the_parser_refuses():
    raw = (
        b"with {{ name() }} as (select k from {{ ref('x') }})\n-- note\n"
        b"select k from a join {{ ref('x') }} as c on a.k = c.k\n"
    )

    [finding] = scan_model(raw, None, "model.p.m", Path("m.sql"), "lower", None)
    assert (finding.reason_codes, finding.relation, finding.line) == (
        (ReasonCode.UNSUPPORTED_IMPORT_SHAPE,),
        "ref('x')",
        1,
    )
