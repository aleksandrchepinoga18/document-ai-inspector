"""Evaluate one explicitly applicable requirement."""

from typing import Literal

from backend.comparison.normalization import Value


Status = Literal["match", "mismatch", "unknown", "not_applicable"]


def _below(left, left_closed, right, right_closed):
    return left is not None and right is not None and (left < right or (
        left == right and not (left_closed and right_closed)
    ))


def evaluate(actual: Value, required: Value) -> tuple[Status, str]:
    if actual.identifier is not None and required.identifier is not None:
        if actual.identifier == required.identifier:
            return "match", "same_identifier"
        return "mismatch", "different_identifier"
    provided, allowed = actual.interval, required.interval
    if provided is None or allowed is None or provided.unit != allowed.unit:
        return "unknown", "incompatible_units_or_values"
    if (_below(provided.high, provided.high_closed, allowed.low, allowed.low_closed)
            or _below(allowed.high, allowed.high_closed, provided.low, provided.low_closed)):
        return "mismatch", "outside_allowed_values"
    lower_ok = allowed.low is None or (provided.low is not None and (
        provided.low > allowed.low or (
            provided.low == allowed.low and (allowed.low_closed or not provided.low_closed)
        )
    ))
    upper_ok = allowed.high is None or (provided.high is not None and (
        provided.high < allowed.high or (
            provided.high == allowed.high and (allowed.high_closed or not provided.high_closed)
        )
    ))
    if lower_ok and upper_ok:
        return "match", "within_allowed_values"
    return "unknown", "partially_overlapping_values"
