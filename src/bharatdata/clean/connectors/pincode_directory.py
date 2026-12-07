"""Connector: pincode-directory (registry/pincode-directory.yaml).

One row per post office. ``pincode`` is an identifier and stays TEXT (six digits,
first digit 1-9); a pincode that is not exactly that shape is set to missing and
flagged — it is never zero-padded or truncated into shape.

TODO_VERIFY (Phase C1): the live resource's field names and whether coordinates
arrive as "NA" or swapped (latitude/longitude out of India's bounding box are
refused, not corrected).
"""

from __future__ import annotations

from typing import Any

from ..coercers import coerce_float, coerce_pincode, coerce_string
from ..dispatch import register
from ..fixlog import CleanContext
from ..reference import normalise_district, normalise_state

SLUG = "pincode-directory"
_TEXT_COLUMNS = ("circlename", "regionname", "divisionname", "officename", "officetype", "delivery")
# India incl. the island territories spans roughly lat 6.7-37.1, lon 68.1-97.4; a little margin.
_LAT = (5.0, 38.0)
_LON = (67.0, 98.0)


def _text(value: Any):
    return coerce_string(value, empty_like_to_none=True)


@register(SLUG)
def clean(records: list[dict[str, Any]], ctx: CleanContext) -> list[dict[str, Any]]:
    out = []
    for i, raw in enumerate(records):
        state = ctx.field(i, raw, "statename", normalise_state)
        row: dict[str, Any] = {name: ctx.field(i, raw, name, _text) for name in _TEXT_COLUMNS[:4]}
        row["pincode"] = ctx.field(i, raw, "pincode", coerce_pincode)
        for name in _TEXT_COLUMNS[4:]:
            row[name] = ctx.field(i, raw, name, _text)
        row["district"] = ctx.field(i, raw, "district", lambda v: normalise_district(v, state))
        row["statename"] = state
        row["latitude"] = ctx.field(i, raw, "latitude", lambda v: coerce_float(v, min_value=_LAT[0], max_value=_LAT[1]))
        row["longitude"] = ctx.field(i, raw, "longitude", lambda v: coerce_float(v, min_value=_LON[0], max_value=_LON[1]))
        out.append(row)
    return out
