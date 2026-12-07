"""The server-rendered dataset page and the CSV download: real Postgres, real Parquet, real DuckDB/pyarrow.

The Phase 2 spec asks for one test per page asserting the title, a known row value, the attribution
text and the CSV content type; those are the first two tests below. The failure modes (404, 503) live in
test_api_v1.py; here is what a visitor sees when everything works.
"""

from __future__ import annotations

import csv
import html
import io
from datetime import timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api_helpers import AQI, MANDI, OUT_OF_SCOPE, aqi_rows, golden_clean, real_entry, seed_golden, seed_snapshot
from conftest import REGISTRY_DIR
from bharatdata.api.main import app
from bharatdata.store.content import prepare
from bharatdata.store.query import CSV_BATCH_ROWS


@pytest.fixture
def env(tmp_path, monkeypatch, pg_dsn, pg_conn):
    monkeypatch.setenv("DATABASE_URL", pg_dsn)
    monkeypatch.setenv("BHARATDATA_CLEAN_DIR", str(tmp_path / "clean"))
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(REGISTRY_DIR))
    return SimpleNamespace(conn=pg_conn, clean=tmp_path / "clean", tmp=tmp_path)


@pytest.fixture
def client(env):
    return TestClient(app)


def csv_cells(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text, newline="")))


# --- GET /datasets/{slug}: the page ----------------------------------------------------------------

@pytest.mark.parametrize(
    ("slug", "known_cell"), [(MANDI, "Sirathu"), (AQI, "Anand Vihar, Delhi - DPCC")], ids=["mandi", "aqi"]
)
def test_the_page_has_the_title_freshness_a_known_row_the_csv_link_and_the_attribution(client, env, slug, known_cell):
    snapshot = seed_golden(env.conn, slug, env.clean)
    entry = real_entry(slug)

    response = client.get(f"/datasets/{slug}")

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    page = response.text
    assert f"<title>{html.escape(entry.title)} · BharatData</title>" in page
    assert f"<h1>{html.escape(entry.title)}</h1>" in page
    assert f"<td>{known_cell}</td>" in page  # a real cleaned row, in the table
    assert html.escape(entry.attribution) in page  # the dataset's own attribution, whole
    assert html.escape(entry.licence_name) in page and "Government Open Data License – India (GODL)" in page
    assert "Not a Government of India product." in page
    # freshness: when the data last changed, from the latest snapshot
    assert f'<time datetime="{snapshot.created_at.astimezone(timezone.utc).isoformat()}">' in page
    assert f"snapshot #{snapshot.id}, {snapshot.row_count} rows" in page
    assert f'href="{slug}.csv"' in page  # a relative link to the download
    # the page ships no script and says so to the browser
    assert "<script" not in page
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("slug", [MANDI, AQI], ids=["mandi", "aqi"])
def test_the_csv_download_has_the_csv_content_type_the_whole_snapshot_and_its_provenance(client, env, slug):
    snapshot = seed_golden(env.conn, slug, env.clean)
    entry = real_entry(slug)

    response = client.get(f"/datasets/{slug}.csv")

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["content-disposition"] == f'attachment; filename="{slug}-{snapshot.id}.csv"'
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-licence"] == "GODL-India"
    assert response.headers["x-source"].startswith(entry.ministry) and "data.gov.in" in response.headers["x-source"]
    assert "GODL" in response.headers["x-attribution"]
    assert "not a Government of India product" in response.headers["x-attribution"]
    assert (response.headers["x-snapshot-id"], response.headers["x-snapshot-hash"]) == (str(snapshot.id), snapshot.content_hash)
    cells = csv_cells(response.text)
    assert cells[0] == list(entry.expected_schema)
    expected = [  # every cleaned row in snapshot order, cells written out the plain way (None -> empty, the rest str())
        ["" if row[c] is None else str(row[c]) for c in entry.expected_schema]
        for row in prepare(golden_clean(slug), entry.expected_schema).records
    ]
    assert cells[1:] == expected


def test_the_page_shows_only_the_first_50_rows_of_a_bigger_snapshot(client, env):
    seed_snapshot(env.conn, real_entry(AQI), aqi_rows(120), env.clean)
    page = client.get(f"/datasets/{AQI}").text
    body = page.split("<tbody>")[1].split("</tbody>")[0]
    assert body.count("<tr>") == 50
    assert "The first 50 of 120 rows" in page


def test_the_page_shows_the_latest_version_and_the_csv_the_same_one(client, env):
    seed_golden(env.conn, MANDI, env.clean)
    moved = [dict(r) for r in golden_clean(MANDI)]
    moved[1]["market"] = "Sirathu Renamed"
    newest = seed_snapshot(env.conn, real_entry(MANDI), moved, env.clean)

    page = client.get(f"/datasets/{MANDI}").text
    assert "<td>Sirathu Renamed</td>" in page and "<td>Sirathu</td>" not in page
    assert f"snapshot #{newest.id}" in page
    download = client.get(f"/datasets/{MANDI}.csv")
    assert "Sirathu Renamed" in download.text and download.headers["x-snapshot-id"] == str(newest.id)


def test_untrusted_text_in_rows_is_escaped_never_rendered_as_markup(client, env):
    rows = aqi_rows(2)
    rows[0]["station"] = "<script>alert('x')</script>"
    rows[1]["station"] = '"><img src=x onerror=alert(1)>'
    seed_snapshot(env.conn, real_entry(AQI), rows, env.clean)

    page = client.get(f"/datasets/{AQI}").text

    assert "<script" not in page and "<img" not in page
    assert "&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt;" in page
    assert "&quot;&gt;&lt;img src=x onerror=alert(1)&gt;" in page


def test_a_page_before_the_first_snapshot_says_so_offers_no_download_and_still_carries_the_attribution(client, env):
    entry = real_entry(MANDI)
    response = client.get(f"/datasets/{MANDI}")
    assert response.status_code == 200
    page = response.text
    assert "No data yet." in page and "<table" not in page and ".csv" not in page
    assert html.escape(entry.attribution) in page and "Not a Government of India product." in page


@pytest.mark.parametrize("slug", [*OUT_OF_SCOPE, "no-such-dataset"])
def test_an_unknown_or_out_of_scope_page_is_a_404_page_not_a_json_blob(client, env, slug):
    response = client.get(f"/datasets/{slug}")
    assert response.status_code == 404
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert "Dataset not found" in response.text and "Not a Government of India product." in response.text


def test_the_404_page_escapes_the_slug_it_echoes(client, env):
    response = client.get("/datasets/%3Ci%3Ex")  # the slug "<i>x"
    assert response.status_code == 404
    assert "<i>x" not in response.text and "&lt;i&gt;x" in response.text


# --- GET /datasets/{slug}.csv ----------------------------------------------------------------------

def test_the_csv_and_the_json_rows_are_the_same_rows_in_the_same_order(client, env):
    seed_golden(env.conn, AQI, env.clean)  # two different engines read the file (pyarrow, DuckDB); they must agree
    cells = csv_cells(client.get(f"/datasets/{AQI}.csv").text)[1:]
    json_rows = client.get(f"/v1/datasets/{AQI}/rows").json()["rows"]
    assert cells == [["" if v is None else str(v) for v in row.values()] for row in json_rows]
    assert len(cells) == 11


def test_a_csv_bigger_than_one_streaming_batch_arrives_complete(client, env):
    count = CSV_BATCH_ROWS + 200
    seed_snapshot(env.conn, real_entry(AQI), aqi_rows(count), env.clean)  # two record batches
    cells = csv_cells(client.get(f"/datasets/{AQI}.csv").text)
    assert len(cells) == 1 + count
    assert len({row[3] for row in cells[1:]}) == count  # column 3 is the station: every one exactly once


def test_the_csv_of_a_dataset_with_no_snapshot_is_a_404_that_says_why(client, env):
    response = client.get(f"/datasets/{MANDI}.csv")
    assert response.status_code == 404 and "no snapshot yet" in response.json()["detail"]
