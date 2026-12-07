"""Quality scoring: type inference, profile and deterministic Health Score.

DERIVED FROM CSV DOCTOR (copied, not imported). Source:
``csv-doctor/services/engine/app/engine/parse.py`` (type rules) and
``profile.py`` (profile + ``health_score``), as of 2026-12-01. BharatData has no
runtime or build dependency on that repo; see BUILD-SPRINT.md, "B2 decision:
copy, not share", for why. Kept identical to upstream, on purpose, so a dataset's
Health Score means the same thing as a CSV Doctor score:

- ``classify_column`` / ``_is_numeric`` / ``_is_datetime`` — the type rules
  (empty, constant, id, datetime, numeric, boolean, categorical, text).
- ``profile_dataframe`` and ``health_score`` — start at 100, subtract capped
  penalties for missing cells, duplicate rows, mixed-type price-like columns and
  constant/empty columns. A pure function of the profile: no ML, no clock.

What is NOT brought over: CSV upload parsing (``parse_csv_bytes``, size limits —
BharatData already holds typed records), anomalies (torch/scikit-learn), drift,
relations, the chunked scale path, the facts pack and Ask-Your-Data.

BharatData-specific additions (everything below ``# --- BharatData ---``):

1. ``declared_types``: the registry's ``expected_schema`` overrides one CSV Doctor
   guess. A column declared ``string`` whose values merely *look* numeric (a
   pincode) is typed ``id`` — it must never get min/max/mean. Upstream only
   catches that for ID-looking names, which "pincode" is not.
2. Per-column issues (machine-readable ``code`` + ``message`` + ``count``),
   combining the profile with the cleaning issues recorded for that column.
3. ``assess_quality`` works from cleaned records (None -> blank cell), so the
   score describes the cleaned output, as the dataset page will show.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

import pandas as pd

_ID_NAME = re.compile(r"(^|_)(id|code|sku|ref)($|_)", re.I)


# --- ported from CSV Doctor parse.py ------------------------------------------

def _is_datetime(series: pd.Series) -> bool:
    sample = series[series != ""].head(200)
    if len(sample) < 3:
        return False
    try:
        parsed = pd.to_datetime(sample, errors="coerce", format="mixed")
    except Exception:
        return False
    return parsed.notna().mean() >= 0.8


def _is_numeric(series: pd.Series) -> bool:
    sample = series[series != ""].head(500)
    if len(sample) == 0:
        return False
    return pd.to_numeric(sample, errors="coerce").notna().mean() >= 0.9


def classify_column(name: str, non_empty_count: int, unique_count: int,
                    lowered: set[str] | None, head: pd.Series) -> str:
    """One of: empty, constant, id, datetime, numeric, boolean, categorical, text."""
    if non_empty_count == 0:
        return "empty"
    if unique_count == 1:
        return "constant"
    # Targeting guard: unique / ID-named columns are identifiers, not measures.
    if _ID_NAME.search(name) or (unique_count == non_empty_count and _is_numeric(head)):
        if _ID_NAME.search(name) or unique_count > 20:
            return "id"
    if lowered is not None and lowered <= {"true", "false", "yes", "no", "0", "1"} and len(lowered) <= 2:
        return "boolean"
    if _is_datetime(head):
        return "datetime"
    if _is_numeric(head):
        return "numeric"
    if unique_count <= max(20, int(0.05 * non_empty_count)):
        return "categorical"
    return "text"


def infer_column_type(name: str, series: pd.Series) -> str:
    values = series.astype(str)
    non_empty = values[values != ""]
    unique_count = int(non_empty.nunique())
    lowered = set(non_empty.str.lower().unique()) if unique_count else set()
    return classify_column(name, len(non_empty), unique_count, lowered, non_empty)


def infer_types(df: pd.DataFrame) -> dict[str, str]:
    return {col: infer_column_type(col, df[col]) for col in df.columns}


# --- ported from CSV Doctor profile.py ----------------------------------------

def profile_dataframe(df: pd.DataFrame, types: dict[str, str] | None = None) -> dict:
    """Profile an all-string frame (blank = missing). ``types`` overrides inference (BharatData addition)."""
    types = types if types is not None else infer_types(df)
    columns = []
    for col in df.columns:
        s = df[col].astype(str)
        non_empty = s[s != ""]
        entry = {
            "name": col,
            "type": types[col],
            "missing_pct": round(100.0 * (len(s) - len(non_empty)) / max(len(s), 1), 2),
            "unique": int(non_empty.nunique()),
        }
        if types[col] == "numeric":
            nums = pd.to_numeric(non_empty, errors="coerce").dropna()
            if len(nums):
                entry.update({
                    "min": float(nums.min()), "max": float(nums.max()),
                    "mean": round(float(nums.mean()), 4),
                    "median": float(nums.median()),
                    "negatives": int((nums < 0).sum()),
                })
        if types[col] in ("categorical", "boolean"):
            entry["top_values"] = {
                str(k): int(v) for k, v in non_empty.value_counts().head(5).items()
            }
        columns.append(entry)

    total_cells = max(len(df) * len(df.columns), 1)
    missing_cells = int(sum((df[c].astype(str) == "").sum() for c in df.columns))
    return {
        "rows": int(len(df)),
        "cols": int(len(df.columns)),
        "missing_pct": round(100.0 * missing_cells / total_cells, 2),
        "duplicate_rows": int(df.duplicated().sum()),
        "duplicate_pct": round(100.0 * df.duplicated().mean(), 2) if len(df) else 0.0,
        "columns": columns,
    }


def health_score(profile: dict) -> tuple[int, list[str]]:
    """Start at 100, subtract for measured problems (caps per BLUEPRINT §3C)."""
    score, reasons = 100.0, []

    pen = min(profile["missing_pct"] * 1.5, 25)
    if pen > 0:
        score -= pen
        if pen >= 0.5:
            reasons.append(f"missing values: {profile['missing_pct']}% of cells (-{pen:.0f})")

    pen = min(profile["duplicate_pct"] * 2, 20)
    if pen > 0:
        score -= pen
        if pen >= 0.5:
            reasons.append(f"duplicate rows: {profile['duplicate_pct']}% (-{pen:.0f})")

    mixed = [c for c in profile["columns"] if c["type"] == "text" and c.get("unique", 0) > 0
             and c["name"].lower() in ("price", "amount", "age", "quantity", "qty")]
    pen = min(len(mixed) * 5, 15)
    if pen > 0:
        score -= pen
        reasons.append(f"possibly mixed-type columns: {len(mixed)} (-{pen})")

    dead = [c for c in profile["columns"] if c["type"] in ("constant", "empty")]
    pen = min(len(dead) * 4, 12)
    if pen > 0:
        score -= pen
        reasons.append(f"constant/empty columns: {', '.join(c['name'] for c in dead)} (-{pen})")

    return max(int(round(score)), 0), reasons


# --- BharatData ---------------------------------------------------------------

def _cell(value: Any) -> str:
    """A cleaned value as the all-string cell the CSV Doctor profiler expects ("" = missing)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def records_to_frame(records: Sequence[Mapping[str, Any]], columns: Sequence[str]) -> pd.DataFrame:
    return pd.DataFrame(
        {col: [_cell(r.get(col)) for r in records] for col in columns}, columns=list(columns), dtype=str
    )


def _declared_override(declared: str | None, inferred: str) -> str:
    # A column the schema says is text, but whose values look like numbers (pincodes), is an
    # identifier: profiling it as a measure would report a meaningless mean pincode.
    if declared == "string" and inferred == "numeric":
        return "id"
    return inferred


def assess_quality(
    records: Sequence[Mapping[str, Any]],
    expected_schema: Mapping[str, str],
    cleaning_issues: Mapping[str, Mapping[str, int]] | None = None,
) -> dict[str, Any]:
    """Quality report for cleaned records: Health Score, reasons and per-column issues.

    ``expected_schema`` is the registry's ``{column: declared type}``. ``cleaning_issues`` is
    ``{column: {issue rule: count}}`` from the clean run, so a column whose values could not
    be parsed says so, with the count. With no records the score is ``None`` — an empty
    dataset has no quality to report, and "100" would be a lie.
    """
    columns = list(expected_schema)
    cleaning_issues = cleaning_issues or {}
    if not records:
        return {"score": None, "reasons": ["no records to score"], "rows": 0, "cols": len(columns),
                "missing_pct": 0.0, "duplicate_rows": 0, "columns": []}

    df = records_to_frame(records, columns)
    types = {c: _declared_override(expected_schema[c], t) for c, t in infer_types(df).items()}
    profile = profile_dataframe(df, types)
    score, reasons = health_score(profile)

    out_columns = []
    for col in profile["columns"]:
        name = col["name"]
        issues: list[dict[str, Any]] = []
        missing = round(col["missing_pct"] * profile["rows"] / 100)
        if col["type"] == "empty":
            issues.append({"code": "empty_column", "message": "every value is missing", "count": profile["rows"]})
        elif missing:
            issues.append({"code": "missing_values", "message": f"{col['missing_pct']}% of values are missing",
                           "count": missing})
        if col["type"] == "constant":
            issues.append({"code": "constant_column", "message": "every value is the same", "count": profile["rows"]})
        if col.get("negatives"):
            issues.append({"code": "negative_values", "message": "contains negative values", "count": col["negatives"]})
        declared = expected_schema[name]
        if declared in ("integer", "float") and col["type"] in ("text", "categorical"):
            issues.append({"code": "type_mismatch",
                           "message": f"declared {declared} but the values read as {col['type']}", "count": 1})
        for rule, count in sorted(cleaning_issues.get(name, {}).items()):
            issues.append({"code": rule, "message": "values that could not be cleaned safely", "count": count})
        out_columns.append({**col, "declared_type": declared, "issues": issues})

    return {
        "score": score,
        "reasons": reasons,
        "rows": profile["rows"],
        "cols": profile["cols"],
        "missing_pct": profile["missing_pct"],
        "duplicate_rows": profile["duplicate_rows"],
        "columns": out_columns,
    }
