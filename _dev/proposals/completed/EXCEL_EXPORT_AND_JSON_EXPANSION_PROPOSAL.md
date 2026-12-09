# Excel Export and Uniform JSON Expansion Proposal

> **Scope:** UAT items #1 and #2 from `User_Acceptance_testing.md`.
> **Feature area:** Result exports (`core/views/exports.py` and export controls in run/evaluation detail pages).

---

## Why (Problem & Motivation)

Cicada currently exports test-run results (`ExportTestRunView`) and evaluation-run results (`ExportEvaluationRunView`) as plain CSV files (`core/views/exports.py`). In practice, clinical and research datasets routinely contain multi-paragraph notes, long prompts, and formatted JSON responses full of embedded newlines, quotes, and commas.

Although Python's `csv.writer` emits RFC 4180–compliant CSV, **Microsoft Excel frequently mishandles multi-line CSV cells depending on locale, delimiter sniffing, BOM handling, and how the file is opened** (double-click vs. Data Import). Researchers end up with broken rows where a single LLM response splits across multiple spreadsheet rows, corrupting downstream analysis and requiring manual repair.

Second, many prompts instruct models to return structured JSON (e.g. `{"diagnosis": "diabetes", "confidence": "high", "reasoning": "..."}`). When every row returns the same JSON schema, researchers currently have to write Excel formulas or a separate Python script just to pull each key into its own column before they can filter, pivot, or chart the results.

Switching all exports to native Excel (`.xlsx`) — using `openpyxl`, which is already installed in `requirements.txt` (`openpyxl==3.1.5`) — eliminates multi-line corruption at the source, while an opt-in **strict uniform JSON expansion** gives researchers analysis-ready columns without guessing or silently losing the raw model output.

---

## UX Philosophy: Simple by Default, Clear Instructions

- **Default (1-click):** Clicking **Export Excel (.xlsx)** downloads a clean, ready-to-open `.xlsx` workbook with properly wrapped cells, frozen header row, and intact multi-line text. No configuration required.
- **Advanced option (inline toggle / small dropdown next to Export):** A single checkbox or menu option:
  > `[ ] Expand JSON response into columns`
  > *Helper text:* *"Splits structured JSON outputs into one column per key (e.g. `response_diagnosis`) when every row shares the exact same top-level keys. The full `raw_response` column is always kept."*
- **Transparent fallback:** If the user ticks **Expand JSON** on a run whose responses are *not* strictly uniform (e.g. one row returned invalid JSON or a different set of keys), the download still succeeds with `raw_response` intact — and an `Export Info` sheet clearly explains why expansion was skipped (naming the first mismatching row and key difference) so the user is never left wondering why the columns did not appear.

---

## Goals

- Replace CSV exports with `.xlsx` across both `ExportTestRunView` and `ExportEvaluationRunView` (and any future batch/comparison exports).
- Preserve embedded newlines, Unicode characters, and large text blocks cleanly inside Excel cells.
- Protect users against Excel formula injection (`=`, `+`, `-`, `@` prefixes) and Excel's 32,767-character cell limit.
- Provide an optional **strict uniform JSON expansion** (`?expand_json=1`) that expands `raw_response` / `response_parsed` into `json_<key>` columns **only** when every exported row parses to a JSON object (`dict`) with the exact same key set — while **always** retaining the `raw_response` column.
- Stream large workbooks efficiently so 100,000+ row exports do not exhaust server memory.

## Non-goals

- Supporting legacy `.xls` (BIFF) output.
- Best-effort / sparse expansion across mismatched schemas (explicitly rejected in favour of strict uniformity so analysts are never misled by silently shifted or inconsistent schemas).
- Auto-expanding deeply nested arbitrary JSON arrays into multiple relational sheets.

---

## Current Behaviour

In `core/views/exports.py`:

- `ExportTestRunView` writes all `TestRunResult` rows into an in-memory `io.StringIO` via `csv.writer` and returns `text/csv` as `run_<id>.csv`.
- `ExportEvaluationRunView` materialises `list(eval_run.results...)` in memory, writes to `io.StringIO`, and returns `text/csv` as `eval_<id>.csv`.
- Both views output `raw_response` only; `TestRunResult.response_parsed` is ignored during export.
- Templates `core/templates/core/testrun_detail.html` (lines 78–82 and 195–199) and `core/templates/core/evaluationrun_detail.html` (lines 19–23) label these buttons `↓ Export CSV` and `↓ CSV`.

---

## Proposed Technical Design

### 1. Shared Export Service (`core/services/excel_export.py`)

Extract workbook generation out of the views into a dedicated, unit-testable service module so both test-run exports, evaluation-run exports, and future experiment-comparison exports share identical safety and formatting rules.

#### Excel Safety & Formatting Rules

| Concern | Handling | Why |
|---|---|---|
| **Multi-line text** | Normalise `\r\n` → `\n`; enable `wrap_text=True` on long-text cells (standard mode) or store clean strings (write-only streaming mode) | Prevents row-splitting and keeps clinical notes legible when opened in Excel |
| **Excel 32,767-char cell limit** | Truncate cells exceeding 32,767 chars to 32,720 chars + `\n[...truncated at Excel 32,767-char limit]` and record a warning row on the `Export Info` sheet | `openpyxl` silently writes invalid XML or Excel corrupts/repairs the workbook on open if a cell exceeds 32,767 chars |
| **Illegal XML control characters** | Strip ASCII control chars `0x00–0x08`, `0x0B–0x0C`, `0x0E–0x1F` via `openpyxl.cell.cell.ILLEGAL_CHARACTERS_RE` | LLM outputs occasionally emit stray control chars that raise `IllegalCharacterError` in `openpyxl` |
| **Formula injection (DDE / CSV-style)** | Prefix any string starting with `=`, `+`, `-`, `@`, `\t`, or `\r` with a leading apostrophe `'` (or store as explicit string data type with escaped leading formula char) | Prevents untrusted clinical text or LLM responses from executing formulas when opened in Excel |
| **Large exports (memory)** | Use `openpyxl.Workbook(write_only=True)` when row count exceeds a threshold (e.g. `> 5,000` rows) and iterate querysets with `.iterator(chunk_size=1000)`; use standard styled workbook with frozen header row (`ws.freeze_panes = "A2"`), bold header, and sensible capped column widths (14–60 chars) for smaller exports | Balances great visual polish for everyday exports with bounded RAM for 100k+ row datasets |

### 2. Strict Uniform JSON Expansion (`?expand_json=1`)

Add a helper `detect_uniform_json_keys(results_iterable)` in `core/services/excel_export.py`:

1. For each row, obtain the parsed JSON object:
   - Prefer `test_run_result.response_parsed` when already populated.
   - Otherwise fall back to parsing `raw_response` (stripping leading/trailing markdown code fences ```` ```json ... ``` ````, reusing `_parse_response_json` from `core/services/scorer.py`).
2. **Uniformity rule (strict):**
   - There must be at least 1 row.
   - Every row must parse to a JSON `dict` (not `None`, not a `list`, not a scalar, and not an error row with empty response).
   - Every row's `set(parsed.keys())` must be **identical** to the first row's key set.
   - Preserve key order from the first row.
3. **Nested values inside uniform top-level keys:**
   - Scalar values (`str`, `int`, `float`, `bool`, `None`) → written as native Excel types (empty string for `None`, `True`/`False` for bool, numbers as numbers where safe).
   - Nested `dict` or `list` values → serialised cleanly with `json.dumps(val, ensure_ascii=False)` (or dot-flattened *only* if every row has the exact same nested `dict` keys — keep v1 simple: top-level keys expanded, nested dicts/lists compact JSON, documented clearly in helper text).
4. **Column naming & collision avoidance:**
   - Prefix expanded columns with `response_` (e.g. `response_diagnosis`, `response_confidence`) so they never collide with `input_*`, `output_*`, `eval_*`, or metadata columns (`status`, `model`).
   - If a dataset already has a column named `response_<key>`, disambiguate with `json_<key>`.
   - **`raw_response` is ALWAYS included** right before the expanded `response_*` columns so provenance is never lost.
5. **When uniformity fails:**
   - Do **not** expand any JSON columns.
   - Still return the `.xlsx` download containing `raw_response`.
   - Record a clear, human-readable note in the `Export Info` sheet (sheet 2), e.g.:
     - `JSON expansion requested: Yes`
     - `JSON expansion applied: No`
     - `Reason: Row 14 did not contain valid JSON.` or `Reason: Row 22 keys ['diagnosis'] did not match Row 1 keys ['diagnosis', 'confidence'].`

#### Sheet Structure of Exported `.xlsx`

- **Sheet 1 — `Results`:** All columns in logical order:
  - Test run: `row_number`, *(row ID column once implemented)*, `test_run_id`, `model`, `prompt_template`, `input_*`, `output_*`, `prompt_sent`, `raw_response`, `[response_<key>... if expanded]`, `status`, `error_message`, `latency_ms`, `input_tokens`, `output_tokens`.
  - Eval run: `row_number`, *(row ID column once implemented)*, `test_run_id`, `model`, `prompt_template`, `eval_config`, `eval_config_version`, `eval_type`, `input_*`, `output_*`, `prompt_sent`, `raw_response`, `[response_<key>... if expanded]`, `eval_<field>...`, `eval_notes`, `judge_prompt_sent`, `raw_judge_response`.
- **Sheet 2 — `Export Info`:** Metadata block for reproducibility:
  - Project name, dataset version, original filename, run ID, prompt template + version, model name, export timestamp (UTC), exported by, total rows, JSON expansion status & reason (if skipped), and any cell-truncation warnings.

### 3. URL & View Contract

Keep existing URL names (`core:testrun_export`, `core:evaluationrun_export`) so all links stay clean:

- `GET /runs/<uuid:pk>/export/` → returns `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` with `Content-Disposition: attachment; filename="run_<short_id>.xlsx"`.
- `GET /runs/<uuid:pk>/export/?expand_json=1` → attempts strict uniform JSON expansion.
- `GET /evaluations/<uuid:pk>/export/` and `?expand_json=1` → same behaviour with `filename="eval_<short_id>.xlsx"`.
- Enforce the exact same `visible_test_runs(request.user)` / `visible_evaluation_runs(request.user)` access checks.

### 4. UI Controls (Simple + Self-Explanatory)

On `core/templates/core/testrun_detail.html` and `core/templates/core/evaluationrun_detail.html`:

- Replace the single `↓ Export CSV` link with a compact **Export Excel** control:
  - Primary click downloads `.xlsx` directly (`↓ Export Excel`).
  - Adjacent small toggle/popover (or `<details>` dropdown) offers:
    - **Standard Excel (.xlsx)** — *"One row per item, safe for multi-line text."*
    - **Excel with expanded JSON columns (.xlsx)** — *"Turns JSON keys into columns if every row has the exact same structure. Always keeps `raw_response`."*
- On the compact evaluation cards inside `testrun_detail.html`, update `↓ CSV` → `↓ Excel`.

### 5. Performance & Large-Dataset Considerations

- For `expand_json=1`, strict uniformity requires inspecting keys before writing the header row:
  - Do a lightweight first pass selecting only `only("id", "response_parsed", "raw_response", "test_case_row__row_number")` with `.iterator(chunk_size=1000)` to check key uniformity (short-circuiting on the *very first* non-JSON or mismatched-key row!).
  - Then stream the full rows into `openpyxl` in a second pass.
  - Because the first pass short-circuits immediately on non-uniform runs, worst-case overhead only occurs when the dataset actually *is* uniform JSON.
- Note on 100k+ row synchronous downloads: Excel generation for 100,000 rows in `write_only=True` mode typically takes ~5–15 seconds. Keep Gunicorn timeout in mind; if exports regularly exceed 50k+ rows in production, this service design cleanly supports a future async Celery download job without changing the workbook builder.

---

## Implementation Plan

| Concern | Location |
|---|---|
| Excel workbook builder, sanitisation, truncation, strict JSON uniformity check | `core/services/excel_export.py` (new) |
| Reuse JSON fence-stripping parser | `core/services/scorer.py` (`_parse_response_json` → public `parse_response_json`) |
| Switch export views from CSV to `.xlsx` + `?expand_json=1` | `core/views/exports.py` |
| Update export buttons & add "Expand JSON" option with helper text | `core/templates/core/testrun_detail.html`, `core/templates/core/evaluationrun_detail.html` |
| Tests for `.xlsx` validity, newlines, formula escaping, truncation, strict JSON expansion (pass + fail cases), access control | `core/tests.py` |

---

## Testing Plan

Run via `uv run python manage.py test`:

1. `ExportTestRunView` returns HTTP 200, `.xlsx` content type, valid workbook readable by `openpyxl.load_workbook`, with `Results` and `Export Info` sheets.
2. Multi-line `input_*`, `prompt_sent`, and `raw_response` values containing `\n`, `\r\n`, quotes, and commas round-trip intact into a single Excel row/cell.
3. Formula-prefixed values (`=SUM(A1)`, `+cmd`, `-1+1`, `@foo`) are safely neutralised.
4. Values exceeding 32,767 characters are truncated cleanly and logged on `Export Info` without raising errors.
5. Illegal XML control characters (`\x00`, `\x0b`) are stripped cleanly.
6. `?expand_json=1` on a run where all rows return uniform JSON dicts (including markdown-fenced JSON) adds `response_<key>` columns AND retains `raw_response`, marking `JSON expansion applied: Yes` on `Export Info`.
7. `?expand_json=1` when one row has extra/missing keys, returns a JSON list, or has an error/non-JSON response does **not** expand columns, retains `raw_response`, and records the exact mismatching row number in `Export Info`.
8. `ExportEvaluationRunView` supports both standard `.xlsx` and `?expand_json=1`, preserving all `eval_*` columns and `eval_config_version`.
9. Access control: users without visibility to a run/evaluation receive 404.

---

## Success Criteria

- Opening any exported run or evaluation in Microsoft Excel preserves every row 1-to-1, even with long multi-paragraph clinical text and JSON responses.
- Users can opt into JSON column expansion in one extra click, with `raw_response` always preserved and clear feedback whenever strict uniformity is not met.
- No CSV export endpoints remain in the UI.
