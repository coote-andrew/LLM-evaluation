"""Reverse-replay historical TestCaseRow values using the TestCaseRowEdit audit log."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime

from core.models import RowEditFieldGroup, TestCaseRowEdit


def _apply_reverse_edits(
    current_input: dict,
    current_expected: dict,
    later_edits: list[TestCaseRowEdit],
) -> tuple[dict, dict, list[dict]]:
    """Walk edits newer than a target timestamp in reverse chronological order.

    Returns (historical_input_fields, historical_expected_fields, post_run_edits).
    """
    hist_input = dict(current_input or {})
    hist_expected = dict(current_expected or {})

    if not later_edits:
        return hist_input, hist_expected, []

    # Track the latest current value & metadata per (field_group, column_name)
    latest_edit_by_col: dict[tuple[str, str], TestCaseRowEdit] = {}
    for edit in later_edits:
        key = (edit.field_group, edit.column_name)
        if key not in latest_edit_by_col:
            latest_edit_by_col[key] = edit

        target = hist_input if edit.field_group == RowEditFieldGroup.INPUT else hist_expected
        if edit.had_key_before:
            target[edit.column_name] = edit.old_value
        else:
            target.pop(edit.column_name, None)

    post_run_edits: list[dict] = []
    for (field_group, col_name), latest_edit in latest_edit_by_col.items():
        hist_dict = hist_input if field_group == RowEditFieldGroup.INPUT else hist_expected
        curr_dict = (current_input or {}) if field_group == RowEditFieldGroup.INPUT else (current_expected or {})
        val_at_run = hist_dict.get(col_name, "")
        curr_val = curr_dict.get(col_name, "")
        if str(val_at_run) == str(curr_val):
            # Value was edited and then edited back to the original value
            continue
        post_run_edits.append({
            "field_group": field_group,
            "column_name": col_name,
            "value_at_run": "" if val_at_run is None else str(val_at_run),
            "current_value": "" if curr_val is None else str(curr_val),
            "edited_by": latest_edit.edited_by.username if latest_edit.edited_by else "unknown",
            "edited_at": latest_edit.edited_at,
            "reason": latest_edit.reason,
        })

    return hist_input, hist_expected, post_run_edits


def reconstruct_rows_batch(
    row_timestamp_pairs: list[tuple],
) -> list[tuple[dict, dict, list[dict]]]:
    """Batch-reconstruct historical (input_fields, expected_output_fields, post_run_edits).

    ``row_timestamp_pairs`` is a list of ``(TestCaseRow, datetime)`` tuples.
    Executes at most ONE query against ``TestCaseRowEdit``.
    """
    if not row_timestamp_pairs:
        return []

    row_ids = {row.pk for row, _ in row_timestamp_pairs}
    min_ts: datetime = min(ts for _, ts in row_timestamp_pairs)

    edits_by_row: dict = defaultdict(list)
    edits_qs = (
        TestCaseRowEdit.objects.filter(row_id__in=row_ids, edited_at__gt=min_ts)
        .select_related("edited_by")
        .order_by("-edited_at")
    )
    for edit in edits_qs:
        edits_by_row[edit.row_id].append(edit)

    results: list[tuple[dict, dict, list[dict]]] = []
    for row, ts in row_timestamp_pairs:
        row_edits = [e for e in edits_by_row.get(row.pk, []) if e.edited_at > ts]
        results.append(
            _apply_reverse_edits(row.input_fields, row.expected_output_fields, row_edits)
        )
    return results


def attach_historical_to_test_run_results(results: list) -> int:
    """Attach historical_input_fields, historical_expected_fields, and post_run_edits
    onto each TestRunResult in ``results``. Returns count of results with post-run edits.
    """
    if not results:
        return 0
    pairs = [(r.test_case_row, r.created_at) for r in results]
    reconstructed = reconstruct_rows_batch(pairs)
    edited_count = 0
    for r, (hist_in, hist_exp, post_edits) in zip(results, reconstructed):
        r.historical_input_fields = hist_in
        r.historical_expected_fields = hist_exp
        r.post_run_edits = post_edits
        if post_edits:
            edited_count += 1
    return edited_count


def attach_historical_to_eval_results(eval_results: list, *, eval_run_timestamp: datetime | None = None) -> int:
    """Attach historical fields and post_run_edits onto each EvaluationResult.

    Uses ``eval_run_timestamp`` (or each EvaluationResult's ``created_at``) so
    post-hoc ground-truth edits never silently alter historical evaluations.
    """
    if not eval_results:
        return 0
    pairs = [
        (er.test_run_result.test_case_row, eval_run_timestamp or er.created_at)
        for er in eval_results
    ]
    reconstructed = reconstruct_rows_batch(pairs)
    edited_count = 0
    for er, (hist_in, hist_exp, post_edits) in zip(eval_results, reconstructed):
        er.historical_input_fields = hist_in
        er.historical_expected_fields = hist_exp
        er.post_run_edits = post_edits
        if post_edits:
            edited_count += 1
    return edited_count
