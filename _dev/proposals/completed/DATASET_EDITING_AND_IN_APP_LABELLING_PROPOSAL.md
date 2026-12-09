# Scalable Dataset Editing and In-App Human Labelling Proposal

> **Scope:** UAT items #8 and #9 from `User_Acceptance_testing.md`.
> **Feature area:** Dataset row inspection/editing at scale, edit audit trail with historical run snapshots, in-app ground-truth column authoring & labelling workflow, and "labelled rows only" run filtering.

---

## Why (Problem & Motivation)

Right now, `TestCaseVersion` rows can only enter Cicada via CSV/Excel upload (`upload_csv_view`). Once uploaded, there is **no way to view, search, edit, or label rows inside the app**. That creates two major pain points for clinical researchers:

1. **Fixing a single error requires a painful round-trip (Item #8):**
   Suppose a researcher uploads a dataset (potentially **100,000+ rows**) and discovers a typo or incorrect human label on row 4,312. Today they have to open Excel locally, fix the cell, re-upload the entire 100k-row spreadsheet as a new version, and lose continuity with prior runs.
   - At the same time, **reproducibility matters**: if a previous `TestRun` or `EvaluationRun` already ran against row 4,312 *before* the edit, silently rewriting history would make past results look inexplicable. Previous runs must continue to show **the exact values they actually saw**, alongside a clear warning badge that the row has since been edited.
2. **Authoring ground-truth labels directly inside Cicada (Item #9):**
   Often a researcher has raw source data (`input_*` columns — clinical notes, discharge summaries, PDFs) with **no `output_*` ground-truth columns yet**. Today they have to leave Cicada, manually create columns in Excel, type labels across rows, save, and re-upload — losing the ability to view attached documents cleanly, enforce consistent boolean/list values, or label a subset (say 50 rows out of 10,000) and immediately run LLMs **only on the rows that have been labelled**.

Notice how deeply items #8 and #9 share the same architectural foundation:
- **Phase 1 (Item #8):** Fast, scalable Dataset Row Explorer + Inline Cell Editor + `TestCaseRowEdit` Audit Trail + Historical Value Reconstruction for prior runs.
- **Phase 2 (Item #9):** Typed Label Schema (`DatasetLabelColumn` defining boolean, predefined single/multi-select list, free-form tag list, and text columns) + focused Row-by-Row Labelling Workbench (similar to `human_review.html`, with skip/empty support) + **"Only run on labelled rows"** option on `TestRunCreateForm`.

---

## UX Philosophy: Simple by Default, Clear Instructions

### Navigating 100,000+ Rows Without Lag
Never render a giant spreadsheet table in HTML. Instead, give researchers **fast jump & search controls** at the top of the **Browse & Edit Data** page (`/test-cases/versions/<uuid:pk>/data/`):

1. **Jump to row #:** `[ Go to row: 4312 ]` → instant indexed DB lookup (`(version, row_number)`).
2. **Jump by ID / Search:** `[ Search ID or text... ]` + optional column filter `[ All columns ▾ | input_csn | output_label ]` → server-side paginated query (25/50 rows per page).
3. **Filter chips (Phase 2):** `All rows` | `Labelled` | `Unlabelled` | `Edited` — lets reviewers jump straight to unlabelled rows or review recently edited cells.
4. **Clear edit warning when runs exist:**
   > ⚠ **3 test runs already use v2.** Editing a cell updates v2 for *future* runs and evaluations. Previous runs will keep displaying the original values they saw, marked with an *"Edited after run"* indicator.

### In-App Labelling Workbench (Simple for Non-Technical Clinicians)
From any dataset version, clicking **Label data** opens a clean two-step experience:

1. **Define Label Columns** (simple modal/panel, reusable across the dataset version):
   - Add one or more `output_*` columns (auto-prefixing `output_` if the user omits it, with clear helper text: *"Column names automatically start with `output_` so they work immediately with Field Match, AI Judge, and Sensitivity/Specificity."*).
   - Pick a **Field type** with plain-English descriptions:
     - **Boolean (Yes / No)** — renders quick Yes / No toggle buttons + a Clear button (can be left blank/skipped).
     - **Predefined list — Single choice** — author enters allowed options (e.g. `Positive, Negative, Uncertain`); renders clean radio pills / dropdown.
     - **Predefined list — Multiple choice** — author enters allowed options (e.g. `Diabetes, Hypertension, Asthma`); renders checkboxes / clickable tag pills.
     - **Free-form list (tags)** — reviewer types any items and presses Enter to add chips (stored as semicolon-separated values to match Cicada's existing `field_match` list scoring!).
     - **Free text** — open textarea.
   - Every field is **optional/skippable** by default (`Save & Next` or `Skip →` works even if all or some fields are left empty).
2. **Focused Labelling Screen** (two-column layout mirroring `human_review.html`):
   - **Left pane:** Row `#`, Display ID, all `input_*` fields (cleanly wrapped for long clinical notes), and attachment previews/links if present.
   - **Right pane:** The defined label fields with keyboard shortcuts (`y`/`n` for booleans, `Ctrl+Enter` for Save & Next, `→` for Skip), a **Jump to row #** box, a **Next unlabelled row** button, and a progress bar (`42 of 10,000 rows labelled`).
3. **Run only on labelled rows:**
   - On `Create Test Run` (`testrun_create.html`), when the selected dataset version has any `output_*` columns, display a clean checkbox:
     > `[ ] Only run on rows with ground-truth labels` *(shows live count, e.g. "42 of 10,000 rows have labels")*
     > Optional refined dropdown when multiple label columns exist: `Any label column filled (default)` | `All label columns filled` | `Specific column...`

---

## Goals

- Allow editors to locate any row and column efficiently in datasets with **100,000+ rows** (no full-table loads, strict server-side pagination, indexed jump-to-row).
- Allow inline editing of `input_fields` and `expected_output_fields` in-place on a `TestCaseVersion`, with an immutable `TestCaseRowEdit` audit log recording `old_value`, `new_value`, `edited_by`, `edited_at`, and optional `reason`.
- Guarantee that **previous `TestRun`s and `EvaluationRun`s display the exact historical values** that existed at the time they ran, along with a clear **"Row edited after run"** warning badge and diff preview.
- Support in-app creation of typed `output_*` ground-truth columns (`boolean`, `single_select`, `multi_select`, `freeform_list`, `text`), storing values directly in `TestCaseRow.expected_output_fields` so every existing evaluation method (`field_match`, `ai_judge`, `python_eval`, `sens_spec`, Excel export) works with them automatically!
- Support skipping/leaving any label field blank and filtering new `TestRun`s to only rows with filled ground-truth labels.

## Non-goals

- Real-time collaborative multi-user spreadsheet editing (Google Sheets style locking/CRDTs). Simple optimistic concurrency check (`expected_old_value` or `updated_at`) prevents silent overwrites instead.
- Editing binary attachments (`file_*` ZIP contents) inline.
- Automatically re-scoring completed `EvaluationRun`s when ground truth is edited (instead, flag them as having edited ground truth and let the researcher explicitly launch a fresh evaluation).

---

## Proposed Technical Design

### 1. Audit Log & Historical Value Reconstruction (Zero Bloat on 100k+ Rows)

#### Why NOT duplicate `input_fields` / `expected_output_fields` on every `TestRunResult`?
Copying a 20 KB clinical note into every `TestRunResult` across 5 runs on 100k rows would add **10 GB** of redundant JSON to Postgres even when 99.9% of rows are never edited.

Instead, use **Reverse-Replay from `TestCaseRowEdit`**:

```python
class TestCaseRowEdit(models.Model):
    """Immutable audit log entry for an in-place cell edit on a TestCaseRow."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    row = models.ForeignKey(
        TestCaseRow,
        on_delete=models.CASCADE,
        related_name="edits",
    )
    field_group = models.CharField(
        max_length=20,
        choices=[
            ("input", "Input field"),
            ("expected_output", "Expected output / label"),
        ],
    )
    column_name = models.CharField(max_length=255)
    old_value = models.TextField(blank=True, default="")
    new_value = models.TextField(blank=True, default="")
    had_key_before = models.BooleanField(default=True)
    source = models.CharField(
        max_length=20,
        choices=[
            ("manual_edit", "Manual cell edit"),
            ("in_app_label", "In-app labelling"),
        ],
        default="manual_edit",
    )
    reason = models.CharField(max_length=500, blank=True, default="")
    edited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="row_edits",
    )
    edited_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-edited_at"]
        indexes = [
            models.Index(fields=["row", "edited_at"]),
        ]
```

#### How Historical Reconstruction Works (`core/services/row_history.py`)
Given a page of `TestRunResult`s (say 50 rows) or `EvaluationResult`s:

1. Run **one** batched query for all edits on those 50 `row_id`s where `edited_at > min_result_created_at`:
   ```python
   edits = TestCaseRowEdit.objects.filter(
       row_id__in=page_row_ids,
       edited_at__gt=min_created_at,
   ).order_by("-edited_at")
   ```
   *(On unedited datasets, this query returns 0 rows in <1 ms!)*
2. For any result `r` that has edits with `edit.edited_at > r.created_at`:
   - Start with a shallow copy of current `r.test_case_row.input_fields` and `expected_output_fields`.
   - Walk matching edits in **reverse chronological order** (newest → oldest), restoring `old_value` (or deleting the key if `had_key_before=False`).
   - Collect a list of `post_run_edits` (column name, value at run time, current value, edited by, edited at).
3. Return `(historical_input_fields, historical_expected_fields, post_run_edits)`.

**Why this is awesome:**
- Works **retroactively for every `TestRun` and `EvaluationRun` already in the database** before this feature ships!
- Zero extra storage per `TestRunResult` on unedited rows.
- Gives every historical view (`testrun_results_partial.html`, `evaluationrun_detail.html`, the side-by-side Inspector modal, and Excel exports) BOTH the exact historical value AND a warning badge:
  > `⚠ Edited after run` *(hover/click shows: "`output_label` was `negative` when this run executed; changed to `positive` by `alice` on 9 Dec 11:20")*
- Note on `EvaluationRun` metrics (`compute_accuracy`, `compute_sens_spec`): `EvaluationResult.assessment` is already stored per row, while `compute_sens_spec` reads `expected_output_fields`. Updating `compute_sens_spec` to use `historical_expected_fields` (at `eval_run.created_at`) guarantees historical Sensitivity/Specificity numbers **never silently shift** after a post-hoc ground-truth edit, while displaying a banner: *"3 rows in this evaluation had their ground-truth labels edited after this evaluation ran — run a new evaluation to score against the updated labels."*

### 2. Typed Label Columns (`DatasetLabelColumn`) & Storage Compatibility

```python
class LabelFieldType(models.TextChoices):
    BOOLEAN = "boolean", "Boolean (Yes / No)"
    SINGLE_SELECT = "single_select", "Predefined list (single choice)"
    MULTI_SELECT = "multi_select", "Predefined list (multiple choice)"
    FREEFORM_LIST = "freeform_list", "Free-form list (tags)"
    TEXT = "text", "Free text"


class DatasetLabelColumn(models.Model):
    """Schema metadata for an in-app human label column on a TestCaseVersion."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.ForeignKey(
        TestCaseVersion,
        on_delete=models.CASCADE,
        related_name="label_columns",
    )
    name = models.CharField(
        max_length=255,
        help_text="Stored as an output_* column name in version.output_columns.",
    )
    label = models.CharField(
        max_length=255,
        blank=True,
        help_text="Human-friendly question or prompt shown to labellers.",
    )
    field_type = models.CharField(
        max_length=20,
        choices=LabelFieldType.choices,
        default=LabelFieldType.TEXT,
    )
    choices = models.JSONField(
        default=list,
        blank=True,
        help_text="Allowed options for single_select / multi_select types.",
    )
    display_order = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_label_columns",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["version", "display_order", "created_at"]
        unique_together = [["version", "name"]]
```

#### Seamless Integration with Existing `TestCaseVersion` & Scorers
When a user creates a `DatasetLabelColumn` (e.g. `output_sepsis_present` of type `boolean`, or `output_diagnoses` of type `multi_select`):
1. Auto-normalise `name` to start with `output_` (validating slug/identifier characters so it works cleanly in JSON and Excel).
2. Append `name` to `version.output_columns` and `version.column_names` (if not already present — allowing users to also *attach* a typed schema to an existing uploaded `output_*` column!).
3. **Storage format inside `TestCaseRow.expected_output_fields[name]`:**
   - `boolean`: `"true"` or `"false"`, or key omitted / `""` when skipped/empty.
   - `single_select`: exact selected option string, or `""` when skipped.
   - `multi_select` & `freeform_list`: **semicolon-separated string** (e.g. `"Diabetes; Hypertension"`), or `""` when skipped.
     - *Why semicolon-separated?* Look at `core/services/scorer.py` line 227: `_score_list_match` ALREADY splits expected list cells on `";"` for unordered Jaccard scoring! Storing in-app lists as semicolon-separated strings means Field Match, Excel exports, and CSV re-uploads all work out of the box with zero translation friction.
   - `text`: plain string, or `""` when skipped.

#### Fast "Has Label / Evaluation" Indexing for 100k+ Rows
Checking whether a row has at least one non-empty value inside a JSONB dict across 100,000+ rows can become slow if done with a full table scan on every run creation. Add a tiny indexed boolean flag on `TestCaseRow`:

```python
# On TestCaseRow:
has_expected_output = models.BooleanField(
    default=False,
    db_index=True,
    help_text="True when at least one output_* column has a non-empty value.",
)
```

- Populated automatically on CSV/Excel upload (`upload_csv_view`) and updated whenever a row is edited or labelled.
- Backfilled in a one-time data migration for existing `TestCaseRow` records.
- Makes **"Count labelled rows"** (`version.rows.filter(has_expected_output=True).count()`) and **"Jump to next unlabelled row"** (`version.rows.filter(has_expected_output=False, row_number__gt=current).first()`) instantaneous even on **500,000 rows**!

### 3. Efficient Search & Navigation at 100k+ Row Scale

On `/test-cases/versions/<uuid:pk>/data/` (`TestCaseVersionDataView`):
- **Primary fast paths (O(log N) via Postgres B-tree indexes):**
  - Jump directly to `row_number` (`?row=4312`).
  - Filter by `has_expected_output` (`?labelled=1` / `?labelled=0`).
  - Filter to rows that have `TestCaseRowEdit` entries (`?edited=1`).
  - Pagination uses standard page numbers OR keyset jump (`?start_row=4300&page_size=25`) so jumping to row 95,000 doesn't pay `OFFSET 95000` penalty!
- **Column-scoped text/ID search:**
  - Searching within a specific column (especially `id_column` or a short `output_*` column) queries `input_fields__<col>__icontains` / `expected_output_fields__<col>__icontains`.
  - If Postgres is used in production, note in deployment guidance that a GIN index on `input_fields` (or expression index on the project's ID column) can be added if full-text search across 100k+ rows becomes hot; in v1, scope searches by column + cap page size at 50 + show a helpful hint (*"For fastest lookup on large datasets, jump by Row # or filter to a specific column such as your ID column"*).
- **Inline cell editing UX:**
  - Clicking a cell (or clicking **Edit row** to open a clean row-editor drawer/modal showing all `input_*` and `output_*` fields) submits via HTMX `POST /test-cases/versions/<uuid:version_pk>/rows/<uuid:row_pk>/edit/`.
  - Server verifies `editable_projects(request.user)`, checks optimistic concurrency (rejecting with a helpful conflict message if someone else edited that exact cell meanwhile), records `TestCaseRowEdit`, updates `TestCaseRow` + `has_expected_output`, and returns the updated row fragment immediately.
  - Also supports an **Edit History** modal on any row showing every past change (`column`, `old → new`, `user`, `timestamp`, `reason`).

### 4. "Only Run on Labelled Rows" in `TestRunCreateForm` & `execute_test_run`

- Add `only_labelled_rows = models.BooleanField(default=False)` (plus optional `required_label_columns = models.JSONField(default=list, blank=True)` for advanced users) on `TestRun` (or `TestRunSegment`).
- In `TestRunCreateForm` / `testrun_create.html`:
  - Expose live labelled-row counts per `TestCaseVersion` (just like `version_row_counts` already is on line 277 of `core/views/runs.py`!).
  - When the user ticks **Only run on rows with ground-truth labels**, dynamically update the cost estimate and row count preview (e.g. *"42 labelled rows will be run"*).
  - Combines cleanly with row selection (`RUN_ROW_SELECTION_AND_EXPANSION_PROPOSAL.md`) — e.g. *"First 10 labelled rows"* or *"All labelled rows"*.
- In `execute_test_run`:
  - Apply `rows_qs = rows_qs.filter(has_expected_output=True)` (and if `required_label_columns` is specified, check those specific keys are non-empty).

---

## Phased Delivery Recommendation

Because this spans two closely related capabilities, it can be shipped cleanly in two PRs (each independently valuable and single-focus per `AGENTS.md`):

- **PR 1 — Dataset Browser, Inline Editing & Edit Audit Trail (Item #8):**
  `TestCaseRowEdit`, `has_expected_output`, `row_history.py`, scalable row browser with keyset/row-number jump & column search, inline edit endpoint, historical value reconstruction + warning badges on previous runs & evaluations.
- **PR 2 — In-App Labelling Workbench & "Labelled Rows Only" Runs (Item #9):**
  `DatasetLabelColumn` schema builder (boolean, predefined single/multi-select, free-form list, text), two-pane labelling screen with skip & next-unlabelled navigation, and `only_labelled_rows` option on `TestRunCreateForm` / `execute_test_run`.

---

## Implementation Plan

| Concern | Location |
|---|---|
| `TestCaseRowEdit`, `DatasetLabelColumn`, `TestCaseRow.has_expected_output`, `TestRun.only_labelled_rows` | `core/models.py` + `uv run python manage.py makemigrations` |
| Historical value reconstruction (reverse-replay from `TestCaseRowEdit`) | `core/services/row_history.py` (new) |
| Dataset browser, search/jump, inline row edit, edit history views | `core/views/dataset_editor.py` (new), `core/urls.py` |
| Label column manager & two-pane row labelling workbench | `core/views/labelling.py` (new), `core/templates/core/dataset_data.html`, `core/templates/core/dataset_label.html` |
| Entry links ("Browse / Edit Data", "Label Data") on each version row | `core/templates/core/testcase_detail.html` |
| Historical values + "Edited after run" warning badge on past runs & evals | `core/views/runs.py`, `core/views/evaluations.py`, `core/templates/core/testrun_results_partial.html`, `core/templates/core/evaluationrun_detail.html` |
| "Only run on labelled rows" option + live count + task filter | `core/forms.py`, `core/views/runs.py`, `core/templates/core/testrun_create.html`, `core/tasks.py` |
| Tests | `core/tests.py` |

---

## Testing Plan

Run via `uv run python manage.py test`:

1. Editing a `TestCaseRow` updates the JSON field, writes a `TestCaseRowEdit` with accurate `old_value`, `new_value`, `edited_by`, and updates `has_expected_output`.
2. **Historical preservation:** Run `TestRun` A at `t1`, edit row 1's `input_note` and `output_label` at `t2`, run `TestRun` B at `t3`:
   - Viewing `TestRun` A shows the `t1` values AND flags row 1 as edited after the run.
   - Viewing `TestRun` B shows the `t2` values with NO post-run edit warning.
   - Multiple sequential edits on the same cell (`v1 → v2 → v3`) reconstruct `v1` for runs before `t1` and `v2` for runs between `t1` and `t2`.
3. Permissions: Project viewers can browse data read-only, cannot edit cells or create label columns; users without project access get 404.
4. Scalability / navigation: Jumping to `?row=500` on a 1,000-row version returns row 500 without loading all rows; filtering `?labelled=1` / `?labelled=0` uses `has_expected_output`.
5. In-app label column creation: auto-prefixes `output_`, registers in `version.output_columns`, supports all 5 types (`boolean`, `single_select`, `multi_select`, `freeform_list`, `text`), rejects invalid option values on `single_select`/`multi_select`.
6. Skipping/empty fields: saving a row with some or all fields blank succeeds; clearing all fields flips `has_expected_output` back to `False`.
7. Multi-select and free-form list values save semicolon-separated and score accurately with existing `score_field_match` Jaccard matching!
8. Creating a `TestRun` with `only_labelled_rows=True` executes *only* rows where `has_expected_output=True`, and rejects with a clear validation message if 0 rows are labelled.

---

## Success Criteria

- Researchers can jump straight to row #43,120 in a 100k+ row dataset, fix a typo in seconds, and never re-upload the file.
- Prior runs and evaluations remain scientifically auditable: they show the exact values from when they ran plus a clear warning that the row was edited afterward.
- Clinicians can upload raw unlabelled data, define typed label columns (boolean, dropdown, multi-select, free-form tags, text), label rows directly in Cicada (skipping uncertain ones), and run models exclusively on the labelled subset.
