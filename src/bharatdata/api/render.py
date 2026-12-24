"""Server-rendered HTML for the dataset pages: plain strings, no template engine, no JavaScript.

EVERY dynamic value passes through :func:`esc` (``html.escape``, quotes included). Rows come from
government feeds and are untrusted text: a station called ``<script>`` must show up as that text,
not run. The page also ships a strict Content-Security-Policy (see ``pages.py``) as a second layer.
"""

from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from bharatdata.api.models import SAMPLE_NOTICE
from bharatdata.registry import DatasetEntry
from bharatdata.store.query import csv_cell
from bharatdata.store.snapshots import Snapshot

NOT_GOI_NOTICE = "Not a Government of India product."
PAGE_ROWS = 50

_STYLE = """
body{font:16px/1.5 system-ui,sans-serif;margin:0;color:#1b1f23;background:#fff}
main{max-width:72rem;margin:0 auto;padding:1.5rem 1rem 3rem}
h1{margin:.2rem 0 .5rem}h2{margin-top:2rem;font-size:1.2rem}
.lede{font-size:1.1rem;color:#444}
.table-wrap{overflow-x:auto;border:1px solid #d0d7de;border-radius:6px}
table{border-collapse:collapse;width:100%;font-size:.9rem}
th,td{padding:.35rem .6rem;border-bottom:1px solid #e5e8eb;text-align:left;white-space:nowrap}
th{background:#f6f8fa;position:sticky;top:0}td.num{text-align:right;font-variant-numeric:tabular-nums}
dt{font-weight:600;margin-top:.8rem}dd{margin:0}
.notice{margin-top:1.2rem;padding:.7rem 1rem;background:#fff8e1;border:1px solid #f0d98c;border-radius:6px}
.muted{color:#57606a}
.sample{margin:1rem 0;padding:.8rem 1rem;background:#ffebe9;border:2px solid #cf222e;border-radius:6px;color:#82071e}
"""


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _utc(moment: datetime) -> tuple[str, str]:
    """(machine-readable, human-readable) UTC forms of a timestamp."""
    utc = moment.astimezone(timezone.utc)
    return utc.isoformat(), utc.strftime("%Y-%m-%d %H:%M UTC")


def _time_tag(moment: datetime) -> str:
    machine, human = _utc(moment)
    return f'<time datetime="{esc(machine)}">{esc(human)}</time>'


def _table(columns: Sequence[str], types: Mapping[str, str], rows: Sequence[Mapping[str, Any]]) -> str:
    head = "".join(f'<th scope="col">{esc(c)}</th>' for c in columns)
    body = []
    for row in rows:
        cells = "".join(
            f'<td class="num">{esc(csv_cell(row[c]))}</td>' if types[c] in ("integer", "float")
            else f"<td>{esc(csv_cell(row[c]))}</td>"
            for c in columns
        )
        body.append(f"<tr>{cells}</tr>")
    return (
        '<div class="table-wrap"><table>'
        f"<thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody>"
        "</table></div>"
    )


def render_dataset_page(
    entry: DatasetEntry,
    snapshot: Snapshot | None,
    last_checked_at: datetime | None,
    rows: Sequence[Mapping[str, Any]],
) -> str:
    """The dataset page: title, freshness, the first rows, a CSV link, source / licence / attribution."""
    columns = list(entry.expected_schema)
    is_sample = snapshot is not None and snapshot.is_sample
    sample = f'<p class="sample" role="note"><strong>{esc(SAMPLE_NOTICE)}</strong></p>' if is_sample else ""
    title_prefix = "SAMPLE DATA: " if is_sample else ""
    robots = '\n<meta name="robots" content="noindex">' if is_sample else ""  # sample values must not be indexed as data
    if snapshot is None:
        freshness = (
            '<p><strong>No data yet.</strong> This dataset has not been fetched and cleaned successfully, '
            "so there is no snapshot to show.</p>"
        )
        data = ""
    else:
        shown = len(rows)
        freshness = (
            f"<p>Data last changed: <strong>{_time_tag(snapshot.created_at)}</strong> "
            f'<span class="muted">(snapshot #{snapshot.id}, {snapshot.row_count} rows)</span></p>'
        )
        data = (
            "<section><h2>Data</h2>"
            f'<p class="muted">The first {shown} of {snapshot.row_count} rows of the latest snapshot.</p>'
            f"{_table(columns, entry.expected_schema, rows)}"
            f'<p><a href="{esc(entry.slug)}.csv" download>Download the full dataset as CSV</a> '
            f'<span class="muted">({snapshot.row_count} rows, all columns, as cleaned)</span></p>'
            "</section>"
        )
    checked = (
        f"<p>Last checked at the source: {_time_tag(last_checked_at)} "
        '<span class="muted">(a new snapshot is created only when the cleaned data actually changes)</span></p>'
        if last_checked_at is not None
        else ""
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title_prefix}{esc(entry.title)} · BharatData</title>
<meta name="description" content="{title_prefix}{esc(entry.description)}">{robots}
<style>{_STYLE}</style>
</head>
<body>
<main>
<h1>{esc(entry.title)}</h1>
{sample}
<p class="lede">{esc(entry.description)}</p>
<section>
<h2>Freshness</h2>
{freshness}
{checked}
<p class="muted">Source refresh schedule: <code>{esc(entry.refresh_cron)}</code> (cron, UTC).</p>
</section>
{data}
<section>
<h2>Source, licence and attribution</h2>
<dl>
<dt>Source</dt>
<dd>{esc(entry.ministry)}, via the OGD Platform India (<a href="{esc(entry.source_url)}">data.gov.in</a>)</dd>
<dt>Licence</dt>
<dd>{esc(entry.licence_name)}</dd>
<dt>Attribution</dt>
<dd>{esc(entry.attribution)}</dd>
</dl>
<p class="notice"><strong>{esc(NOT_GOI_NOTICE)}</strong> Data sourced from the OGD Platform India (data.gov.in) under the Government Open Data License – India (GODL).</p>
</section>
</main>
</body>
</html>
"""


def render_not_found(slug: str) -> str:
    return f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Dataset not found · BharatData</title><style>{_STYLE}</style></head>
<body><main>
<h1>Dataset not found</h1>
<p>There is no published dataset called <code>{esc(slug)}</code>.</p>
<p class="notice"><strong>{esc(NOT_GOI_NOTICE)}</strong></p>
</main></body>
</html>
"""
