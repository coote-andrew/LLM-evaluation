"""Excel (.xlsx) export service for test runs and evaluation runs."""

from __future__ import annotations

import io
import json
from typing import Any, Iterable

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from core.models import TestRunResult
from core.services.scorer import parse_response_json

XLSX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)
EXCEL_MAX_CELL_CHARS = 32767
TRUNCATION_SUFFIX = "\n[...truncated at Excel 32,767-char limit]"
STREAMING_ROW_THRESHOLD = 5000
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
MAX_RECORDED_TRUNCATIONS = 20


def sanitise_excel_value(
    value: Any,
    *,
    truncation_counter: dict[str, Any] | None = None,
    cell_label: str = "",
) -> Any:
    """Normalise a Python value so it writes safely into an Excel cell.

    - Preserves native bool / int / float types.
    - Serialises dict / list values as compact UTF-8 JSON.
    - Normalises CRLF/CR line endings to LF so multi-line text stays in one cell.
    - Strips illegal XML control characters rejected by openpyxl.
    - Escapes formula-injection leading characters (=, +, -, @, tab, CR).
    - Truncates strings longer than Excel's 32,767-character cell limit.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
    else:
        text = str(value)

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = ILLEGAL_CHARACTERS_RE.sub("", text)

    if text and text[0] in FORMULA_PREFIXES:
        text = "'" + text

    if len(text) > EXCEL_MAX_CELL_CHARS:
        keep = EXCEL_MAX_CELL_CHARS - len(TRUNCATION_SUFFIX)
        text = text[:keep] + TRUNCATION_SUFFIX
        if truncation_counter is not None:
            truncation_counter["count"] = truncation_counter.get("count", 0) + 1
            examples = truncation_counter.setdefault("examples", [])
            if len(examples) < MAX_RECORDED_TRUNCATIONS and cell_label:
                examples.append(cell_label)

    return text


def detect_uniform_json_keys(
    items: Iterable[tuple[int, Any]],
) -> tuple[list[str] | None, str]:
    """Check whether every row parses to a JSON dict with the exact same keys.

    Each entry in *items* is ``(row_number, test_run_result)``.

    Returns ``(ordered_keys, "")`` on strict uniformity, or ``(None, reason)``
    explaining the first mismatch encountered.
    """
    first_keys: list[str] | None = None
    first_key_set: set[str] | None = None
    first_row_num: int | None = None
    row_seen = False

    for row_number, trr in items:
        row_seen = True
        parsed = parse_response_json(trr)
        if not isinstance(parsed, dict):
            return (
                None,
                f"Row {row_number} did not contain a valid JSON object.",
            )
        keys = list(parsed.keys())
        key_set = set(keys)
        if first_key_set is None:
            first_keys = keys
            first_key_set = key_set
            first_row_num = row_number
        elif key_set != first_key_set:
            return (
                None,
                (
                    f"Row {row_number} keys {sorted(key_set)} did not match "
                    f"Row {first_row_num} keys {sorted(first_key_set)}."
                ),
            )

    if not row_seen:
        return None, "No rows available to expand."

    return first_keys, ""


def build_json_column_headers(
    keys: list[str],
    existing_headers: set[str],
) -> list[tuple[str, str]]:
    """Return ``[(json_key, excel_header), ...]`` avoiding header collisions."""
    used = set(existing_headers)
    mapping: list[tuple[str, str]] = []
    for key in keys:
        candidate = f"response_{key}"
        if candidate in used:
            candidate = f"json_{key}"
        suffix = 2
        while candidate in used:
            candidate = f"json_{key}_{suffix}"
            suffix += 1
        used.add(candidate)
        mapping.append((key, candidate))
    return mapping


def _build_workbook_bytes(
    headers: list[str],
    rows_iterable: Iterable[list[Any]],
    info_rows: list[tuple[str, Any]],
    *,
    row_count_hint: int = 0,
    truncation_counter: dict[str, Any] | None = None,
) -> bytes:
    """Create a two-sheet .xlsx workbook (Results + Export Info) as bytes."""
    streaming = row_count_hint > STREAMING_ROW_THRESHOLD
    wb = Workbook(write_only=streaming)

    if streaming:
        ws = wb.create_sheet(title="Results")
        ws.append([sanitise_excel_value(h) for h in headers])
        for row in rows_iterable:
            ws.append(row)
        info_ws = wb.create_sheet(title="Export Info")
    else:
        ws = wb.active
        ws.title = "Results"
        header_font = Font(bold=True)
        header_fill = PatternFill(
            start_color="E8EEF5",
            end_color="E8EEF5",
            fill_type="solid",
        )
        wrap_align = Alignment(wrap_text=True, vertical="top")

        sanitised_headers = [sanitise_excel_value(h) for h in headers]
        ws.append(sanitised_headers)
        for col_idx in range(1, len(sanitised_headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = wrap_align

        col_widths = [min(max(len(str(h)) + 4, 14), 60) for h in sanitised_headers]
        for row_idx, row in enumerate(rows_iterable, start=2):
            ws.append(row)
            for col_idx, val in enumerate(row, start=1):
                cell = ws.cell(row=row_idx, column=col_idx)
                cell.alignment = wrap_align
                if isinstance(val, str):
                    first_line_len = len(val.split("\n", 1)[0])
                    col_widths[col_idx - 1] = min(
                        max(col_widths[col_idx - 1], min(first_line_len + 3, 60)),
                        60,
                    )

        ws.freeze_panes = "A2"
        if ws.max_row >= 1 and ws.max_column >= 1:
            ws.auto_filter.ref = (
                f"A1:{get_column_letter(ws.max_column)}{ws.max_row}"
            )
        for col_idx, width in enumerate(col_widths, start=1):
            ws.column_dimensions[get_column_letter(col_idx)].width = width

        info_ws = wb.create_sheet(title="Export Info")

    # Populate Export Info sheet
    final_info = list(info_rows)
    if truncation_counter and truncation_counter.get("count", 0) > 0:
        final_info.append(
            ("Truncated cells (>32,767 chars)", truncation_counter["count"])
        )
        if truncation_counter.get("examples"):
            final_info.append(
                (
                    "Truncated cell examples",
                    ", ".join(truncation_counter["examples"]),
                )
            )

    if streaming:
        info_ws.append(["Field", "Value"])
        for k, v in final_info:
            info_ws.append([sanitise_excel_value(k), sanitise_excel_value(v)])
    else:
        info_ws.append(["Field", "Value"])
        info_ws.cell(row=1, column=1).font = Font(bold=True)
        info_ws.cell(row=1, column=2).font = Font(bold=True)
        for k, v in final_info:
            info_ws.append([sanitise_excel_value(k), sanitise_excel_value(v)])
        info_ws.column_dimensions["A"].width = 32
        info_ws.column_dimensions["B"].width = 72

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _extract_row_display_id(row, id_column: str) -> str:
    if not id_column:
        return ""
    if hasattr(row, "get_display_id"):
        return row.get_display_id(id_column)
    if id_column in (row.input_fields or {}):
        val = row.input_fields.get(id_column)
    elif id_column in (row.expected_output_fields or {}):
        val = row.expected_output_fields.get(id_column)
    else:
        val = None
    return "" if val is None else str(val).strip()


def build_test_run_excel(
    test_run,
    *,
    expand_json: bool = False,
    exported_by: str = "",
) -> bytes:
    """Build an .xlsx workbook for all results in *test_run*."""
    version = test_run.test_case_version
    id_column = getattr(version, "id_column", "") or ""

    base_qs = (
        TestRunResult.objects.filter(test_run=test_run)
        .select_related("test_case_row")
        .order_by("test_case_row__row_number")
    )
    row_count_hint = base_qs.count()

    input_cols = list(version.input_columns or [])
    output_cols = list(version.output_columns or [])
    if not input_cols or not output_cols:
        for r in base_qs.only(
            "test_case_row__input_fields",
            "test_case_row__expected_output_fields",
        ).iterator(chunk_size=1000):
            for k in (r.test_case_row.input_fields or {}):
                if k not in input_cols:
                    input_cols.append(k)
            for k in (r.test_case_row.expected_output_fields or {}):
                if k not in output_cols:
                    output_cols.append(k)

    json_key_mapping: list[tuple[str, str]] = []
    json_applied = False
    json_note = ""
    if expand_json:
        probe_qs = base_qs.only(
            "id",
            "response_parsed",
            "raw_response",
            "test_case_row__row_number",
        )
        uniform_keys, reason = detect_uniform_json_keys(
            (r.test_case_row.row_number, r)
            for r in probe_qs.iterator(chunk_size=1000)
        )
        if uniform_keys is not None:
            json_applied = True
        else:
            json_note = reason

    base_prefix = ["row_number"]
    if id_column:
        base_prefix.append(f"row_id ({id_column})")
    base_prefix += ["test_run_id", "model", "prompt_template"]

    tail_headers = [
        "prompt_sent",
        "raw_response",
        "status",
        "error_message",
        "latency_ms",
        "input_tokens",
        "output_tokens",
    ]
    existing_header_set = set(base_prefix + input_cols + output_cols + tail_headers)
    if json_applied and uniform_keys:
        json_key_mapping = build_json_column_headers(
            uniform_keys, existing_header_set
        )

    headers = (
        base_prefix
        + list(input_cols)
        + list(output_cols)
        + ["prompt_sent", "raw_response"]
        + [excel_col for _, excel_col in json_key_mapping]
        + ["status", "error_message", "latency_ms", "input_tokens", "output_tokens"]
    )

    run_id = str(test_run.id)[:8]
    model_name = test_run.model_config.name
    prompt_name = test_run.prompt_template.name
    truncation_counter: dict[str, Any] = {"count": 0, "examples": []}

    def _row_generator():
        for r in base_qs.iterator(chunk_size=1000):
            tcr = r.test_case_row
            row_num = tcr.row_number
            input_fields = tcr.input_fields or {}
            expected_fields = tcr.expected_output_fields or {}

            values: list[Any] = [row_num]
            if id_column:
                values.append(_extract_row_display_id(tcr, id_column))
            values += [run_id, model_name, prompt_name]
            values += [input_fields.get(c, "") for c in input_cols]
            values += [expected_fields.get(c, "") for c in output_cols]
            values += [r.prompt_sent or "", r.raw_response or ""]

            if json_key_mapping:
                parsed = parse_response_json(r) or {}
                values += [parsed.get(k, "") for k, _ in json_key_mapping]

            values += [
                r.status,
                r.error_message or "",
                r.latency_ms if r.latency_ms is not None else "",
                r.input_tokens if r.input_tokens is not None else "",
                r.output_tokens if r.output_tokens is not None else "",
            ]
            yield [
                sanitise_excel_value(
                    v,
                    truncation_counter=truncation_counter,
                    cell_label=f"Row {row_num} / {headers[idx]}",
                )
                for idx, v in enumerate(values)
            ]

    info_rows: list[tuple[str, Any]] = [
        ("Export type", "Test Run"),
        ("Project", version.test_case.name),
        ("Dataset version", f"v{version.version_number} ({version.original_filename})"),
        ("Test run ID", str(test_run.id)),
        (
            "Prompt template",
            f"{prompt_name} v{test_run.prompt_template.version_number}",
        ),
        ("Model", f"{model_name} ({test_run.model_config.model_name})"),
        ("Total exported rows", row_count_hint),
        ("Exported at (UTC)", timezone.now().strftime("%Y-%m-%d %H:%M:%S UTC")),
        ("Exported by", exported_by or "unknown"),
        ("JSON expansion requested", "Yes" if expand_json else "No"),
        ("JSON expansion applied", "Yes" if json_applied else "No"),
    ]
    if expand_json and json_note:
        info_rows.append(("JSON expansion note", json_note))
    elif json_applied:
        info_rows.append(
            (
                "Expanded JSON columns",
                ", ".join(col for _, col in json_key_mapping),
            )
        )

    return _build_workbook_bytes(
        headers,
        _row_generator(),
        info_rows,
        row_count_hint=row_count_hint,
        truncation_counter=truncation_counter,
    )


def build_evaluation_run_excel(
    eval_run,
    *,
    expand_json: bool = False,
    exported_by: str = "",
) -> bytes:
    """Build an .xlsx workbook for all results in *eval_run*."""
    test_run = eval_run.test_run
    version = test_run.test_case_version
    config = eval_run.evaluation_config
    id_column = getattr(version, "id_column", "") or ""

    base_qs = (
        eval_run.results.select_related("test_run_result__test_case_row")
        .order_by("test_run_result__test_case_row__row_number")
    )
    row_count_hint = base_qs.count()

    input_cols = list(version.input_columns or [])
    output_cols = list(version.output_columns or [])
    if not input_cols or not output_cols:
        for er in base_qs.only(
            "test_run_result__test_case_row__input_fields",
            "test_run_result__test_case_row__expected_output_fields",
        ).iterator(chunk_size=1000):
            row_data = er.test_run_result.test_case_row
            for k in (row_data.input_fields or {}):
                if k not in input_cols:
                    input_cols.append(k)
            for k in (row_data.expected_output_fields or {}):
                if k not in output_cols:
                    output_cols.append(k)

    criteria = config.scoring_criteria or {}
    assessment_fields: list[str] = []
    for key in ("checks", "review_fields", "output_fields", "fields"):
        for f in criteria.get(key, []):
            name = f.get("name")
            if name and name not in assessment_fields:
                assessment_fields.append(name)
    if not assessment_fields:
        first_er = base_qs.only("assessment").first()
        if first_er:
            for key in (first_er.assessment or {}):
                if key not in assessment_fields:
                    assessment_fields.append(key)

    json_key_mapping: list[tuple[str, str]] = []
    json_applied = False
    json_note = ""
    if expand_json:
        probe_qs = base_qs.only(
            "id",
            "test_run_result__response_parsed",
            "test_run_result__raw_response",
            "test_run_result__test_case_row__row_number",
        )
        uniform_keys, reason = detect_uniform_json_keys(
            (er.test_run_result.test_case_row.row_number, er.test_run_result)
            for er in probe_qs.iterator(chunk_size=1000)
        )
        if uniform_keys is not None:
            json_applied = True
        else:
            json_note = reason

    base_prefix = ["row_number"]
    if id_column:
        base_prefix.append(f"row_id ({id_column})")
    base_prefix += [
        "test_run_id",
        "model",
        "prompt_template",
        "eval_config",
        "eval_config_version",
        "eval_type",
    ]
    eval_tail = (
        [f"eval_{f}" for f in assessment_fields]
        + ["eval_notes", "judge_prompt_sent", "raw_judge_response"]
    )
    existing_header_set = set(
        base_prefix + input_cols + output_cols + ["prompt_sent", "raw_response"] + eval_tail
    )
    if json_applied and uniform_keys:
        json_key_mapping = build_json_column_headers(
            uniform_keys, existing_header_set
        )

    headers = (
        base_prefix
        + list(input_cols)
        + list(output_cols)
        + ["prompt_sent", "raw_response"]
        + [excel_col for _, excel_col in json_key_mapping]
        + eval_tail
    )

    run_id = str(test_run.id)[:8]
    model_name = test_run.model_config.name
    prompt_name = test_run.prompt_template.name
    eval_config_name = config.name
    eval_config_version = config.version_number
    eval_type = config.get_eval_type_display()
    truncation_counter: dict[str, Any] = {"count": 0, "examples": []}

    def _row_generator():
        for er in base_qs.iterator(chunk_size=1000):
            trr = er.test_run_result
            tcr = trr.test_case_row
            row_num = tcr.row_number
            input_fields = tcr.input_fields or {}
            expected_fields = tcr.expected_output_fields or {}
            assessment = er.assessment or {}

            values: list[Any] = [row_num]
            if id_column:
                values.append(_extract_row_display_id(tcr, id_column))
            values += [
                run_id,
                model_name,
                prompt_name,
                eval_config_name,
                eval_config_version,
                eval_type,
            ]
            values += [input_fields.get(c, "") for c in input_cols]
            values += [expected_fields.get(c, "") for c in output_cols]
            values += [trr.prompt_sent or "", trr.raw_response or ""]

            if json_key_mapping:
                parsed = parse_response_json(trr) or {}
                values += [parsed.get(k, "") for k, _ in json_key_mapping]

            values += [assessment.get(f, "") for f in assessment_fields]
            values += [
                er.notes or "",
                er.judge_prompt_sent or "",
                er.raw_judge_response or "",
            ]
            yield [
                sanitise_excel_value(
                    v,
                    truncation_counter=truncation_counter,
                    cell_label=f"Row {row_num} / {headers[idx]}",
                )
                for idx, v in enumerate(values)
            ]

    info_rows: list[tuple[str, Any]] = [
        ("Export type", "Evaluation Run"),
        ("Project", version.test_case.name),
        ("Dataset version", f"v{version.version_number} ({version.original_filename})"),
        ("Test run ID", str(test_run.id)),
        ("Evaluation run ID", str(eval_run.id)),
        ("Evaluation config", f"{eval_config_name} v{eval_config_version} ({eval_type})"),
        (
            "Prompt template",
            f"{prompt_name} v{test_run.prompt_template.version_number}",
        ),
        ("Model", f"{model_name} ({test_run.model_config.model_name})"),
        ("Total exported rows", row_count_hint),
        ("Exported at (UTC)", timezone.now().strftime("%Y-%m-%d %H:%M:%S UTC")),
        ("Exported by", exported_by or "unknown"),
        ("JSON expansion requested", "Yes" if expand_json else "No"),
        ("JSON expansion applied", "Yes" if json_applied else "No"),
    ]
    if expand_json and json_note:
        info_rows.append(("JSON expansion note", json_note))
    elif json_applied:
        info_rows.append(
            (
                "Expanded JSON columns",
                ", ".join(col for _, col in json_key_mapping),
            )
        )

    return _build_workbook_bytes(
        headers,
        _row_generator(),
        info_rows,
        row_count_hint=row_count_hint,
        truncation_counter=truncation_counter,
    )


def build_experiment_comparison_xlsx(
    experiment,
    summary_rows: list[dict],
    row_comparisons: list[dict],
    run_labels: list[str],
    *,
    input_columns: list[str],
    output_columns: list[str],
    id_column: str = "",
    exported_by: str = "",
) -> bytes:
    """Build a multi-sheet .xlsx workbook comparing all child runs of an Experiment."""
    wb = Workbook()
    truncation_counter: dict[str, Any] = {"count": 0, "examples": []}
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")

    # Sheet 1: Summary Leaderboard
    ws_sum = wb.active
    ws_sum.title = "Summary"
    sum_headers = [
        "Order",
        "Run ID",
        "Prompt",
        "Prompt Version",
        "Model",
        "Status",
        "Rows Completed",
        "Errors",
        "Accuracy %",
        "Sensitivity / Specificity",
        "Avg Latency (ms)",
        "Duration (s)",
        "Input Tokens",
        "Output Tokens",
        "Est. Cost (AUD)",
    ]
    ws_sum.append(sum_headers)
    for col_idx in range(1, len(sum_headers) + 1):
        cell = ws_sum.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill

    for s in summary_rows:
        run = s["run"]
        ws_sum.append([
            sanitise_excel_value(run.experiment_order or ""),
            sanitise_excel_value(str(run.id)[:8]),
            sanitise_excel_value(run.prompt_template.name),
            sanitise_excel_value(f"v{run.prompt_template.version_number}"),
            sanitise_excel_value(run.model_config.name),
            sanitise_excel_value(run.get_status_display()),
            run.rows_completed,
            run.rows_failed or 0,
            s["accuracy_pct"] if s["accuracy_pct"] is not None else "",
            sanitise_excel_value(s["sens_spec_summary"]),
            s["avg_latency_ms"] if s["avg_latency_ms"] is not None else "",
            round(run.total_duration_seconds, 2) if run.total_duration_seconds is not None else "",
            run.total_input_tokens or 0,
            run.total_output_tokens or 0,
            sanitise_excel_value(s["cost_display"]),
        ])
    ws_sum.freeze_panes = "A2"

    # Sheet 2: Row Comparison
    ws_rows = wb.create_sheet(title="Row Comparison")
    row_headers = ["row_number"]
    if id_column:
        row_headers.append(f"id ({id_column})")
    row_headers.extend(input_columns)
    row_headers.extend(output_columns)
    for lbl in run_labels:
        row_headers.append(f"{lbl} — response")
        row_headers.append(f"{lbl} — score")

    ws_rows.append(row_headers)
    for col_idx in range(1, len(row_headers) + 1):
        cell = ws_rows.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill

    for item in row_comparisons:
        row_obj = item["row"]
        vals: list[Any] = [row_obj.row_number]
        if id_column:
            vals.append(sanitise_excel_value(item.get("display_id", "")))
        for col in input_columns:
            vals.append(
                sanitise_excel_value(
                    (row_obj.input_fields or {}).get(col, ""),
                    truncation_counter=truncation_counter,
                    cell_label=f"Row {row_obj.row_number} {col}",
                )
            )
        for col in output_columns:
            vals.append(
                sanitise_excel_value(
                    (row_obj.expected_output_fields or {}).get(col, ""),
                    truncation_counter=truncation_counter,
                    cell_label=f"Row {row_obj.row_number} {col}",
                )
            )
        for cell_data in item["cells"]:
            vals.append(
                sanitise_excel_value(
                    cell_data.get("raw_response", ""),
                    truncation_counter=truncation_counter,
                    cell_label=f"Row {row_obj.row_number} {cell_data.get('label', '')}",
                )
            )
            vals.append(sanitise_excel_value(cell_data.get("score_summary", "")))
        ws_rows.append(vals)
    ws_rows.freeze_panes = "A2"

    # Sheet 3: Export Info
    ws_info = wb.create_sheet(title="Export Info")
    ws_info.append(["Field", "Value"])
    for col_idx in (1, 2):
        cell = ws_info.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
    info_pairs = [
        ("Experiment", experiment.name),
        ("Experiment ID", str(experiment.id)),
        ("Project", experiment.test_case_version.test_case.name),
        ("Dataset Version", f"v{experiment.test_case_version.version_number}"),
        ("Row Selection", experiment.row_selection_spec or "all"),
        ("Only Labelled Rows", "Yes" if experiment.only_labelled_rows else "No"),
        ("Child Runs", len(summary_rows)),
        ("Exported at (UTC)", timezone.now().strftime("%Y-%m-%d %H:%M:%S UTC")),
        ("Exported by", exported_by or "unknown"),
    ]
    if truncation_counter["count"]:
        info_pairs.append(("Truncated cells", truncation_counter["count"]))
    for k, v in info_pairs:
        ws_info.append([sanitise_excel_value(k), sanitise_excel_value(v)])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_sens_spec_excel(
    eval_run,
    summary_metrics: list[dict],
    row_details: list[dict],
    *,
    exported_by: str = "",
) -> bytes:
    """Build a 3-sheet .xlsx workbook for Sensitivity / Specificity analysis.

    Sheet 1 (`Summary`): One row per sensitivity/specificity field/check with
    TP/FP/TN/FN, Sensitivity, Specificity, PPV, NPV, Prevalence, exclusions,
    and vocabulary settings.
    Sheet 2 (`Row Analysis`): Row-by-row ground truth, model prediction, and
    TP/FP/TN/FN/Excluded classification for every evaluated row.
    Sheet 3 (`Export Info`): Run and evaluation metadata.
    """
    wb = Workbook()
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
    truncation_counter = {"count": 0}

    test_run = eval_run.test_run
    version = test_run.test_case_version
    test_case = version.test_case
    id_column = (version.id_column or test_case.default_id_column or "").strip()

    # Sheet 1: Summary
    ws_summary = wb.active
    ws_summary.title = "Summary"
    summary_headers = [
        "Field / Check",
        "Ground Truth Column",
        "Prediction Source",
        "TP",
        "FP",
        "TN",
        "FN",
        "Classified Rows",
        "Excluded (Total)",
        "Excluded (Ground Truth)",
        "Excluded (Prediction)",
        "Sensitivity (%)",
        "Specificity (%)",
        "PPV (%)",
        "NPV (%)",
        "Prevalence (%)",
        "Positive Values",
        "Negative Values",
        "Blank Policy",
        "Case Sensitive",
    ]
    ws_summary.append(summary_headers)
    for col_idx in range(1, len(summary_headers) + 1):
        cell = ws_summary.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill

    for s in summary_metrics:
        cfg = s.get("sens_spec_config") or {}
        ws_summary.append([
            sanitise_excel_value(s["name"]),
            sanitise_excel_value(s["expected_output_column"]),
            sanitise_excel_value(s.get("prediction_source", "")),
            s["tp"],
            s["fp"],
            s["tn"],
            s["fn"],
            s["classified_total"],
            s["excluded_total"],
            s["excluded_ground_truth"],
            s["excluded_prediction"],
            s["sensitivity_pct"] if s["sensitivity_pct"] is not None else "",
            s["specificity_pct"] if s["specificity_pct"] is not None else "",
            s["ppv_pct"] if s["ppv_pct"] is not None else "",
            s["npv_pct"] if s["npv_pct"] is not None else "",
            s["prevalence_pct"] if s["prevalence_pct"] is not None else "",
            sanitise_excel_value(", ".join(str(v) for v in cfg.get("positive_values", []))),
            sanitise_excel_value(", ".join(str(v) for v in cfg.get("negative_values", []))),
            sanitise_excel_value(cfg.get("blank_policy", "exclude")),
            "Yes" if cfg.get("case_sensitive") else "No",
        ])
    ws_summary.freeze_panes = "A2"
    ws_summary.auto_filter.ref = ws_summary.dimensions

    # Sheet 2: Row Analysis
    ws_rows = wb.create_sheet(title="Row Analysis")
    field_names = [s["name"] for s in summary_metrics]
    row_headers = ["Row #"]
    if id_column:
        row_headers.append(f"ID ({id_column})")
    row_headers.append("Run Status")
    for fname in field_names:
        row_headers.extend([
            f"{fname} — Ground Truth",
            f"{fname} — Model Prediction",
            f"{fname} — Outcome",
        ])

    ws_rows.append(row_headers)
    for col_idx in range(1, len(row_headers) + 1):
        cell = ws_rows.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill

    for item in row_details:
        row_obj = item["row"]
        vals = [item["row_number"]]
        if id_column:
            vals.append(sanitise_excel_value(_extract_row_display_id(row_obj, id_column)))
        vals.append(sanitise_excel_value(item["status"]))
        for fname in field_names:
            finfo = item["fields"].get(fname) or {}
            raw_gt = finfo.get("raw_gt")
            raw_pred = finfo.get("raw_pred")
            vals.append(
                sanitise_excel_value(
                    "" if raw_gt is None else str(raw_gt),
                    truncation_counter=truncation_counter,
                    cell_label=f"Row {item['row_number']} {fname} GT",
                )
            )
            vals.append(
                sanitise_excel_value(
                    "" if raw_pred is None else str(raw_pred),
                    truncation_counter=truncation_counter,
                    cell_label=f"Row {item['row_number']} {fname} Pred",
                )
            )
            vals.append(sanitise_excel_value(finfo.get("outcome", "")))
        ws_rows.append(vals)
    ws_rows.freeze_panes = "A2"
    ws_rows.auto_filter.ref = ws_rows.dimensions

    # Sheet 3: Export Info
    ws_info = wb.create_sheet(title="Export Info")
    ws_info.append(["Field", "Value"])
    for col_idx in (1, 2):
        cell = ws_info.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill

    model_label = (
        f"{test_run.model_config.name} ({test_run.model_config.model_name})"
        if test_run.model_config
        else "Unknown"
    )
    info_pairs = [
        ("Project", test_case.name),
        ("Dataset Version", f"v{version.version_number} ({version.original_filename})"),
        ("Test Run ID", str(test_run.id)),
        ("Model", model_label),
        ("Evaluation Config", f"{eval_run.evaluation_config.name} (v{eval_run.evaluation_config.version_number})"),
        ("Evaluation Type", eval_run.evaluation_config.get_eval_type_display()),
        ("Evaluation Run ID", str(eval_run.id)),
        ("Metrics Exported", len(summary_metrics)),
        ("Rows Analysed", len(row_details)),
        ("Exported at (UTC)", timezone.now().strftime("%Y-%m-%d %H:%M:%S UTC")),
        ("Exported by", exported_by or "unknown"),
    ]
    if truncation_counter["count"]:
        info_pairs.append(("Truncated cells", truncation_counter["count"]))
    for k, v in info_pairs:
        ws_info.append([sanitise_excel_value(k), sanitise_excel_value(v)])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
