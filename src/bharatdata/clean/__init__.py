"""Cleaning framework: coercers, reference data, the clean() contract and quality scoring.

Typical use::

    from bharatdata.clean import clean_dataset
    result = clean_dataset("<dataset-slug>", raw_pages)
    result.records      # cleaned dicts
    result.fixes        # structured "what we fixed" (counts + per-cell entries)
    result.quality      # Health Score + per-column issues
"""

from .coercers import (
    coerce_date,
    coerce_datetime,
    coerce_float,
    coerce_identifier,
    coerce_int,
    coerce_pincode,
    coerce_string,
)
from .dispatch import (
    CleanResult,
    ContractError,
    clean_dataset,
    extract_records,
    get_connector,
    read_raw_files,
    register,
    registered_slugs,
)
from .fixlog import CleanContext, FixReport, UnrecordedChange
from .quality import assess_quality
from .reference import canonical_states, normalise_district, normalise_state
from .types import ISSUE_RULES, RULES, Coerced, Issue, Step

__all__ = [
    "CleanContext", "CleanResult", "Coerced", "ContractError", "FixReport", "ISSUE_RULES", "Issue",
    "RULES", "Step", "UnrecordedChange", "assess_quality", "canonical_states", "clean_dataset",
    "coerce_date", "coerce_datetime", "coerce_float", "coerce_identifier", "coerce_int", "coerce_pincode",
    "coerce_string", "extract_records", "get_connector", "normalise_district", "normalise_state",
    "read_raw_files", "register", "registered_slugs",
]
