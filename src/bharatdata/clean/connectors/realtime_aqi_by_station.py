"""Connector: realtime-aqi-by-station (registry/realtime-aqi-by-station.yaml).

One row per station per pollutant. What it exercises:

- pollutant concentrations (``pollutant_min/max/avg``): text numbers with Indian/western digit
  grouping and "NA" markers -> ``float`` or missing, never 0; negative readings are refused;
- the pollutant name (``pollutant_id``): normalised to one standard identifier ("pm 2.5" ->
  "PM2.5") via the alias table below; an unlisted name is kept and flagged;
- ``aqi`` (0-500, integer) and ``aqi_category`` (normalised to the six CPCB category names);
  the category is NOT cross-checked against the number and is never derived from it;
- ``last_update``: day-first date + time -> naive ISO ``YYYY-MM-DDTHH:MM:SS`` (no zone attached);
- ``state`` through the shared state reference data. ``city`` and ``station`` are free text: there
  is no city/station reference list yet, so they are only trimmed / whitespace-collapsed (the
  *district* list is deliberately not reused: a city is not a district, and "Bangalore" is not the
  "Bengaluru Urban" district). Adding a city list is a data change, not a framework change.

TODO_VERIFY (Phase C1), against one live response: the real key names and casing (a renamed key
shows as a ``missing_field`` issue on every record), whether ``aqi``/``aqi_category`` exist per row at
all, the real ``last_update`` format and its time zone, the pollutant spellings actually in use, and
the units (CO is usually mg/m3, the rest ug/m3 — this connector does not convert units).
"""

from __future__ import annotations

import re
from typing import Any

from ..coercers import _is_null_marker, _tidy, coerce_datetime, coerce_float, coerce_int, coerce_string
from ..dispatch import register
from ..fixlog import CleanContext
from ..reference import normalise_state
from ..types import Coerced, Issue, Step

SLUG = "realtime-aqi-by-station"
AQI_RANGE = (0, 500)  # the Indian AQI scale; values outside it are refused, not clamped

# canonical pollutant id -> spellings seen in the wild (compared with every space . _ - removed, case-folded).
# TODO_VERIFY: written from general knowledge of CPCB output, not from a live response.
POLLUTANTS: dict[str, tuple[str, ...]] = {
    "PM2.5": ("pm2.5", "pm 2.5", "pm25", "pm2_5"),
    "PM10": ("pm10", "pm 10"),
    "NO2": ("no2", "no 2", "nitrogen dioxide"),
    "SO2": ("so2", "so 2", "sulphur dioxide", "sulfur dioxide"),
    "CO": ("co", "carbon monoxide"),
    "OZONE": ("ozone", "o3"),
    "NH3": ("nh3", "ammonia"),
}

# CPCB category names, in severity order. TODO_VERIFY the exact strings the feed uses.
AQI_CATEGORIES: dict[str, tuple[str, ...]] = {
    "Good": (),
    "Satisfactory": (),
    "Moderate": ("moderately polluted",),
    "Poor": (),
    "Very Poor": ("very_poor", "verypoor"),
    "Severe": (),
}


def _key(text: str) -> str:
    return re.sub(r"[\s._-]+", "", text.casefold())


def _index(table: dict[str, tuple[str, ...]]) -> dict[str, str]:
    index: dict[str, str] = {}
    for canonical, aliases in table.items():
        for spelling in (canonical, *aliases):
            if index.setdefault(_key(spelling), canonical) != canonical:
                raise ValueError(f"{spelling!r} maps to two different names")  # fail at import, not mid-run
    return index


_POLLUTANT_INDEX = _index(POLLUTANTS)
_CATEGORY_INDEX = _index(AQI_CATEGORIES)


def _normalise_name(value: Any, index: dict[str, str], *, rule: str, issue_rule: str, what: str) -> Coerced:
    """Shared shape of the reference-data normalisers: exact match on a loose key, else flag + pass through."""
    if value is None:
        return Coerced(None)
    if isinstance(value, bool) or not isinstance(value, str):
        return Coerced(None, (), Issue(issue_rule, f"expected text, got {type(value).__name__}"))
    text, steps = _tidy(value)
    if _is_null_marker(text):
        return Coerced(None, (*steps, Step("null_marker", text, None)))
    canonical = index.get(_key(text))
    if canonical is None:
        return Coerced(text, tuple(steps), Issue(issue_rule, f"{text!r} is not a recognised {what}"))
    if text == canonical:
        return Coerced(canonical, tuple(steps))
    return Coerced(canonical, (Step(rule, value, canonical),))  # one step subsumes the whitespace ones


def normalise_pollutant(value: Any) -> Coerced:
    return _normalise_name(value, _POLLUTANT_INDEX, rule="pollutant_name_normalised",
                           issue_rule="pollutant_unknown", what="pollutant")


def normalise_aqi_category(value: Any) -> Coerced:
    return _normalise_name(value, _CATEGORY_INDEX, rule="aqi_category_normalised",
                           issue_rule="aqi_category_unknown", what="AQI category")


def _text(value: Any) -> Coerced:
    return coerce_string(value, empty_like_to_none=True)


def _concentration(value: Any) -> Coerced:
    return coerce_float(value, min_value=0)


def _aqi(value: Any) -> Coerced:
    return coerce_int(value, min_value=AQI_RANGE[0], max_value=AQI_RANGE[1])


@register(SLUG)
def clean(records: list[dict[str, Any]], ctx: CleanContext) -> list[dict[str, Any]]:
    out = []
    for i, raw in enumerate(records):
        out.append({
            "country": ctx.field(i, raw, "country", _text),
            "state": ctx.field(i, raw, "state", normalise_state),
            "city": ctx.field(i, raw, "city", _text),
            "station": ctx.field(i, raw, "station", _text),
            "last_update": ctx.field(i, raw, "last_update", coerce_datetime),
            "pollutant_id": ctx.field(i, raw, "pollutant_id", normalise_pollutant),
            "pollutant_min": ctx.field(i, raw, "pollutant_min", _concentration),
            "pollutant_max": ctx.field(i, raw, "pollutant_max", _concentration),
            "pollutant_avg": ctx.field(i, raw, "pollutant_avg", _concentration),
            "aqi": ctx.field(i, raw, "aqi", _aqi),
            "aqi_category": ctx.field(i, raw, "aqi_category", normalise_aqi_category),
        })
    return out
