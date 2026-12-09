"""Canonical parser, validator, and SQL filter builder for 1-indexed row selections."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from django.db.models import Q

_SINGLE_RE = re.compile(r"^\d+$")
_RANGE_RE = re.compile(r"^(\d+)\s*-\s*(\d+)$")


class RowSelectionError(ValueError):
    """Raised when a user-supplied row selection string is invalid."""


@dataclass(frozen=True)
class ParsedRowSelection:
    """Normalised, disjoint, sorted inclusive 1-indexed row ranges."""

    ranges: list[tuple[int, int]]
    canonical_spec: str
    row_count: int

    def as_json_ranges(self) -> list[list[int]]:
        return [[start, end] for start, end in self.ranges]

    def build_row_filter_q(self, field: str = "row_number") -> Q:
        return build_ranges_q(self.ranges, field=field)


def format_ranges(ranges: Iterable[tuple[int, int] | list[int]]) -> str:
    """Format inclusive ranges as a human-readable spec, e.g. '1-9, 15, 20-25'."""
    parts = []
    for start, end in ranges:
        parts.append(str(start) if start == end else f"{start}-{end}")
    return ", ".join(parts)


def merge_ranges(raw_ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sort and merge overlapping or adjacent inclusive ranges."""
    if not raw_ranges:
        return []
    ordered = sorted(raw_ranges, key=lambda r: (r[0], r[1]))
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end + 1:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def parse_row_spec(spec: str, max_row: int) -> ParsedRowSelection:
    """Parse and validate a 1-indexed row spec like '1, 2, 3-7, 8, 9'."""
    if max_row < 1:
        raise RowSelectionError("The selected dataset has no rows.")

    cleaned = (spec or "").strip()
    if not cleaned:
        raise RowSelectionError("Enter at least one row number or range, e.g. 1, 2, 3-7.")

    raw_ranges: list[tuple[int, int]] = []
    for raw_token in cleaned.split(","):
        token = raw_token.strip()
        if not token:
            raise RowSelectionError(
                "Invalid entry: empty item between commas. Use numbers or ranges like 1, 2, 3-7."
            )

        if _SINGLE_RE.match(token):
            num = int(token)
            if num < 1:
                raise RowSelectionError(f"Row numbers start at 1 (got {num}).")
            if num > max_row:
                raise RowSelectionError(f"Row {num} exceeds dataset size ({max_row} rows).")
            raw_ranges.append((num, num))
            continue

        m = _RANGE_RE.match(token)
        if m:
            start, end = int(m.group(1)), int(m.group(2))
            if start < 1 or end < 1:
                bad = start if start < 1 else end
                raise RowSelectionError(f"Row numbers start at 1 (got {bad}).")
            if start > end:
                raise RowSelectionError(
                    f"Invalid range '{token}': start row must be less than or equal to end row."
                )
            if end > max_row:
                raise RowSelectionError(f"Row {end} exceeds dataset size ({max_row} rows).")
            raw_ranges.append((start, end))
            continue

        raise RowSelectionError(
            f"Invalid entry '{token}'. Use single numbers or ranges like 3-7."
        )

    merged = merge_ranges(raw_ranges)
    row_count = sum(end - start + 1 for start, end in merged)
    return ParsedRowSelection(
        ranges=merged,
        canonical_spec=format_ranges(merged),
        row_count=row_count,
    )


def build_ranges_q(
    ranges: Iterable[tuple[int, int] | list[int]],
    field: str = "row_number",
) -> Q:
    """Translate inclusive [start, end] ranges into a Django Q filter."""
    combined = Q()
    has_any = False
    for start, end in ranges:
        if start == end:
            clause = Q(**{field: start})
        else:
            clause = Q(**{f"{field}__gte": start, f"{field}__lte": end})
        combined = clause if not has_any else (combined | clause)
        has_any = True
    if not has_any:
        return Q(pk__in=[])
    return combined


def count_overlap(
    ranges: Iterable[tuple[int, int] | list[int]],
    existing_row_numbers_qs,
    *,
    field: str = "row_number",
) -> int:
    """Count how many rows in a queryset fall within the given ranges."""
    range_list = list(ranges)
    if not range_list:
        return 0
    return existing_row_numbers_qs.filter(build_ranges_q(range_list, field=field)).count()
