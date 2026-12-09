# Run Row Selection and Run Expansion Proposal

> **Scope:** UAT items #6 and #7 from `User_Acceptance_testing.md`.
> **Feature area:** Test run targeting & incremental execution (`core/models.py`, `core/forms.py`, `core/views/runs.py`, `core/tasks.py`, and run templates).

---

## Why (Problem & Motivation)

Running an LLM over a large clinical dataset (thousands to hundreds of thousands of rows) is expensive in both time and API cost. Researchers naturally work **iteratively**:

1. **Smoke-test first, then expand (Item #6):**
   A researcher runs rows `1–10` to verify the prompt, JSON formatting, and latency. Once satisfied, they want to run row `11` onwards (say `11–100`, or the rest of the dataset) **without re-paying for rows 1–10** and without fragmenting one logical experiment across disconnected runs.
   - Today, `TestRun` already has unused `parent_run` and `skip_rows_from_parent` fields in `core/models.py` (lines 610–630), neither of which is exposed in the UI or `TestRunCreateForm` — and `execute_test_run` (lines 180–189) applies `row_limit` *before* excluding parent rows, which would silently miscount rows if ever enabled.
   - Worse, splitting 10 rows + 90 rows into two separate `TestRun` records forces researchers to export two files, run two evaluations, and manually stitch results together — even though the **model, prompt template, and dataset version are identical**.
2. **Targeted row testing (Item #7):**
   Currently `TestRunCreateForm` only offers `row_limit` (*"first N rows"*). If a researcher spots interesting edge cases on rows `4, 17, 42–50, 108` (or wants to re-test specific problem cases after tweaking a prompt), there is no way to run just those rows. They have to either run everything from row 1 up to 108 or manually slice a new CSV and upload a duplicate version.

Supporting **flexible row selection** (`all`, `first N`, or `custom rows/ranges` like `1,2,3-7,8,9`) and **in-place run expansion with explicit execution segments** solves both workflows cleanly while preserving timing transparency and auditability.

---

## UX Philosophy: Simple by Default, Clear Instructions

### On "Create Test Run" (`testrun_create.html`)
Most users just want either **All rows** or **First N rows**. Make that effortless and keep custom syntax one radio click away:

- **Rows to run** (radio group):
  - `(•) All rows` *(default — e.g. "All 250 rows")*
  - `( ) First N rows` → single number input `[ 10 ]`
  - `( ) Specific rows & ranges` → text input with inline syntax help & live preview:
    > Placeholder: `e.g. 1, 2, 3-7, 15, 20-25`
    > *Helper text:* *"Enter 1-indexed row numbers separated by commas. Use a hyphen for inclusive ranges (e.g. `11-50`). Duplicates are automatically merged."*
    > **Live client-side feedback below input:**
    > - Valid: `✓ 14 rows selected (within 250 total rows)` — automatically updates the **Rough estimated cost** card!
    > - Invalid: `✗ Row 310 is out of range (dataset has 250 rows)` or `✗ Invalid range "7-3": start must be ≤ end` (disables submit immediately, backed by identical server-side validation).

### On "Run Detail" (`testrun_detail.html`) — Expanding a Run
When a `TestRun` is in a terminal state (`completed`, `cancelled`, or `failed`) and has unrun rows remaining on its `TestCaseVersion`, show a prominent action button:

> **`+ Expand run`** *(with helper subtitle: "10 of 250 rows run — add more rows using the same prompt & model")*

Clicking **+ Expand run** opens a compact inline panel or modal offering:
- **Quick presets (1-click):**
  - `Run all remaining rows (240 rows)`
  - `Next N rows` (e.g. `[ 50 ]` → *"Runs rows 11–60"*)
  - `Specific rows / ranges` (e.g. `11-50, 75, 80-85` — automatically tells the user if any listed rows were already completed and will be skipped!)
- **Optional checkbox (for failed/error rows):** `[ ] Retry previously failed rows (N errors)` *(tucked cleanly as an option when `rows_failed > 0`)*.
- **Clear transparency on multi-batch runs:**
  - Every expansion is recorded as a `TestRunSegment` (Batch 1, Batch 2, …) with its own timestamp, who triggered it, how many rows it ran, and its own duration.
  - The Run Detail header displays **Total duration** as the **sum of all segments' durations** (never wall-clock gap between Monday and Wednesday!) and displays a clear badge & collapsible **Execution History** timeline whenever a run has more than one segment:
    > `2 batches · Total active runtime: 1m 50.7s`
    > - **Batch 1** — Rows `1–10` (10 rows) · 9 Dec 10:15–10:15 · `12.3s` · by `alice`
    > - **Batch 2** — Rows `11–100` (90 rows) · 9 Dec 14:40–14:42 · `98.4s` · by `alice`
  - Existing evaluations on the run remain untouched and clearly display coverage (e.g. `10 / 100 rows assessed — run expanded after this evaluation`), preventing silent misunderstandings.

---

## Goals

- Support three clean row selection modes on run creation: **All**, **First N**, and **Specific rows/ranges** (`1,2,3-7,8,9`).
- Provide a single canonical parser/validator (`core/services/row_selector.py`) used on the server AND mirrored in lightweight client-side JS so users get instant feedback before submitting while the server remains the source of truth.
- Allow expanding a terminal `TestRun` in-place (appending new `TestRunResult` rows into the same `TestRun`) when using the same `test_case_version`, `prompt_template`, and `model_config`.
- Track each execution slice as a `TestRunSegment` with individual `started_at`, `completed_at`, `duration_seconds`, `selection_spec`, and `created_by`.
- Make `TestRun.total_duration_seconds` summative across segments (sum of active run durations, not calendar elapsed time between expansions).
- Maintain concurrency safety so two users cannot simultaneously expand the same `TestRun`.

## Non-goals

- Changing the prompt template or model when expanding a run (changing either starts a new `TestRun`, via existing `↺ New run (same config)` or the Batch Experiment tool).
- Allowing arbitrary deletion of individual results inside a run.
- Automatically re-running historical `EvaluationRun`s when a `TestRun` is expanded (instead, clearly show partial coverage and offer a 1-click "Evaluate new rows / New evaluation").

---

## Proposed Technical Design

### 1. Row Selection Parser & Validator (`core/services/row_selector.py`)

Create a pure-Python module with zero ORM dependency so it is fast, predictable, and trivially testable.

#### Grammar & Rules
- Input string: comma-separated tokens (whitespace trimmed around commas and hyphens).
- Each token is either:
  - A single positive integer: `^\d+$` (e.g. `5`)
  - An inclusive range: `^(\d+)\s*-\s*(\d+)$` (e.g. `3-7`)
- **Validation errors (clear, user-friendly messages):**
  - Empty input (when custom mode is chosen): *"Enter at least one row number or range, e.g. `1, 2, 3-7`."*
  - Malformed token (e.g. `abc`, `1--5`, `3-`, `-5`, `1.5`): *"Invalid entry `'3-'`. Use single numbers or ranges like `3-7`."*
  - Zero or negative row number: *"Row numbers start at 1 (got `0`)."*
  - Reversed range (`start > end`, e.g. `7-3`): *"Invalid range `'7-3'`: start row must be less than or equal to end row."*
  - Out of bounds (`> max_row`): *"Row 310 exceeds dataset size (250 rows)."*
  - Upper cap on expanded ranges if absurdly malformed (already bounded by `version.row_count`).
- **Normalised representation:**
  - Merge overlapping/duplicate numbers and sort ascending into a canonical list of disjoint inclusive ranges `[(start, end), ...]`, e.g. `1,2,3-7,8,9` → `[(1, 9)]`.
  - **Why store/pass compact ranges `[(1, 9), (15, 15)]` instead of a flat JSON list of 100,000 integers?**
    - If a user types `11-100000` on a 100k-row dataset, storing `[[11, 100000]]` takes 15 bytes instead of ~700 KB in Postgres, and translates directly into a fast SQL `Q(row_number__gte=11, row_number__lte=100000)` query using the existing `(version, row_number)` unique index!
  - Helper functions:
    - `parse_row_spec(spec: str, max_row: int) -> ParsedRowSelection` (returns `ranges`, `canonical_spec`, `row_count`, and `build_row_filter_q()`).
    - `count_overlap(ranges, existing_row_numbers_qs)` so expansion can tell the user: *"12 rows requested: 2 already completed (will be skipped), 10 new rows will run."*

#### Client-Side Validation (`core/static/core/row_selector.js` or inline in template)
Mirror the exact same regex/range checks against the selected `TestCaseVersion`'s `data-row-count` attribute on `input` events:
- Displays live count (`14 rows selected`) or inline red error text.
- Feeds the exact selected row count into `updateCostEstimate()` so the AUD cost estimate updates accurately whether the user picks All, First N, or `1,2,3-7,8,9`.
- Server-side `TestRunCreateForm.clean()` and `TestRunExpandForm.clean()` enforce the exact same rules via `parse_row_spec(...)` so bypassed/direct POST requests are always safely validated.

### 2. Data Model Changes (`core/models.py` + Django `makemigrations`)

#### Add `row_selection_spec` on `TestRun`
Keep `row_limit` for backwards compatibility with existing rows, and add:

```python
# On TestRun:
row_selection_spec = models.TextField(
    blank=True,
    default="",
    help_text="Human-readable summary of selected rows (e.g. 'all', '1-10', '1,2,3-7,8,9').",
)
```

#### Add `TestRunSegment` Model

```python
class TestRunSegment(models.Model):
    """One execution batch within a TestRun (initial run or later expansion)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    test_run = models.ForeignKey(
        TestRun,
        on_delete=models.CASCADE,
        related_name="segments",
    )
    sequence_number = models.PositiveIntegerField()  # 1, 2, 3...
    selection_mode = models.CharField(
        max_length=20,
        choices=[
            ("all", "All rows"),
            ("first_n", "First N rows"),
            ("next_n", "Next N remaining rows"),
            ("custom", "Specific rows / ranges"),
            ("remaining", "All remaining rows"),
            ("retry_failed", "Retry failed rows"),
        ],
        default="all",
    )
    selection_spec = models.TextField(
        blank=True,
        default="",
        help_text="Canonical row specification requested for this batch.",
    )
    row_ranges = models.JSONField(
        default=list,
        blank=True,
        help_text="Resolved list of [start, end] inclusive row_number ranges for this batch.",
    )
    status = models.CharField(
        max_length=20,
        choices=RunStatus.choices,
        default=RunStatus.PENDING,
    )
    rows_requested = models.PositiveIntegerField(default=0)
    rows_completed = models.PositiveIntegerField(default=0)
    rows_failed = models.PositiveIntegerField(default=0)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    duration_seconds = models.FloatField(null=True, blank=True)
    error_message = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_run_segments",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["test_run", "sequence_number"]
        unique_together = [["test_run", "sequence_number"]]
```

#### Link `TestRunResult` to its `TestRunSegment` (Nullable FK)

```python
# On TestRunResult:
segment = models.ForeignKey(
    TestRunSegment,
    on_delete=models.SET_NULL,
    null=True,
    blank=True,
    related_name="results",
)
```

*Why this model is so clean:*
- Existing historical `TestRun` and `TestRunResult` records remain 100% valid without a heavy backfill migration (or a lightweight optional data migration creates 1 segment for existing runs).
- `TestRunResult` retains `unique_together = [['test_run', 'test_case_row']]`, guaranteeing a row is never duplicated inside a `TestRun`.
- Each result knows *which batch* produced it and *when* (`result.created_at` + `result.segment.sequence_number`).
- `TestRun.total_duration_seconds` = sum of `segment.duration_seconds` across all segments (summative runtime, exactly as requested).
- `TestRun.rows_total`, `rows_completed`, `rows_failed`, `total_input_tokens`, and `total_output_tokens` stay accurately aggregated across the whole run so dashboards, cost comparisons, and exports work seamlessly.

### 3. Executing Initial Runs & Expansions (`core/tasks.py`)

Refactor `execute_test_run(self, run_id: str, segment_id: str | None = None)`:

1. Acquire the `TestRun` and target `TestRunSegment` (if `segment_id` is omitted, pick the latest `PENDING` segment for backwards compatibility).
2. Verify access + PHI governance (existing checks stay intact).
3. Mark both `segment.status = RUNNING` and `run.status = RUNNING` (recording `segment.started_at = timezone.now()`, and setting `run.started_at` only if not already set).
4. **Row resolution for the segment:**
   - Start from `TestCaseRow.objects.filter(version=version).order_by("row_number")`.
   - Apply `segment.row_ranges` via OR-combined `Q(row_number__gte=s, row_number__lte=e)` (if `selection_mode == "custom"` or `"first_n"`).
   - If `selection_mode == "retry_failed"`: filter to `TestRunResult` rows with `status != ResultStatus.SUCCESS`.
   - Otherwise, **exclude rows already completed successfully in this `TestRun`** (using `exclude(id__in=TestRunResult.objects.filter(test_run=run, status=ResultStatus.SUCCESS).values("test_case_row_id"))`).
   - If `selection_mode == "next_n"`: slice `[:n]` *after* excluding already-completed rows! (Fixing the slice-before-exclude bug that existed in the old `skip_rows_from_parent` code.)
5. **Counters & summative timing:**
   - Snapshot baseline totals on `run` before starting the segment (or use atomic `F()` / authoritative counts from `TestRunResult` on completion) so retrying failed rows doesn't double-count `rows_completed` or `rows_failed`.
   - When the segment finishes (or is cancelled/fails):
     - `segment.completed_at = timezone.now()`
     - `segment.duration_seconds = time.monotonic() - start_wall`
     - `run.total_duration_seconds = sum(s.duration_seconds or 0.0 for s in run.segments.all())`
     - Recompute/sync `run.rows_completed`, `run.rows_failed`, `run.rows_total`, `run.total_input_tokens`, `run.total_output_tokens` accurately from segments/results.
     - Set `run.status` to `COMPLETED` / `CANCELLED` / `FAILED` matching the segment outcome.
6. **Concurrency guard on `TestRunExpandView`:**
   - Inside `transaction.atomic()` with `TestRun.objects.select_for_update()`, verify `run.status in (COMPLETED, FAILED, CANCELLED)` and no `PENDING`/`RUNNING` segment exists before creating the next `TestRunSegment` and dispatching `execute_test_run`.

### 4. View & URL Surface

- **Modified:** `TestRunCreateView` & `TestRunCreateForm` (`core/forms.py`, `core/views/runs.py`)
  - Accepts `selection_mode` (`all` | `first_n` | `custom`), `row_limit`, `row_selection` (and later `labelled_only` boolean from the In-App Labelling proposal).
  - Creates `TestRun` + `TestRunSegment(sequence_number=1)` and dispatches `execute_test_run(str(run.id), str(segment.id))`.
- **New:** `POST /runs/<uuid:pk>/expand/` → `TestRunExpandView`
  - Permission: `editable_projects(request.user)` (matches cancel/delete permissions, plus `visible_model_configs(request.user)` check so the user can actually invoke the model).
  - Validates the requested expansion (`remaining` | `next_n` | `custom` | `retry_failed`), checks there is at least 1 eligible new row to run (returning a clear message like *"All selected rows have already been completed in this run"* if 0), creates `TestRunSegment(sequence_number=max+1)`, sets `run.status = PENDING`, and dispatches `execute_test_run`.
- **Updated:** `TestRunDetailView` (`core/templates/core/testrun_detail.html`)
  - Shows remaining unrun row count (`e.g. 10 / 250 dataset rows completed`).
  - Shows **+ Expand run** drawer/form when terminal & rows remain (or failed rows exist).
  - Shows **Execution History** when `segments.count() > 1`, including each segment's timestamp, row selection, duration, and user.
  - On evaluation cards, if `eval_run.results.count() < test_run.results.count()`, shows a clear muted tag: `Evaluated 10 of 100 rows` so the user knows the run was expanded after that evaluation.
  - In `testrun_results_partial.html`, when a run has >1 segment, optionally show a subtle `Batch 2` badge (with timestamp tooltip) in the row metadata column.

---

## Implementation Plan

| Concern | Location |
|---|---|
| Canonical row spec parser, validator, range normaliser & SQL `Q` builder | `core/services/row_selector.py` (new) |
| `TestRunSegment` model, `TestRun.row_selection_spec`, `TestRunResult.segment` FK | `core/models.py` + `uv run python manage.py makemigrations` |
| Row selection UI + client-side validator + live cost estimate update | `core/forms.py`, `core/templates/core/testrun_create.html` |
| `TestRunExpandView` + form + URL + concurrency lock | `core/views/runs.py`, `core/forms.py`, `core/urls.py` |
| Segment-aware execution & summative duration in Celery worker | `core/tasks.py` |
| Expand panel, Execution History timeline, partial-eval badge | `core/templates/core/testrun_detail.html`, `core/templates/core/testrun_results_partial.html` |
| Tests | `core/tests.py` |

---

## Testing Plan

Run via `uv run python manage.py test`:

1. `parse_row_spec` unit tests:
   - Single numbers (`"5"`), ranges (`"3-7"`), mixed (`"1, 2, 3-7, 8, 9"` → merged `[(1, 9)]`), unsorted/overlapping (`"10-15, 12-20, 3"` → `[(3, 3), (10, 20)]`).
   - Invalid inputs rejected with clear messages: empty, `0`, `-1`, `7-3`, `abc`, `1-`, out-of-bounds (`max_row + 1`).
2. Creating a run with `selection_mode="custom"` and `row_selection="1,3-5,8"` executes *only* rows 1, 3, 4, 5, 8 (verified against mocked LLM calls) and creates `TestRunSegment` #1.
3. Server-side validation rejects invalid `row_selection` on POST (even if client JS is bypassed) and renders form errors without creating a `TestRun`.
4. Expanding a completed 10-row run with `next_n=15` runs rows 11–25, appends results to the **same** `TestRun`, creates `TestRunSegment` #2, and sets `total_duration_seconds == seg1.duration + seg2.duration`.
5. Expanding with `custom="8-12"` when rows 1–10 already succeeded skips rows 8–10 and only runs rows 11–12 (no duplicate `TestRunResult` rows, no wasted LLM calls).
6. Expanding a `RUNNING` or `PENDING` run is rejected cleanly (both UI and server-side lock).
7. Permission check: a viewer without edit access to the project cannot expand a run; PHI governance check still runs on expansion.
8. Evaluation coverage indicator accurately shows `10 of 25 rows assessed` after expanding a previously evaluated 10-row run.

---

## Success Criteria

- Researchers can run exact subsets like `1,2,3-7,8,9` with instant client-side validation, live cost estimation, and strict server-side enforcement.
- Researchers can run a small pilot (e.g. rows 1–10) and expand the exact same run to rows 11+ without re-running completed rows.
- Run detail clearly communicates when batches were executed at different times, displays summative active runtime, and flags any older evaluations that only cover a subset of the expanded run.
