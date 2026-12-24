"""The free-tier deploy path: render.yaml, the container entry point and the files they must agree on.

These read the files and call the entry point's functions; they cannot prove Render accepts the Blueprint or that
the image builds (no Docker host, no Render account here). The README says so.
"""

from __future__ import annotations

import re
import tomllib

import pytest
import yaml

from conftest import REPO_ROOT
from bharatdata import serve
from bharatdata.api.main import app

RENDER = yaml.safe_load((REPO_ROOT / "render.yaml").read_text(encoding="utf-8"))


def service():
    (only,) = RENDER["services"]  # exactly one
    return only


def env_vars():
    return {item["key"]: item for item in service()["envVars"]}


# --- render.yaml -------------------------------------------------------------------------------------------------------------

def test_render_defines_exactly_one_free_docker_web_service_and_nothing_oracle_only():
    assert set(RENDER) == {"services"}  # no databases, no key-value stores, no env groups
    assert service()["type"] == "web" and service()["runtime"] == "docker" and service()["plan"] == "free"
    # worker / cron / beat / caddy stay on the Oracle stack
    assert "worker" not in {s["type"] for s in RENDER["services"]} and "cron" not in {s["type"] for s in RENDER["services"]}


def test_render_builds_the_repository_dockerfile():
    assert (REPO_ROOT / service()["dockerfilePath"]).is_file()
    assert (REPO_ROOT / service()["dockerContext"]).is_dir()


def test_the_health_check_path_is_a_real_route_that_answers_200_when_degraded():
    from fastapi.testclient import TestClient

    path = service()["healthCheckPath"]
    assert path == "/health"
    client = TestClient(app)
    assert path in client.get("/openapi.json").json()["paths"]
    response = client.get(path)
    assert response.status_code == 200  # even with no database configured: degraded, never a 5xx


def test_secrets_are_prompted_for_and_never_given_a_value_in_the_file():
    for key in ("DATABASE_URL", "REDIS_URL"):
        item = env_vars()[key]
        assert item == {"key": key, "sync": False}, key  # no value, no generateValue, no fromDatabase
    text = (REPO_ROOT / "render.yaml").read_text(encoding="utf-8")
    assert not re.search(r"postgres(ql)?://\S+:\S+@|rediss?://\S*:\S+@", text)  # no credentials in a URL


def test_every_variable_with_a_value_is_one_the_code_reads_and_the_data_dirs_match_the_image():
    from bharatdata.api import ratelimit
    from bharatdata.ingest.fetcher import RAW_DIR_ENV
    from bharatdata.seed import SEED_ON_START_ENV
    from bharatdata.store.snapshots import CLEAN_DIR_ENV

    known = {RAW_DIR_ENV, CLEAN_DIR_ENV, SEED_ON_START_ENV, ratelimit.PROXY_HOPS_ENV, ratelimit.LIMIT_ENV,
             "PYTHONUNBUFFERED", "DATABASE_URL", "REDIS_URL"}
    assert set(env_vars()) <= known
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")
    image_env = dict(pair.split("=", 1) for line in dockerfile.splitlines() if line.startswith("ENV ") for pair in line[4:].split())
    assert env_vars()[RAW_DIR_ENV]["value"] == image_env[RAW_DIR_ENV]
    assert env_vars()[CLEAN_DIR_ENV]["value"] == image_env[CLEAN_DIR_ENV]  # a directory the non-root user owns


def test_port_is_left_to_render_and_the_boot_seed_and_proxy_hop_are_on():
    assert "PORT" not in env_vars()  # Render sets it; setting it here would fight the platform
    assert env_vars()["BHARATDATA_SEED_ON_START"]["value"] == "1"
    assert env_vars()["BHARATDATA_TRUSTED_PROXY_HOPS"]["value"] == "1"
    assert "BHARATDATA_ADMIN_TOKEN" not in env_vars()  # admin API stays off on the public free deployment


# --- the image starts the server on $PORT, and compose is untouched ------------------------------------------------------------

def test_the_dockerfile_default_command_is_the_port_aware_launcher():
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    cmd = re.search(r"^CMD (\[.*\])$", dockerfile, re.M).group(1)
    assert yaml.safe_load(cmd) == ["python", "-m", "bharatdata.serve"]
    assert "EXPOSE 8000" in dockerfile  # the documented default


def test_compose_still_pins_uvicorn_on_8000_so_the_oracle_stack_is_unchanged():
    api = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]["api"]
    command = api["command"]
    assert command[:3] == ["uvicorn", "bharatdata.api.main:app", "--host"] and command[command.index("--port") + 1] == "8000"
    assert api["environment"]["BHARATDATA_TRUSTED_PROXY_HOPS"] == "1"  # Caddy is one hop


def test_the_sample_files_ship_in_the_package():
    package_data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"]["package-data"]
    assert package_data["bharatdata"] == ["sample_data/*.json"]
    ignored = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    assert "src/" not in ignored and "registry/" not in ignored  # the image build still sees the code and the registry


# --- the launcher -----------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("env", "port"), [({}, 8000), ({"PORT": ""}, 8000), ({"PORT": " 10000 "}, 10000), ({"PORT": "8080"}, 8080)])
def test_the_launcher_binds_port_when_set_and_8000_when_not(env, port):
    assert serve.port_from_env(env) == port


@pytest.mark.parametrize("bad", ["abc", "0", "70000", "-1", "80.5"])
def test_a_port_that_is_not_a_port_stops_the_launcher_loudly(bad):
    with pytest.raises(SystemExit, match="PORT must be"):
        serve.port_from_env({"PORT": bad})


@pytest.mark.parametrize(("value", "wanted"), [("1", True), ("true", True), ("YES", True), ("0", False), ("", False), ("no", False)])
def test_the_boot_seed_is_opt_in(value, wanted):
    assert serve.seed_requested({"BHARATDATA_SEED_ON_START": value}) is wanted
    assert serve.seed_requested({}) is False


def test_the_launcher_runs_uvicorn_on_all_interfaces_at_the_port(monkeypatch):
    calls = []
    monkeypatch.setattr(serve.uvicorn, "run", lambda *a, **kw: calls.append((a, kw)))
    monkeypatch.setenv("PORT", "10000")
    monkeypatch.delenv("BHARATDATA_SEED_ON_START", raising=False)
    assert serve.main() == 0
    assert calls == [(("bharatdata.api.main:app",), {"host": "0.0.0.0", "port": 10000})]


def test_the_launcher_without_port_keeps_the_old_default(monkeypatch):
    calls = []
    monkeypatch.setattr(serve.uvicorn, "run", lambda *a, **kw: calls.append(kw))
    monkeypatch.delenv("PORT", raising=False)
    serve.main()
    assert calls[0]["port"] == 8000


def test_the_server_still_starts_when_the_boot_seed_fails(monkeypatch):
    calls = []
    monkeypatch.setattr(serve.uvicorn, "run", lambda *a, **kw: calls.append(kw))
    monkeypatch.setattr(serve.seed, "seed_on_start", lambda: None)  # every attempt failed
    monkeypatch.setenv("BHARATDATA_SEED_ON_START", "1")
    assert serve.main() == 0 and len(calls) == 1


def test_the_boot_seed_runs_before_the_server_when_requested(monkeypatch):
    order = []
    monkeypatch.setattr(serve.uvicorn, "run", lambda *a, **kw: order.append("server"))
    monkeypatch.setattr(serve.seed, "seed_on_start", lambda: order.append("seed") or [])
    monkeypatch.setenv("BHARATDATA_SEED_ON_START", "1")
    serve.main()
    assert order == ["seed", "server"]


# --- the README section agrees with render.yaml and the code -----------------------------------------------------------------------

def _free_tier_section() -> str:
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    return text.split("## Free-tier deploy (Render + Neon + Upstash)")[1].split("\n## ")[0]


def test_the_readme_explains_every_variable_render_yaml_sets():
    section = _free_tier_section()
    table = section.split("### Environment variables")[1].split("###")[0]
    for key in set(env_vars()) - {"PYTHONUNBUFFERED"}:
        assert re.search(rf"^\| `[^|\n]*{key}[^|\n]*` \|", table, re.M), f"{key} is not explained in the README table"
    assert "`PORT`" in table and "BHARATDATA_ADMIN_TOKEN" in table


def test_the_readme_numbers_are_the_codes_numbers():
    from bharatdata.api import health, ratelimit

    assert env_vars()["BHARATDATA_RATE_LIMIT_PER_MINUTE"]["value"] == str(ratelimit.DEFAULT_LIMIT)
    section = _free_tier_section()
    assert f"{ratelimit.DEFAULT_LIMIT} requests a minute" in section
    assert health.PROBE_TIMEOUT == 3.0 and "3-second limit" in section


def test_the_readme_is_honest_about_sample_data_the_placeholder_url_and_what_was_not_verified():
    section = _free_tier_section()
    assert "https://<your-service>.onrender.com" in section and "placeholder: nothing is deployed" in section
    for admission in ("SAMPLE", "No real data exists yet", "No ingest, no beat", "sleeps", "Ephemeral disk", "### Not verified",
                      "Nothing here has run on Render, Neon or Upstash"):
        assert admission in section, admission
    assert "python -m bharatdata.seed --init-schema" in section
    assert "`X-Sample-Data: true`" in section and "data_notice" in section  # the labels it promises exist in the code


def test_the_labels_the_readme_promises_exist_in_the_code():
    from bharatdata.api.models import SAMPLE_NOTICE
    from bharatdata.api.pages import dataset_csv  # noqa: F401  (the route that sets X-Sample-Data)

    assert SAMPLE_NOTICE.startswith("SAMPLE DATA:")
    pages_source = (REPO_ROOT / "src" / "bharatdata" / "api" / "pages.py").read_text(encoding="utf-8")
    assert '"X-Sample-Data"' in pages_source and '-SAMPLE"' in pages_source
