"""Connector: daily-mandi-prices-agmarknet (registry/daily-mandi-prices-agmarknet.yaml).

Source field names are the registry's best-effort ``expected_schema`` names.
TODO_VERIFY (Phase C1): confirm against one live response — in particular the real
casing/spelling of the keys (a renamed key shows up as a ``missing_field`` issue on
every record, not as silent nulls) and that ``arrival_date`` really is day-first
(DD/MM/YYYY); the date coercer reads every numeric slash/dash date day-first.
"""

from __future__ import annotations

from typing import Any

from ..coercers import coerce_date, coerce_float, coerce_string
from ..dispatch import register
from ..fixlog import CleanContext
from ..reference import normalise_district, normalise_state

SLUG = "daily-mandi-prices-agmarknet"
_TEXT_COLUMNS = ("market", "commodity", "variety", "grade")
_PRICE_COLUMNS = ("min_price", "max_price", "modal_price")  # Rs per quintal; never negative


def _text(value: Any):
    return coerce_string(value, empty_like_to_none=True)


def _price(value: Any):
    return coerce_float(value, min_value=0)


@register(SLUG)
def clean(records: list[dict[str, Any]], ctx: CleanContext) -> list[dict[str, Any]]:
    out = []
    for i, raw in enumerate(records):
        state = ctx.field(i, raw, "state", normalise_state)
        district = ctx.field(i, raw, "district", lambda v: normalise_district(v, state))
        row: dict[str, Any] = {"state": state, "district": district}
        for name in _TEXT_COLUMNS:
            row[name] = ctx.field(i, raw, name, _text)
        row["arrival_date"] = ctx.field(i, raw, "arrival_date", coerce_date)
        for name in _PRICE_COLUMNS:
            row[name] = ctx.field(i, raw, name, _price)
        out.append(row)
    return out
