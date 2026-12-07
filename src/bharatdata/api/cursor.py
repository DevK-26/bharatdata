"""Opaque pagination cursors.

A cursor is URL-safe base64 of a small JSON object. It is *opaque* to clients (they only hand it
back) but not secret or signed: everything it can express — "continue after position N of snapshot
S" — is something a client could simply request, over public data. What it does protect is
correctness: a row cursor pins the snapshot it was issued for (a later snapshot never shifts the
pages under a client mid-walk) and the filter it was issued with (continuing a cursor with different
filters would silently skip or repeat rows, so it is refused).
"""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any

VERSION = 1


class CursorError(ValueError):
    """The cursor is not one this API issued (or not for this request). The API maps it to 400."""


def encode(**fields: Any) -> str:
    payload = json.dumps({"v": VERSION, **fields}, sort_keys=True, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode(token: str) -> dict[str, Any]:
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        payload = json.loads(raw)
    except (binascii.Error, ValueError, UnicodeError) as exc:
        raise CursorError("invalid cursor") from exc
    if not isinstance(payload, dict) or payload.get("v") != VERSION:
        raise CursorError("invalid cursor")
    return payload


def _int_field(payload: dict[str, Any], key: str, minimum: int) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value < 2**63:
        raise CursorError("invalid cursor")
    return value


def encode_rows(snapshot_id: int, after: int, fingerprint: str) -> str:
    return encode(k="rows", s=snapshot_id, r=after, f=fingerprint)


def decode_rows(token: str, fingerprint: str) -> tuple[int, int]:
    """(snapshot id, position) of a rows cursor, checking it was issued for these filters."""
    payload = decode(token)
    if payload.get("k") != "rows":
        raise CursorError("invalid cursor: not a rows cursor")
    if payload.get("f") != fingerprint:
        raise CursorError("this cursor was issued for different filters; start again without a cursor")
    return _int_field(payload, "s", 1), _int_field(payload, "r", 0)


def encode_snapshots(before_id: int) -> str:
    return encode(k="snapshots", b=before_id)


def decode_snapshots(token: str) -> int:
    payload = decode(token)
    if payload.get("k") != "snapshots":
        raise CursorError("invalid cursor: not a snapshots cursor")
    return _int_field(payload, "b", 1)
