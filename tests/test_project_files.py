"""Guards on the non-Python deliverables: schema, compose, env, dependency lists."""

from __future__ import annotations

import re
import tomllib

import pytest
import yaml

from conftest import REPO_ROOT


def _requirement_names(lines):
    names = set()
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#"):
            names.add(line)
    return names


def test_requirements_txt_matches_pyproject():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    declared = set(pyproject["dependencies"]) | set(pyproject["optional-dependencies"]["dev"])
    listed = _requirement_names((REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines())
    assert listed == declared


def test_compose_has_exactly_the_six_services_and_is_wired_consistently():
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert set(services) == {"caddy", "api", "ingest", "beat", "postgres", "redis"}

    # Caddy is the only public door.
    assert [name for name, svc in services.items() if "ports" in svc] == ["caddy"]
    # depends_on targets exist; named volumes are declared.
    declared_volumes = set(compose["volumes"])
    for svc in services.values():
        depends = svc.get("depends_on", [])
        assert set(depends) <= set(services)
        for mount in svc.get("volumes", []):
            source = mount.split(":")[0]
            if not source.startswith("."):
                assert source in declared_volumes, mount
    assert "bharatdata.api.main:app" in " ".join(services["api"]["command"])
    assert "bharatdata.ingest.worker" in " ".join(services["ingest"]["command"])
    # Beat: same app as the worker, runs the `beat` subcommand, keeps its state on a volume.
    beat_command = services["beat"]["command"]
    assert beat_command[:4] == ["celery", "-A", "bharatdata.ingest.worker", "beat"]
    assert "worker" not in beat_command
    beat_state = beat_command[beat_command.index("-s") + 1]
    assert any(m.endswith(f":{beat_state.rsplit('/', 1)[0]}") for m in services["beat"]["volumes"])
    assert "redis" in services["beat"]["depends_on"] and "ports" not in services["beat"]
    # The admin token is plumbed to the api, defaulting to empty (= admin API disabled).
    assert services["api"]["environment"]["BHARATDATA_ADMIN_TOKEN"] == "${BHARATDATA_ADMIN_TOKEN:-}"
    # The schema is mounted for first boot, and the file it mounts exists.
    assert any(m.startswith("./db/schema.sql:") for m in services["postgres"]["volumes"])
    assert (REPO_ROOT / "db" / "schema.sql").is_file()
    assert (REPO_ROOT / "deploy" / "caddy" / "Caddyfile").is_file()


def test_caddy_routes_api_to_the_api_service():
    caddyfile = (REPO_ROOT / "deploy" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    assert "reverse_proxy api:8000" in caddyfile
    assert "{$DOMAIN}" in caddyfile


def test_env_example_has_a_blank_api_key_and_no_secrets():
    env = dict(
        line.split("=", 1)
        for line in (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    )
    assert env["DATA_GOV_IN_API_KEY"] == ""
    assert {"DOMAIN", "POSTGRES_PASSWORD", "DATABASE_URL", "REDIS_URL", "BHARATDATA_RAW_DIR"} <= set(env)
    assert env["BHARATDATA_ADMIN_TOKEN"] == ""


def test_gitignore_protects_secrets_and_raw_contents():
    lines = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env" in lines
    assert "data/raw/*" in lines and "!data/raw/.gitkeep" in lines
    assert "CLAUDE.md" in lines  # working notes for the coding assistant stay out of the published repository
    # Build prompts, assistant logs and internal planning documents are working files, not part of the repository.
    for pattern in ("prompt-*.md", "claude-*.log", "BLUEPRINT.md", "BUILD-SPRINT.md"):
        assert pattern in lines, pattern


def test_no_api_key_literal_in_source():
    """The key comes from the environment; no source file may assign one."""
    pattern = re.compile(r"""api[_-]?key\s*=\s*["'][^"']{8,}["']""", re.IGNORECASE)
    for path in (REPO_ROOT / "src").rglob("*.py"):
        assert not pattern.search(path.read_text(encoding="utf-8")), path


# --- db/schema.sql ----------------------------------------------------------

SCHEMA = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")


def _table_body(name: str) -> str:
    match = re.search(rf"CREATE TABLE {name} \((.*?)\n\);", SCHEMA, re.DOTALL)
    assert match, f"table {name} missing from schema.sql"
    return match.group(1)


@pytest.mark.parametrize(
    ("table", "columns"),
    [
        ("datasets", ["slug", "title", "ministry", "sector", "source_type", "resource_id", "source_url",
                      "refresh_cron", "licence", "attribution", "expected_schema"]),
        ("snapshots", ["dataset_id", "content_hash", "row_count", "created_at", "parquet_path"]),
        ("fetch_runs", ["dataset_id", "started_at", "finished_at", "status", "records_fetched", "error"]),
        ("api_keys", ["key_hash", "email", "daily_limit", "revoked"]),
        ("users", ["email", "created_at"]),
    ],
)
def test_schema_tables_have_the_required_columns(table, columns):
    body = _table_body(table)
    for column in columns:
        assert re.search(rf"^\s+{column}\s", body, re.MULTILINE), f"{table}.{column}"


def test_schema_foreign_keys_and_indexes():
    assert "dataset_id          bigint      NOT NULL REFERENCES datasets (id)" in _table_body("fetch_runs")
    assert "REFERENCES datasets (id)" in _table_body("snapshots")
    for index in ("datasets_search_idx", "fetch_runs_dataset_started_idx",
                  "snapshots_dataset_created_idx", "users_email_lower_key"):
        assert f"INDEX {index}" in SCHEMA


def test_schema_parses_with_the_real_postgres_parser():
    """Syntax only. Behaviour was checked on a real server by scripts/verify_schema_pg.py."""
    import pglast

    statements = pglast.parse_sql(SCHEMA)
    assert len(statements) > 20


def test_reference_data_files_are_declared_as_package_data():
    """`pip install .` (the Dockerfile) only ships the YAML reference data if pyproject lists it."""
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared = pyproject["tool"]["setuptools"]["package-data"]["bharatdata.clean"]
    data_dir = REPO_ROOT / "src" / "bharatdata" / "clean" / "data"
    assert declared == ["data/*.yaml"]
    assert {p.name for p in data_dir.glob("*.yaml")} == {"states.yaml", "districts.yaml"}


# --- data volumes: compose, Dockerfile, .env.example and the code's own env config must agree ------------
# Docker cannot be run where this was written, so these read the files; they cannot prove the containers
# start. They pin the wiring that was once wrong: `ingest` wrote snapshots where `api` could not see them,
# at a default path (/app/data/clean) the non-root user cannot create.

DATA_ROOT = "/data"


def _compose_services():
    return yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]


def _mounts(service: dict) -> dict[str, tuple[str, str]]:
    """{container path: (named volume or host path, mode)} for one service's `volumes:` entries."""
    mounts = {}
    for spec in service.get("volumes", []):
        source, target, *mode = spec.split(":")
        mounts[target] = (source, mode[0] if mode else "rw")
    return mounts


def _dockerfile() -> str:
    """The Dockerfile with line continuations joined, so one instruction is one line."""
    return (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")


def _dockerfile_env() -> dict[str, str]:
    env = {}
    for line in _dockerfile().splitlines():
        if line.startswith("ENV "):
            for pair in line[4:].split():
                key, _, value = pair.partition("=")
                env[key] = value
    return env


def test_ingest_writes_and_api_reads_the_same_clean_zone_volume():
    from bharatdata.store.snapshots import CLEAN_DIR_ENV

    services = _compose_services()
    ingest, api = services["ingest"], services["api"]
    clean_dir = ingest["environment"][CLEAN_DIR_ENV]
    # both services are pointed at the same directory through the variable the code actually reads ...
    assert api["environment"][CLEAN_DIR_ENV] == clean_dir
    assert clean_dir.startswith(DATA_ROOT + "/") and not clean_dir.startswith("/app")  # not the relative default
    # ... and that directory is the same named volume in both
    ingest_volume, ingest_mode = _mounts(ingest)[clean_dir]
    api_volume, api_mode = _mounts(api)[clean_dir]
    assert ingest_volume == api_volume
    assert ingest_volume in yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["volumes"]
    # the writer is read-write, the reader is read-only (the API never writes a snapshot)
    assert (ingest_mode, api_mode) == ("rw", "ro")


def test_the_raw_zone_is_ingests_own_volume_and_never_reaches_the_api():
    from bharatdata.ingest.fetcher import RAW_DIR_ENV
    from bharatdata.store.snapshots import CLEAN_DIR_ENV

    services = _compose_services()
    ingest, api = services["ingest"], services["api"]
    raw_dir = ingest["environment"][RAW_DIR_ENV]
    assert raw_dir.startswith(DATA_ROOT + "/") and not raw_dir.startswith("/app")
    raw_volume, raw_mode = _mounts(ingest)[raw_dir]
    assert raw_mode == "rw"
    clean_volume = _mounts(ingest)[ingest["environment"][CLEAN_DIR_ENV]][0]
    assert raw_volume != clean_volume  # separate volumes: wiping or restoring one cannot touch the other
    # The API does not read raw files (nothing under src/bharatdata/api touches the raw zone), so it gets no access.
    assert RAW_DIR_ENV not in api["environment"]
    assert raw_volume not in {source for source, _ in _mounts(api).values()}
    api_sources = "".join(p.read_text(encoding="utf-8") for p in (REPO_ROOT / "src" / "bharatdata" / "api").glob("*.py"))
    assert "raw_zone_dir" not in api_sources and "RAW_DIR_ENV" not in api_sources and "read_raw_files" not in api_sources


def test_every_declared_volume_is_mounted_by_some_service():
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    mounted = {source for svc in compose["services"].values() for source, _ in _mounts(svc).values()}
    assert set(compose["volumes"]) <= mounted


def test_the_image_creates_and_chowns_every_data_directory_for_the_unprivileged_user():
    dockerfile = _dockerfile()
    services = _compose_services()
    from bharatdata.ingest.fetcher import RAW_DIR_ENV
    from bharatdata.store.snapshots import CLEAN_DIR_ENV

    beat_state = services["beat"]["command"][services["beat"]["command"].index("-s") + 1].rsplit("/", 1)[0]
    needed = {
        services["ingest"]["environment"][RAW_DIR_ENV],
        services["ingest"]["environment"][CLEAN_DIR_ENV],
        beat_state,
    }
    run = next(line for line in dockerfile.splitlines() if line.startswith("RUN useradd"))
    mkdir = re.search(r"mkdir -p ([^&]+)", run).group(1).split()
    chown = re.search(r"chown (\S+) ([^&]+)", run)
    assert needed <= set(mkdir)
    assert chown.group(1) == "bharat" and needed <= set(chown.group(2).split())
    # nothing after the last USER runs as root, and that user is the one that owns the directories
    users = [line.split()[1] for line in dockerfile.splitlines() if line.startswith("USER ")]
    assert users == ["bharat"]
    assert dockerfile.index("USER bharat") > dockerfile.index(run)


def test_the_image_defaults_agree_with_compose_so_a_bare_docker_run_works_too():
    from bharatdata.ingest.fetcher import RAW_DIR_ENV
    from bharatdata.store.snapshots import CLEAN_DIR_ENV

    ingest_env = _compose_services()["ingest"]["environment"]
    image_env = _dockerfile_env()
    assert image_env[RAW_DIR_ENV] == ingest_env[RAW_DIR_ENV]
    assert image_env[CLEAN_DIR_ENV] == ingest_env[CLEAN_DIR_ENV]


def test_env_example_documents_the_same_data_directories_as_compose():
    from bharatdata.ingest.fetcher import RAW_DIR_ENV
    from bharatdata.store.snapshots import CLEAN_DIR_ENV

    env = dict(
        line.split("=", 1)
        for line in (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    )
    ingest_env = _compose_services()["ingest"]["environment"]
    assert env[RAW_DIR_ENV] == ingest_env[RAW_DIR_ENV]
    assert env[CLEAN_DIR_ENV] == ingest_env[CLEAN_DIR_ENV]


# --- the /api prefix: Caddy strips it, so the app must be told about it ---------------------------------

def test_the_api_is_told_the_prefix_that_caddy_strips():
    """Without --root-path the interactive docs page asks for /openapi.json at the site root, which Caddy does
    not send to the api (checked against a local uvicorn: the page asks for /openapi.json vs /api/openapi.json)."""
    caddyfile = (REPO_ROOT / "deploy" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    prefix = re.search(r"handle (/\w+)/\*", caddyfile).group(1)
    assert f"uri strip_prefix {prefix}" in caddyfile and "reverse_proxy api:8000" in caddyfile
    command = _compose_services()["api"]["command"]
    assert command[command.index("--root-path") + 1] == prefix
    assert command[:2] == ["uvicorn", "bharatdata.api.main:app"]  # still the real app, still on 8000
    assert command[command.index("--port") + 1] == "8000"
