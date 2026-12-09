# Workspace UI, Row Identifiers, Side-by-Side Inspector, and Large-Text Layout Proposal

> **Scope:** UAT items #3, #4, and #11 from `User_Acceptance_testing.md`.
> **Feature area:** Core workspace usability — prompt editor, dataset row identifier, results table layout for long text, and side-by-side inspection modal.

---

## Why (Problem & Motivation)

Real clinical evaluation workflows involve **long prompts** (multi-page instructions, rubrics, and JSON schemas) and **large text blocks** (discharge summaries, multi-note encounters, detailed rationales). Three everyday friction points emerged during UAT:

1. **Cramped prompt editing (`prompttemplate_form.html`):**
   `core/templates/base.html` enforces `max-width: 400px` globally on all `form textarea` elements (lines 131–141), and `prompttemplate_form.html` renders `{{ form.as_p }}` without overriding width or height. Researchers are forced to edit 500-word clinical prompts inside a tiny 400px-wide box with no quick way to copy the template text into an external editor or scratchpad.
2. **No meaningful row identifier & hard-to-compare row details:**
   Results tables and evaluations identify rows only by `Row 1`, `Row 2`, `Row 3`. When reviewing a clinical dataset with patient encounter IDs (e.g. `input_csn`, `input_record_id`, `input_doc_id`), researchers cannot tell *which real case* is being run or evaluated without expanding `Inputs` on every row. Moreover, inspecting a row's original inputs, expected outputs, and the model's response currently requires expanding separate `<details>` blocks stacked in narrow table columns rather than reading them side-by-side.
3. **Jumping, cramped results tables (`testrun_results_partial.html`, `evaluationrun_detail.html`):**
   In `core/templates/core/testrun_detail.html`, `.results-table` has no `table-layout: fixed` and `.log-block` sets `min-width: 320px`. While collapsed, the `Inputs`, `Prompt sent`, and `Response` columns shrink to narrow summary links. Clicking any `<details>` element suddenly forces that column to jump to 320px+ wide, shoving neighbouring columns across the screen and causing horizontal scrollbar whiplash.

Fixing these three issues together gives researchers a calm, predictable reading experience built specifically for long-form clinical text.

---

## UX Philosophy: Simple by Default, Clear Instructions

- **Zero extra setup required:** The larger prompt editor, copy button, stable text layout, and side-by-side inspector modal work immediately on every existing project and run.
- **Opt-in Row ID column with plain-English guidance:**
  - When uploading a dataset (or later on the Project / Version detail page), users see a single optional dropdown:
    > **Display ID column (optional):** `[ None — use row number only ▾ ]`
    > *Helper text:* *"Pick a column (such as `input_csn` or `input_case_id`) to display next to the row number in runs, evaluations, and human review so you can tell at a glance which case you're looking at."*
  - If not set, everything continues to show `Row 1`, `Row 2`, etc. seamlessly.
- **Consistent "Inspect" action:** Every row in Test Run Results and Evaluation Results gets a clear **Inspect** button (`⤢ Compare` / `Inspect`) that opens a full-width side-by-side modal without leaving the page or losing scroll/pagination state.

---

## Goals

1. **Prompt editor (`prompttemplate_form.html`):**
   - Full-width (up to container width, e.g. `max-width: 1100px`), generous height (e.g. `min-height: 360px`, vertically resizable), monospace/readable font, live character & approximate token counter, and click-to-insert placeholder pills for `{input_*}` columns.
   - One-click **Copy prompt** button with visual `"Copied ✓"` feedback (works both on the edit page and on the read-only `Prompt template used` snapshot on `testrun_detail.html`).
2. **Designated Row ID column (`id_column`):**
   - Persist an optional `id_column` on `TestCaseVersion` (and optionally a project-level default `default_id_column` on `TestCase` so subsequent uploads auto-select the same column if present).
   - Display the row's ID value alongside `Row N` in:
     - `testrun_results_partial.html` (live and completed runs),
     - `evaluationrun_detail.html`,
     - `human_review.html`,
     - the new side-by-side inspector modal, and
     - Excel exports (`EXCEL_EXPORT_AND_JSON_EXPANSION_PROPOSAL.md`).
3. **Side-by-side Inspector Modal:**
   - Clicking **Inspect** on any row opens a wide modal (`width: min(1200px, 95vw)`, `max-height: 88vh`) with two independently scrollable panes:
     - **Left pane:** Row metadata (`Row #`, `Display ID`), **Original Input Data** (formatted field-by-field with copy buttons), and **Expected Output** (if present). Optional tab/toggle for **Exact Prompt Sent**.
     - **Right pane:** **Model Response** (pretty-printed JSON via `formatResponse` or clean wrapped prose, plus a Copy response button, status/latency/token badges), and — when opened from an Evaluation page — the **Assessment / Scores & Judge Log**.
   - Keyboard navigation: `Esc` closes, `←` / `→` (or Prev/Next buttons in the modal header) step through rows on the current page without closing the modal!
4. **Large-text-friendly Results Tables:**
   - Lock column proportions with `table-layout: fixed` and percentage/explicit widths so opening or closing content **never shifts columns around**.
   - Replace cramped inline expanding boxes with a clean **multi-line clamped preview** (e.g. 3–4 lines of wrapped text with subtle fade/ellipsis) + the **Inspect** modal for deep reading, and an optional full-row expandable drawer (`<tr class="detail-drawer">`) spanning all columns (`colspan`) if a user wants inline reading without moving any columns!

## Non-goals

- Enforcing uniqueness on `id_column` (duplicate IDs in a dataset should not block uploads; it is a display identifier, though we can show a gentle note if duplicates exist).
- Rich-text / WYSIWYG editing of prompts (prompts are plain text with `{placeholder}` variables).
- Building a full spreadsheet grid editor here (covered separately in `DATASET_EDITING_AND_IN_APP_LABELLING_PROPOSAL.md`).

---

## Proposed Technical Design

### 1. Prompt Template Editor Upgrade

#### Files
- `core/forms.py`: Add widget attributes on `PromptTemplateForm.Meta.widgets["template_text"]` (`rows=18`, `class="prompt-editor-textarea"`).
- `core/templates/core/prompttemplate_form.html`:
  - Replace `{{ form.as_p }}` with explicit structured form fields so `name` and `response_format` sit cleanly in a compact top row, and `template_text` gets a dedicated full-width workspace (`max-width: 1100px`, `min-height: 360px`, `resize: vertical`, `font-family: Consolas, 'Cascadia Code', monospace`, `line-height: 1.5`).
  - Add a toolbar directly above the textarea:
    - **Copy prompt** button (`navigator.clipboard.writeText(...)` with fallback for non-HTTPS local dev via `textarea.select()` / `execCommand('copy')`, changing label to `Copied ✓` for 2 seconds).
    - Live **character count** and rough token hint (`~N tokens`).
    - Make the existing `Available input columns` badges clickable so clicking `{input_note}` inserts it at the cursor position (matching the existing `insertPlaceholder` pattern in `evaluationconfig_form.html`).
- `core/templates/core/testrun_detail.html`:
  - Add a matching **Copy** button next to `Prompt template used` so researchers can grab the exact historical snapshot easily.

### 2. Designated ID Column (`id_column`)

#### Data Model (`core/models.py` + Django `makemigrations`)
Add two nullable/blank `CharField` fields (non-breaking, zero data migration needed):

```python
# On TestCase (project-level convenience default for future uploads):
default_id_column = models.CharField(
    max_length=255,
    blank=True,
    default="",
    help_text="Optional column name (e.g. input_csn) used as the row display ID on new uploads.",
)

# On TestCaseVersion (authoritative column for this specific dataset version):
id_column = models.CharField(
    max_length=255,
    blank=True,
    default="",
    help_text="Column name whose value identifies each row in runs and evaluations.",
)
```

Add a small helper property on `TestCaseRow` (or template helper) to resolve the display ID cleanly without N+1 queries (when `version` is `select_related`):

```python
def get_display_id(self, id_column: str | None = None) -> str:
    col = id_column if id_column is not None else self.version.id_column
    if not col:
        return ""
    if col in (self.input_fields or {}):
        val = self.input_fields.get(col)
    elif col in (self.expected_output_fields or {}):
        val = self.expected_output_fields.get(col)
    else:
        val = None
    return "" if val is None else str(val).strip()
```

*Why allow any column in `column_names` (including unprefixed or `input_*` columns)?*
Wait — check `core/services/csv_parser.py`! Currently `parse_csv` / `parse_excel` only persists `input_*`, `output_*`, and `file_*` values onto `TestCaseRow`; unprefixed columns are listed in `column_names` but their cell values are dropped. Therefore:
- In v1, restrict the `id_column` picker to `version.input_columns + version.output_columns` (typically an `input_*` column like `input_csn` or `input_patient_id`) and clearly state in the upload helper text: *"Any `input_*` column (for example `input_case_id`) can be marked as the Row ID."*
- Note: Even if an `input_*` column is marked as the Row ID, it does **not** need to be used inside the prompt template (`build_prompt` ignores unreferenced `input_*` columns automatically). Highlighting that fact in the instructions reassures researchers that adding `input_case_id` won't pollute their prompts!

#### Where Users Set/Change `id_column`
1. **During upload (`core/templates/core/testcase_upload.html` / `upload_csv_view`):**
   - Optional field `id_column` on `TestCaseUploadForm` (validated against parsed `input_columns + output_columns`; if left blank and the target project has `default_id_column` present in the new upload, auto-inherit it).
2. **After upload (`core/templates/core/testcase_detail.html`):**
   - Inline selector or small `POST /test-cases/versions/<uuid:pk>/id-column/` endpoint (permission-checked with `editable_projects(request.user)`) so researchers can designate or change the display ID column on any existing version without re-uploading!
   - Changing `id_column` is display-only metadata — it does not mutate row data or invalidate any runs.

#### Where Row ID Appears
- `testrun_results_partial.html`: First column shows `Row 1` and underneath in muted monospace `ID: CSN-48291` (with tooltip showing full value if long).
- `evaluationrun_detail.html`: First column shows `Row 1` + `ID: CSN-48291` + assessor.
- `human_review.html`: Header shows `Human Review — Row 1 / 50 · ID: CSN-48291`.
- Inspector modal header: `Row 1 · CSN-48291`.

### 3. Stable Large-Text Layout + Side-by-Side Inspector Modal

#### Fixing the Jumping Table Layout
In `core/templates/core/testrun_detail.html`, `testrun_results_partial.html`, and `evaluationrun_detail.html`:

- Apply `table-layout: fixed; width: 100%;` to `.results-table` and evaluation results table.
- Define explicit, stable column widths:
  - Test run results:
    - `# / ID`: `9rem`
    - `Status`: `5.5rem`
    - `Latency / Tokens`: `7.5rem` (combine compactly to free horizontal space for text!)
    - `Inputs (preview)`: `24%`
    - `Response (preview)`: `flex / remaining (~40%+)`
    - `Actions`: `6.5rem` (`Inspect` button)
  - Evaluation results:
    - `Row / ID`: `9rem`
    - `Assessment`: `18%`
    - `Expected`: `20%`
    - `Model response`: `remaining`
    - `Notes / Judge`: `18%`
    - `Actions`: `6rem` (`Inspect` button)
- Replace inline `<details><div class="log-block" style="min-width: 320px;">` with:
  - A **3-line clamped text preview** (`display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; word-break: break-word;`) inside the cell so researchers can scan 10–20 rows quickly without a single click and without any column ever changing width.
  - Clicking **Inspect** (or clicking the preview cell itself) opens the side-by-side modal.

#### Side-by-Side Inspector Modal Architecture
Instead of bloating the HTML table with megabytes of duplicated hidden modal DOM on every row (which would slow down 50–100 row pages with huge clinical notes), fetch row detail lazily via **HTMX** (already loaded in `base.html`) or lightweight JSON endpoint:

- **Endpoint 1:** `GET /runs/<uuid:run_pk>/results/<uuid:result_pk>/inspect/`
  - Permission: `visible_test_runs(request.user)`.
  - Returns an HTML fragment rendered into `#inspector-modal-body` containing:
    - Header: `Row N`, Display ID badge, Status badge, Latency, Tokens, `← Prev` / `Next →` buttons (linked to adjacent result IDs in the run so users can browse through results seamlessly without closing the modal).
    - **Left pane (Original Data):**
      - Tab toggle: **Input & Expected Data** (default) | **Exact Prompt Sent**
      - Each `input_*` column rendered as a labelled readable block (`white-space: pre-wrap; overflow-wrap: anywhere;`) with a subtle Copy icon.
      - Each `output_*` column rendered below under **Expected Output**.
      - Attachment filenames/badges if `file_fields` exist.
    - **Right pane (Model Output):**
      - Model name & prompt template version.
      - Error/warning banner if present.
      - Formatted response (JSON syntax-highlighted via `formatResponse`, or wrapped plain text) with a **Copy response** button and a toggle between **Formatted** and **Raw** text.
- **Endpoint 2:** `GET /evaluations/<uuid:eval_pk>/results/<uuid:eval_result_pk>/inspect/`
  - Permission: `visible_evaluation_runs(request.user)`.
  - Reuses the exact same two-pane modal component, adding an **Assessment Summary** bar at the top of the right pane (pass/fail pills, notes, and collapsible **Judge prompt / Judge raw response** for AI Judge runs).

*Why HTMX lazy fetch beats inline DOM embedding?*
When a dataset row contains a 20 KB clinical note and a 10 KB model response, rendering 50 rows on a page already moves ~1.5 MB of text. Using a lightweight clamped preview in the table (truncated server-side to ~300 chars via a template filter or helper for the list query, or bounded slice) and loading the full row text on demand when clicking **Inspect** makes the table page load dramatically faster AND keeps the modal crisp!

---

## Implementation Plan

| Concern | Location |
|---|---|
| Add `default_id_column` on `TestCase` and `id_column` on `TestCaseVersion` | `core/models.py` + `uv run python manage.py makemigrations` |
| Add `id_column` optional field on upload + setter endpoint on version | `core/forms.py`, `core/views/cases.py`, `core/urls.py`, `core/templates/core/testcase_upload.html`, `core/templates/core/testcase_detail.html` |
| Upgrade prompt editor width/height, Copy button, clickable placeholder pills, char/token counter | `core/forms.py`, `core/templates/core/prompttemplate_form.html`, `core/templates/core/testrun_detail.html` |
| Fixed-layout results tables with clamped previews + Row ID display | `core/templates/core/testrun_detail.html`, `core/templates/core/testrun_results_partial.html`, `core/templates/core/evaluationrun_detail.html`, `core/templates/core/human_review.html` |
| Side-by-side Inspector modal views & shared partial template | `core/views/runs.py`, `core/views/evaluations.py`, `core/templates/core/_row_inspector_modal.html`, `core/urls.py` |
| Tests | `core/tests.py` |

---

## Testing Plan

Run via `uv run python manage.py test`:

1. Prompt edit page renders full-width textarea class, Copy button, and clickable placeholder badges.
2. Uploading a CSV/Excel with `id_column="input_csn"` stores `version.id_column = "input_csn"` and rejects an `id_column` that does not exist in the file.
3. Setting/updating `id_column` via the version endpoint respects `editable_projects` (viewers get 404/403; editors succeed).
4. `TestRunResultsPartialView`, `EvaluationRunDetailView`, and `HumanReviewView` render the configured row ID value when set, and gracefully fall back to `Row N` when unset or blank.
5. `TestRunResultInspectView` and `EvaluationResultInspectView` return HTTP 200 with full input, expected output, prompt sent, and raw response for authorised users, and 404 for unauthorised users.
6. Prev/Next navigation links in the inspector point to the adjacent `TestRunResult` / `EvaluationResult` ordered by `row_number`.

---

## Success Criteria

- Editing a multi-paragraph prompt requires no horizontal scrolling and can be copied to the clipboard in one click.
- Clicking into any row on a test run or evaluation opens a clean side-by-side view of original data vs. model output without shifting table columns behind it.
- Tables with long text blocks maintain fixed, predictable column widths across all viewport sizes.
- Researchers can immediately identify each case by its domain ID (e.g. CSN / document ID) in runs, evaluations, human review, and the inspector modal.
