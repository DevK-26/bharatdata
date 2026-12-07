"""Canonical state / union-territory list and district lookup, plus their normalisers.

The reference data lives in ``data/states.yaml`` and ``data/districts.yaml``, not
in code: adding a district or alias is a data edit. Loading validates the files
(every district block names a canonical state, no alias key belongs to two
entries) and fails loudly, so a bad data edit cannot silently mis-map rows.

Matching key: case-folded, ``&`` read as "and", ``-``/``_``/``/`` read as a space, other
punctuation dropped, whitespace collapsed. So "M.P.", "m p" and "MP" share a key, and so do "UTTAR  PRADESH" and
"Uttar Pradesh." Matching is exact on that key — there is no fuzzy matching, so a
value that is not listed is reported (``state_unknown`` / ``district_unknown``) and
passed through unchanged, never guessed.

District coverage is PARTIAL (see ``districts.yaml``): a ``district_unknown``
issue on a partially covered state means "not in our reference list yet", not
"this district does not exist".
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from typing import Any

import yaml

from .coercers import _is_null_marker, _tidy
from .types import Coerced, Issue, Step

_ALIAS_KIND_RULE = {
    "abbreviation": "state_abbreviation_expanded",
    "renamed": "state_renamed",
    "misspelling": "state_spelling_corrected",
    "variant": "state_name_normalised",
}
_STATE_KINDS = ("state", "union_territory")


class ReferenceDataError(Exception):
    """A reference data file is malformed; the message names the problem."""


def match_key(text: str) -> str:
    """Case/punctuation/whitespace-insensitive comparison key."""
    text = text.casefold().replace("&", " and ")
    text = re.sub(r"[-_/]", " ", text)  # joiners read as a space: "Tamil-Nadu" == "Tamil Nadu"
    text = re.sub(r"[^\w\s]", "", text)  # other punctuation vanishes: "M.P." == "MP"
    return " ".join(text.split())


def _load_yaml(name: str) -> dict[str, Any]:
    raw = resources.files("bharatdata.clean").joinpath("data", name).read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    if not isinstance(data, dict):
        raise ReferenceDataError(f"{name}: top level must be a mapping")
    return data


@dataclass(frozen=True)
class StateInfo:
    name: str
    kind: str


@lru_cache(maxsize=1)
def _states() -> tuple[tuple[StateInfo, ...], dict[str, tuple[str, str | None]]]:
    """(canonical states, key -> (canonical name, alias kind or None for the canonical name itself))."""
    data = _load_yaml("states.yaml")
    states: list[StateInfo] = []
    index: dict[str, tuple[str, str | None]] = {}

    def add(key_text: str, canonical: str, kind: str | None) -> None:
        key = match_key(key_text)
        if not key:
            raise ReferenceDataError(f"states.yaml: blank name/alias under {canonical!r}")
        if key in index and index[key][0] != canonical:
            raise ReferenceDataError(
                f"states.yaml: {key_text!r} maps to both {index[key][0]!r} and {canonical!r}"
            )
        index.setdefault(key, (canonical, kind))

    for entry in data.get("states", []):
        name, kind = entry.get("name"), entry.get("kind")
        if not name or kind not in _STATE_KINDS:
            raise ReferenceDataError(f"states.yaml: bad entry {entry!r}")
        if any(s.name == name for s in states):
            raise ReferenceDataError(f"states.yaml: duplicate state {name!r}")
        states.append(StateInfo(name, kind))
        add(name, name, None)
        for alias in entry.get("aliases", []):
            if alias.get("kind") not in _ALIAS_KIND_RULE:
                raise ReferenceDataError(f"states.yaml: bad alias kind in {alias!r}")
            add(alias["alias"], name, alias["kind"])
    return tuple(states), index


def canonical_states() -> tuple[StateInfo, ...]:
    """All 28 states and 8 union territories, current official names, in file order."""
    return _states()[0]


def canonical_state_names() -> frozenset[str]:
    return frozenset(s.name for s in canonical_states())


@lru_cache(maxsize=1)
def _districts() -> dict[str, dict[str, Any]]:
    """canonical state -> {coverage, index: key -> (canonical district, is_alias)}."""
    data = _load_yaml("districts.yaml")
    valid_states = canonical_state_names()
    out: dict[str, dict[str, Any]] = {}
    for state, block in (data.get("states") or {}).items():
        if state not in valid_states:
            raise ReferenceDataError(f"districts.yaml: {state!r} is not a canonical state name")
        coverage = block.get("coverage")
        if coverage not in ("partial", "complete"):
            raise ReferenceDataError(f"districts.yaml: {state}: coverage must be partial or complete")
        index: dict[str, tuple[str, bool]] = {}
        for district in block.get("districts", []):
            name = district["name"]
            for text, is_alias in [(name, False), *[(a, True) for a in district.get("aliases", [])]]:
                key = match_key(text)
                if key in index and index[key][0] != name:
                    raise ReferenceDataError(
                        f"districts.yaml: {state}: {text!r} maps to both {index[key][0]!r} and {name!r}"
                    )
                index.setdefault(key, (name, is_alias))
        out[state] = {"coverage": coverage, "index": index}
    return out


def district_coverage(state: str) -> str:
    """'complete', 'partial' or 'none' (no district list for this canonical state at all)."""
    block = _districts().get(state)
    return block["coverage"] if block else "none"


def known_districts(state: str) -> frozenset[str]:
    block = _districts().get(state)
    return frozenset(name for name, _ in block["index"].values()) if block else frozenset()


def _text_in(value: Any, what: str) -> tuple[str, list[Step]] | Coerced:
    if isinstance(value, bool) or not isinstance(value, str):
        return Coerced(None, (), Issue(f"{what}_unknown", f"expected text, got {type(value).__name__}"))
    return _tidy(value)


def normalise_state(value: Any) -> Coerced:
    """Map a state/UT spelling to its canonical current name, or flag it.

    Handles case, abbreviations ("UP", "M.P."), old names (Orissa, Uttaranchal,
    Pondicherry) and whitespace/punctuation noise. Null markers give ``None``. A
    name that is not in the reference data comes back **unchanged** (whitespace
    tidied) with a ``state_unknown`` issue — it is not guessed, and a near-miss
    such as "Maharastra" is not auto-corrected unless listed as a known misspelling.
    """
    if value is None:
        return Coerced(None)
    prepared = _text_in(value, "state")
    if isinstance(prepared, Coerced):
        return prepared
    text, steps = prepared
    if _is_null_marker(text):
        return Coerced(None, (*steps, Step("null_marker", text, None)))
    hit = _states()[1].get(match_key(text))
    if hit is None:
        return Coerced(text, tuple(steps), Issue("state_unknown", f"{text!r} is not a recognised state or UT"))
    canonical, alias_kind = hit
    if text == canonical:
        return Coerced(canonical, tuple(steps))
    # The whitespace steps are subsumed: the one rule below shows raw -> canonical.
    rule = "state_name_normalised" if alias_kind is None else _ALIAS_KIND_RULE[alias_kind]
    return Coerced(canonical, (Step(rule, value, canonical),))


def normalise_district(value: Any, state: str | None) -> Coerced:
    """Map a district to its canonical name within ``state`` (a canonical state name or ``None``).

    - ``state`` is ``None`` / not canonical (e.g. the state itself was unknown): the
      district cannot be checked, so it is only whitespace-tidied; no issue is added
      (the state already carries one).
    - State has a district list and the name is in it: canonical spelling returned.
    - Otherwise: passed through (tidied) with ``district_unknown``, noting the state's
      coverage ('partial' = our list is incomplete, 'none' = no list for this state).
    """
    if value is None:
        return Coerced(None)
    prepared = _text_in(value, "district")
    if isinstance(prepared, Coerced):
        return prepared
    text, steps = prepared
    if _is_null_marker(text):
        return Coerced(None, (*steps, Step("null_marker", text, None)))
    if state is None or state not in canonical_state_names():
        return Coerced(text, tuple(steps))
    block = _districts().get(state)
    hit = block["index"].get(match_key(text)) if block else None
    if hit is None:
        coverage = district_coverage(state)
        return Coerced(text, tuple(steps), Issue(
            "district_unknown", f"{text!r} not in the district list for {state} (coverage: {coverage})"))
    canonical, is_alias = hit
    if text == canonical:
        return Coerced(canonical, tuple(steps))
    rule = "district_renamed" if is_alias else "district_name_normalised"
    return Coerced(canonical, (Step(rule, value, canonical),))
