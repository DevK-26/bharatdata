"""The public catalogue / readiness surface: ``GET /`` and the OpenAPI documentation of the two datasets.

``GET /`` must answer with NO database and NO Redis (it reads only the registry), must say SAMPLE until real
ingestion is verified, and must list exactly the two published datasets. The OpenAPI examples are generated from
the sample files and the real response models; the last test here proves they equal what the running API returns
for the same sample data, so they cannot drift into fiction.
"""

from __future__ import annotations

import re
import shutil
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient
from starlette.routing import Match

from api_helpers import AQI, MANDI, OUT_OF_SCOPE
from conftest import FIXTURE_RESOURCE_ID, REGISTRY_DIR
from bharatdata import __version__
from bharatdata.api import cursor as cursor_codec
from bharatdata.api import models
from bharatdata.api.main import app
from bharatdata.registry import load_registry
from bharatdata.seed import SAMPLE_DIR, load_sample_records, seed_dataset

SLUGS = sorted([MANDI, AQI])
SECRET_URL = "postgresql://secretuser:secretpw@127.0.0.1:1/secretdb"  # port 1: nothing listens


@pytest.fixture(autouse=True)
def fresh_openapi_cache():
    """FastAPI caches the schema on the app; every test here builds its own."""
    app.openapi_schema = None
    yield
    app.openapi_schema = None


@pytest.fixture
def bare_env(monkeypatch):
    """No database, no Redis, the real registry."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(REGISTRY_DIR))
    return SimpleNamespace()


@pytest.fixture
def client(bare_env):
    return TestClient(app)


def _registry_copy(tmp_path, *, extra=()):
    """A copy of the real registry (+ extra entry dicts) in a temp dir."""
    target = tmp_path / "registry"
    shutil.copytree(REGISTRY_DIR, target)
    for entry in extra:
        (target / f"{entry['slug']}.yaml").write_text(yaml.safe_dump(entry), encoding="utf-8")
    return target


def _verified_entry(slug, *, published=True):
    return {
        "slug": slug, "title": slug, "description": "Synthetic.", "sector": "testing", "ministry": "Test Ministry",
        "source_type": "api", "resource_id": FIXTURE_RESOURCE_ID, "resource_id_status": "VERIFIED",
        "source_url": "https://data.gov.in/", "format": "json", "refresh_cron": "0 * * * *",
        "expected_schema": {"id": "integer"}, "licence": "GODL-India", "attribution": "Test.", "published": published,
    }


def _routes_match(path: str) -> bool:
    scope = {"type": "http", "method": "GET", "path": path}
    return any(route.matches(scope)[0] == Match.FULL for route in app.routes)


# --- GET / -------------------------------------------------------------------------

def test_root_describes_the_service_and_exactly_the_two_published_datasets(client):
    response = client.get("/")
    assert response.status_code == 200
    body = response.json()
    assert body["service"] == "bharatdata-api" and body["version"] == __version__
    assert [d["slug"] for d in body["datasets"]] == SLUGS
    assert body["count"] == 2
    for slug in OUT_OF_SCOPE:
        assert slug not in response.text


def test_root_labels_the_data_mode_sample_and_never_hints_the_data_is_real(client):
    body = client.get("/").json()
    assert body["data_mode"] == "SAMPLE"
    assert "SAMPLE" in body["data_notice"] and "TODO_VERIFY" in body["data_notice"]
    assert "not" in body["data_notice"].lower()
    for dataset in body["datasets"]:
        assert dataset["resource_id_verified"] is False


def test_root_carries_source_licence_and_attribution_like_every_other_response(client):
    body = client.get("/").json()
    assert body["licence"]["id"] == "GODL-India"
    assert body["source"]["name"] == models.PLATFORM_NAME
    assert "not a Government of India product" in body["attribution"]
    schema = client.get("/openapi.json").json()["components"]["schemas"]["ServiceIndex"]
    assert {"source", "licence", "attribution"} <= set(schema["required"])


def test_root_links_point_at_docs_openapi_health_and_the_catalogue(client):
    links = client.get("/").json()["links"]
    assert links == {"docs": "/docs", "openapi": "/openapi.json", "health": "/health", "datasets": "/v1/datasets"}
    for path in (links["docs"], links["openapi"], links["health"]):
        assert client.get(path).status_code == 200, path


def test_every_dataset_endpoint_listed_is_a_real_route(client):
    for dataset in client.get("/").json()["datasets"]:
        endpoints = dataset["endpoints"]
        assert set(endpoints) == {"detail", "rows", "snapshots", "page", "csv"}
        assert endpoints["detail"] == f"/v1/datasets/{dataset['slug']}"
        assert endpoints["rows"] == f"/v1/datasets/{dataset['slug']}/rows"
        for name, path in endpoints.items():
            assert _routes_match(path), (name, path)
        assert dataset["title"] and dataset["sector"] and dataset["ministry"]


def test_root_answers_with_no_database_and_a_dead_one(bare_env, monkeypatch):
    assert TestClient(app).get("/").status_code == 200  # DATABASE_URL unset
    monkeypatch.setenv("DATABASE_URL", SECRET_URL)  # configured but refusing connections
    response = TestClient(app).get("/")
    assert response.status_code == 200
    assert "secretpw" not in response.text and "127.0.0.1" not in response.text


def test_root_prefixes_links_with_the_proxy_root_path(bare_env):
    """Behind Caddy the API lives under /api (uvicorn --root-path /api): the links must work from the outside."""
    body = TestClient(app, root_path="/api").get("/").json()
    assert body["links"]["docs"] == "/api/docs"
    assert body["links"]["health"] == "/api/health"
    assert body["datasets"][0]["endpoints"]["rows"] == f"/api/v1/datasets/{SLUGS[0]}/rows"


def test_root_is_read_only(client):
    assert client.post("/").status_code == 405
    assert list(client.get("/openapi.json").json()["paths"]["/"]) == ["get"]


def test_data_mode_stays_sample_while_any_published_dataset_is_unverified(bare_env, monkeypatch, tmp_path):
    registry = _registry_copy(tmp_path, extra=[_verified_entry("verified-extra")])
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(registry))
    body = TestClient(app).get("/").json()
    assert "verified-extra" in [d["slug"] for d in body["datasets"]]
    assert body["data_mode"] == "SAMPLE"  # the two real entries are still TODO_VERIFY


def test_data_mode_is_never_claimed_real_even_when_every_resource_id_is_verified(bare_env, monkeypatch, tmp_path):
    """Verified ids alone do not prove ingestion works: the root says UNVERIFIED and points at /health, not "live"."""
    registry = tmp_path / "registry"
    registry.mkdir()
    (registry / "only.yaml").write_text(yaml.safe_dump(_verified_entry("only")), encoding="utf-8")
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(registry))
    body = TestClient(app).get("/").json()
    assert body["data_mode"] == "UNVERIFIED"
    assert "/health" in body["data_notice"] and "data_notice" in body["data_notice"]
    assert "live" not in body["data_notice"].lower()


def test_a_broken_registry_is_a_generic_503_not_a_traceback(bare_env, monkeypatch, tmp_path):
    broken = tmp_path / "registry"
    broken.mkdir()
    (broken / "bad.yaml").write_text("slug: [unclosed", encoding="utf-8")
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(broken))
    response = TestClient(app).get("/")
    assert response.status_code == 503
    assert response.json() == {"detail": "the dataset catalogue is temporarily unavailable"}


# --- OpenAPI documentation -------------------------------------------------------------

def test_openapi_title_and_description_state_scope_and_sample_status(client):
    info = client.get("/openapi.json").json()["info"]
    assert info["title"] == "BharatData API" and info["version"] == __version__
    description = info["description"]
    assert "Scope: exactly 2 published datasets" in description
    assert f"`{MANDI}`" in description and f"`{AQI}`" in description
    for slug in OUT_OF_SCOPE:
        assert slug not in description
    assert "SAMPLE" in description and "data_mode" in description
    assert "Not a Government of India product" in description


def test_openapi_documents_the_root_route(client):
    operation = client.get("/openapi.json").json()["paths"]["/"]["get"]
    assert operation["summary"] and "SAMPLE" in operation["description"]
    example = operation["responses"]["200"]["content"]["application/json"]["example"]
    assert example["data_mode"] == "SAMPLE"
    models.ServiceIndex.model_validate(example)


def _examples(schema, path):
    return schema["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["examples"]


def test_openapi_has_a_labelled_sample_example_for_each_dataset_on_detail_and_rows(client):
    schema = client.get("/openapi.json").json()
    for path, model in (("/v1/datasets/{slug}/rows", models.RowsResponse), ("/v1/datasets/{slug}", models.DatasetDetail)):
        examples = _examples(schema, path)
        assert sorted(examples) == SLUGS, path
        for slug, example in examples.items():
            assert example["summary"].startswith("SAMPLE"), (path, slug)
            assert "placeholder" in example["description"].lower()
            value = example["value"]
            model.model_validate(value)  # the example is a valid instance of the documented response model
            assert value["data_notice"] == models.SAMPLE_NOTICE
            assert "SAMPLE DATA" in value["data_notice"]
            snapshot = value["snapshot"] if path.endswith("/rows") else value["latest_snapshot"]
            assert snapshot["is_sample"] is True
            assert value["source"]["resource_id"] is None and value["source"]["resource_id_verified"] is False


def test_openapi_example_rows_follow_each_datasets_declared_schema(client):
    registry = load_registry(REGISTRY_DIR)
    examples = _examples(client.get("/openapi.json").json(), "/v1/datasets/{slug}/rows")
    for slug, example in examples.items():
        rows = example["value"]["rows"]
        assert rows and example["value"]["count"] == len(rows) == example["value"]["limit"]
        for row in rows:
            assert list(row) == list(registry[slug].expected_schema)
        assert example["value"]["dataset"] == slug


def test_openapi_slug_parameter_lists_both_datasets_on_every_slug_route(client):
    paths = client.get("/openapi.json").json()["paths"]
    seen = 0
    for path, operations in paths.items():
        if "{slug}" not in path:
            continue
        slug_param = next(p for p in operations["get"]["parameters"] if p["name"] == "slug")
        assert sorted(slug_param["examples"]) == SLUGS, path
        assert slug_param["examples"][MANDI]["value"] == MANDI
        seen += 1
    assert seen == 3


def test_openapi_without_a_registry_still_serves_and_retries_the_examples_later(bare_env, monkeypatch, tmp_path):
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(tmp_path / "missing"))
    degraded = TestClient(app).get("/openapi.json")
    assert degraded.status_code == 200
    assert "examples" not in degraded.json()["paths"]["/v1/datasets/{slug}/rows"]["get"]["responses"]["200"].get("content", {}).get("application/json", {})
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(REGISTRY_DIR))
    assert sorted(_examples(TestClient(app).get("/openapi.json").json(), "/v1/datasets/{slug}/rows")) == SLUGS


def test_the_documented_examples_do_not_change_the_dataset_endpoints(client):
    """Documentation only: the same four /v1 paths, still read-only."""
    paths = client.get("/openapi.json").json()["paths"]
    assert sorted(paths) == [
        "/", "/admin/fetch-runs", "/health", "/v1/datasets", "/v1/datasets/{slug}",
        "/v1/datasets/{slug}/rows", "/v1/datasets/{slug}/snapshots",
    ]
    assert all(list(ops) == ["get"] for ops in paths.values())


# --- the examples equal what the running API returns for the same sample data ------------------

@pytest.fixture
def seeded_sample(tmp_path, monkeypatch, pg_dsn, pg_conn):
    monkeypatch.setenv("DATABASE_URL", pg_dsn)
    monkeypatch.setenv("BHARATDATA_CLEAN_DIR", str(tmp_path / "clean"))
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(REGISTRY_DIR))
    registry = load_registry(REGISTRY_DIR)
    for slug in SLUGS:
        seed_dataset(pg_conn, registry[slug], load_sample_records(slug, SAMPLE_DIR), tmp_path / "clean")
    return TestClient(app)


@pytest.mark.parametrize("slug", SLUGS)
def test_documented_rows_example_equals_the_real_response_for_the_same_sample(seeded_sample, slug):
    client = seeded_sample
    example = _examples(client.get("/openapi.json").json(), "/v1/datasets/{slug}/rows")[slug]["value"]
    real = client.get(f"/v1/datasets/{slug}/rows", params={"limit": example["limit"]}).json()
    for field in ("source", "licence", "attribution", "dataset", "data_notice", "count", "limit", "rows"):
        assert example[field] == real[field], field
    for field in ("content_hash", "row_count", "is_sample"):
        assert example["snapshot"][field] == real["snapshot"][field], field  # id and created_at are placeholders
    # The cursor pins a snapshot id (a placeholder in the example); position and filter must be the real ones.
    documented, actual = cursor_codec.decode(example["next_cursor"]), cursor_codec.decode(real["next_cursor"])
    assert documented["s"] == example["snapshot"]["id"] and actual["s"] == real["snapshot"]["id"]
    assert {k: v for k, v in documented.items() if k != "s"} == {k: v for k, v in actual.items() if k != "s"}


@pytest.mark.parametrize("slug", SLUGS)
def test_documented_detail_example_equals_the_real_response_for_the_same_sample(seeded_sample, slug):
    client = seeded_sample
    example = _examples(client.get("/openapi.json").json(), "/v1/datasets/{slug}")[slug]["value"]
    real = client.get(f"/v1/datasets/{slug}").json()
    for field in ("source", "licence", "attribution", "slug", "title", "description", "sector", "ministry",
                  "refresh_cron", "columns", "data_notice", "filters"):
        assert example[field] == real[field], field
    for field in ("content_hash", "row_count", "is_sample"):
        assert example["latest_snapshot"][field] == real["latest_snapshot"][field], field


def test_root_matches_the_catalogue_endpoint_for_the_same_data(seeded_sample):
    root = seeded_sample.get("/").json()
    catalogue = seeded_sample.get("/v1/datasets").json()
    assert sorted(d["slug"] for d in root["datasets"]) == sorted(d["slug"] for d in catalogue["datasets"]) == SLUGS
    assert all(d["data_notice"] == models.SAMPLE_NOTICE for d in catalogue["datasets"])
    assert root["data_mode"] == "SAMPLE"
    assert re.fullmatch(r"/v1/datasets/[\w-]+", root["datasets"][0]["endpoints"]["detail"])
