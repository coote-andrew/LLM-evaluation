# Multi-Pair Experiment Runs and Comparison Proposal

> **Scope:** UAT item #10 from `User_Acceptance_testing.md`.
> **Feature area:** Batch `(prompt × model)` experiment orchestration and side-by-side comparison (`core/models.py`, `core/views/experiments.py`, `core/tasks.py`, and experiment templates).

---

## Why (Problem & Motivation)

When researchers evaluate prompts and models systematically, they rarely want just one `(prompt, model)` pair. A typical clinical evaluation looks like:

- `Prompt 1 × Model 1`
- `Prompt 2 × Model 1`
- `Prompt 3 × Model 1`
- `Prompt 4 × Model 1`
- `Prompt 2 × Model 2`
- `Prompt 3 × Model 3`

Notice that this is **not always a full Cartesian grid** — researchers often test 4 prompt variants on a fast/cheap model first, then take only the best 2 prompts and test them against larger or alternative models.

Today in Cicada, running this 6-pair experiment requires:
1. Filling out `Create Test Run` **six separate times** (re-selecting the same dataset version, row limit, and waiting/navigating back each time).
2. Manually starting the same `EvaluationConfig` **six separate times** after each run completes.
3. Opening six browser tabs (or downloading six files and merging them in Excel) to compare accuracy, sensitivity/specificity, latency, cost, and per-row responses across the six configurations.

Introducing a lightweight **Experiment (Batch Run)** container — built cleanly *on top of* existing `TestRun` and `EvaluationRun` models rather than replacing them — makes launching multi-pair benchmarks effortless and unlocks a first-class side-by-side comparison screen.

---

## UX Philosophy: Simple by Default, Clear Instructions

- **Normal single runs stay untouched:** `Create Test Run` remains the fast 1-screen default for everyday single runs. A clear secondary button (`+ New Experiment (multi-run)`) lives next to `+ New Run` on the Runs page and Project page.
- **Two intuitive ways to build pairs (same clean UI):**
  1. **Select a Project & Dataset Version** (plus row selection: All / First N / Custom ranges / Labelled only — reusing `row_selector.py`).
  2. **Pick `(Prompt × Model)` pairs** using an interactive **Matrix Grid** (Prompts as rows, Models as columns, checkboxes at every intersection!):
     - Want *all* combinations of 3 prompts × 2 models? Click **Select row / Select column / Select all** (1 click).
     - Want the exact asymmetric list from UAT (`P1×M1, P2×M1, P3×M1, P4×M1, P2×M2, P3×M3`)? Just tick those 6 boxes!
     - PHI safety works automatically: if the project has `contains_phi=True`, non-PHI-approved model columns are disabled with a clear lock tooltip explaining why.
  3. **Optional auto-evaluation (1 dropdown):**
     > **Automatically score each run when it finishes (optional):** `[ None — run prompts only ▾ | Field match v2 | Keyword check v1 | AI judge v1 ]`
     > *Helper text:* *"Automatically runs the selected evaluation config on each child run as soon as that run completes, so comparison scores populate automatically."*
  4. **Pre-flight summary card before launch:**
     - Clearly displays: `6 runs × 50 rows = 300 total LLM calls` + per-model breakdown + **Combined rough estimated cost (AUD)**.
     - Plain-English guardrail warning if total calls are very large (e.g. `> 5,000` calls) so no one accidentally launches a 600,000-call batch without noticing.
- **One unified Comparison View** for the whole Experiment:
  - **Summary Leaderboard Table:** One row per `(prompt, model)` run showing Status/Progress, Overall Accuracy, Per-field scores or Sens/Spec (if evaluated), Avg Latency, Total Duration, Tokens, and Est. Cost (AUD) — sortable by any column, with best values subtly highlighted.
  - **Row-by-Row Side-by-Side Comparison Tab:** Pick a row (or filter to *"Rows where runs disagree"*!) and see the original input + expected output at the top, with each `(prompt, model)` response & assessment laid out in clean side-by-side cards/columns!
  - **One-click Excel Comparison Export (`.xlsx`):** Downloads a multi-sheet workbook (`Summary` sheet + `Side-by-Side Rows` sheet).

---

## Goals

- Group an arbitrary set of `(prompt_template, model_config)` pairs executed against the **same `TestCaseVersion` and row selection** into a first-class `Experiment` (or `RunBatch`) object.
- Reuse existing `TestRun`, `TestRunResult`, `EvaluationConfig`, and `EvaluationRun` models so every child run still works with all existing Cicada features (detail page, cancel, expand, inspect modal, individual export, dashboard).
- Support optional automatic evaluation dispatch when each child `TestRun` completes (for non-human eval types: `keyword_match`, `field_match`, `ai_judge`, `python_eval`).
- Provide a clean comparison view with both **aggregate metrics comparison** and **row-by-row output comparison** (including a *"Show disagreements only"* filter!).
- Enforce all existing access controls (`visible_projects`, `visible_model_configs`), PHI governance, and attachment-compatibility validation across every selected pair before launching.

## Non-goals

- Sequential prompt chaining (feeding output of Prompt 1 into Prompt 2 as input — explicitly out of scope; this proposal is strictly for parallel/comparative batch runs).
- Auto-tuning / hyperparameter search loops.
- Comparing runs across *different* dataset versions (every run in an Experiment shares the exact same `TestCaseVersion` and row selection so row-by-row comparisons are strictly apples-to-apples).

---

## Proposed Technical Design

### 1. Data Model (`core/models.py` + Django `makemigrations`)

Keep the schema minimal and strictly additive — an `Experiment` simply owns a set of `TestRun`s:

```python
class Experiment(models.Model):
    """A named batch of (prompt_template, model_config) TestRuns on one dataset version."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    test_case_version = models.ForeignKey(
        TestCaseVersion,
        on_delete=models.CASCADE,
        related_name="experiments",
    )
    row_selection_spec = models.TextField(
        blank=True,
        default="",
        help_text="Row selection applied consistently to every child TestRun.",
    )
    only_labelled_rows = models.BooleanField(default=False)
    auto_eval_config = models.ForeignKey(
        EvaluationConfig,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="auto_experiments",
        help_text="Optional immutable EvaluationConfig revision automatically run on each child run upon completion.",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_experiments",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.name
```

And add one nullable FK + optional ordering integer on `TestRun`:

```python
# On TestRun:
experiment = models.ForeignKey(
    Experiment,
    on_delete=models.SET_NULL,
    null=True,
    blank=True,
    related_name="runs",
)
experiment_order = models.PositiveIntegerField(
    null=True,
    blank=True,
    help_text="Display order of this run within its parent Experiment.",
)
```

*Why link `TestRun.experiment` instead of creating a parallel `ExperimentResult` table?*
- Zero code duplication: rate limiting (`get_limiter` per `model_config`), concurrency capping, cancellation, progress polling, PHI checks, cost estimation, Excel export, and evaluation scoring all work automatically.
- Each run inside an experiment can still be opened on its own `testrun_detail` page (with a breadcrumb back to its parent Experiment) or have additional evaluations attached later.
- Deleting an `Experiment` can offer a clean choice (delete container + child runs, or delete container only via `SET_NULL`).

### 2. Scheduling, Throttling & Auto-Evaluation (`core/tasks.py`)

#### Dispatching Child Runs Safely
When an `Experiment` is submitted with $K$ pairs (e.g. 6 pairs):
1. Validate every `(prompt_template, model_config)` pair inside `ExperimentCreateForm.clean()`:
   - At least 1 pair selected (soft cap e.g. 50 pairs per experiment to prevent accidental explosion).
   - No duplicate `(prompt_template_id, model_config_id)` pairs in the same experiment.
   - All prompt templates belong to `version.test_case`.
   - All model configs are visible, active, PHI-approved (if `version.test_case.contains_phi`), and pass `validate_attachments(model_config, version_attachments)`.
   - If `auto_eval_config` is chosen: belongs to `version.test_case`, is NOT `EvalType.HUMAN` (cannot auto-run human review), and passes `_validate_evaluation_definition(...)`.
2. Inside `transaction.atomic()`, create the `Experiment` and all $K$ `TestRun` records (each with its initial `TestRunSegment` and identical row selection).
3. Dispatch `execute_test_run` for each child `TestRun` via `dispatch_task(...)`:
   - Runs targeting **different models** execute in parallel naturally across Celery workers.
   - Runs targeting the **same model** (e.g. Prompt 1–4 × Model 1) automatically share the per-model rate limiter (`get_limiter(str(model_config.id), ...)`) — note: in multi-process Celery deployments, sequential queuing of same-model runs (or a lightweight Celery `chain` per `model_config`) is even cleaner because it prevents 4 concurrent runs on Model 1 from multiplying concurrency $4\times$ above `model_config.max_concurrency`!
   - **Recommended execution strategy:** Group child runs by `model_config_id` and dispatch one sequential chain per model (e.g. Model 1 runs `P1 → P2 → P3 → P4` in order while Model 2 runs `P2` and Model 3 runs `P3` in parallel!). That respects `model_config.max_concurrency` and `rate_limit_rpm` across the whole experiment without hammering a single endpoint.

#### Auto-Evaluation Hook
At the end of `execute_test_run`, when `run.status == RunStatus.COMPLETED` (and `run.experiment_id` has an `auto_eval_config` set, and no `EvaluationRun` for `(run, auto_eval_config)` exists yet):
- Create `EvaluationRun(evaluation_config=auto_eval_config, test_run=run, created_by=run.created_by)` and dispatch the matching eval task (`execute_keyword_eval`, `execute_field_match_eval`, `execute_ai_judge_eval`, or `execute_python_eval`).
- Even if a user *doesn't* pick `auto_eval_config` up front, provide a **"+ Run evaluation across all completed runs"** button on the Experiment detail page so they can apply any evaluation config to the entire batch in one click later!

### 3. Comparison View & Disagreement Explorer (`core/views/experiments.py`)

#### URL Surface
- `GET /experiments/` → `ExperimentListView` (also linked from the Runs nav/tabs)
- `GET/POST /experiments/create/` → `ExperimentCreateView`
- `GET /experiments/<uuid:pk>/` → `ExperimentDetailView` (Summary Leaderboard + Live Polling while any child run is active)
- `GET /experiments/<uuid:pk>/compare/` → `ExperimentRowCompareView` (Paginated Row-by-Row Side-by-Side Comparison + HTMX filter by `disagreements_only=1`, specific evaluation config, or run subset)
- `POST /experiments/<uuid:pk>/evaluate-all/` → `ExperimentEvaluateAllView` (Launch one `EvaluationConfig` across all terminal child runs that don't yet have it)
- `POST /experiments/<uuid:pk>/cancel/` → `ExperimentCancelView` (Cancel all pending/running child runs in one click)
- `GET /experiments/<uuid:pk>/export/` → `ExportExperimentComparisonView` (Multi-sheet `.xlsx` using `core/services/excel_export.py`)

#### Summary Leaderboard Metrics (`ExperimentDetailView`)
Allow selecting which `EvaluationConfig` to compare on (auto-selecting `experiment.auto_eval_config` or the most commonly shared eval config across the child runs):

| Run | Prompt | Model | Status | Overall Score | Per-Field / Sens-Spec | Errors | Avg Latency | Total Runtime | Est. Cost (AUD) |
|---|---|---|---|---|---|---|---|---|---|
| `#1` | Prompt 1 v1 | GPT-4o-mini | Completed | **84.0%** (42/50) | Sens 88% / Spec 80% | 0 | 640 ms | 18.2s | A$0.04 |
| `#2` | Prompt 2 v1 | GPT-4o-mini | Completed | **92.0%** (46/50) | Sens 94% / Spec 90% | 0 | 690 ms | 19.5s | A$0.05 |
| `#5` | Prompt 2 v1 | Claude Sonnet | Completed | **96.0%** (48/50) | Sens 96% / Spec 96% | 0 | 1,120 ms | 31.0s | A$0.42 |

- Also include a **Matrix Heatmap Toggle** (Prompts as rows × Models as columns, cells coloured by score % — makes patterns like *"Prompt 2 beats Prompt 1 on every model"* jump off the screen instantly!).

#### Row-by-Row Comparison & "Disagreements Only" Filter (`ExperimentRowCompareView`)
- Paginated (e.g. 10 or 20 dataset rows per page, so even 6 runs × 20 rows renders fast).
- Lets the user toggle which child runs are visible side-by-side (e.g. compare just `#2` vs `#5`, or all 6).
- **Disagreements Only toggle:**
  - When an evaluation config is selected: filters to rows where child runs did **not** all get the same pass/fail assessment (e.g. Model 1 passed, Model 2 failed) — the #1 fastest way for researchers to understand *why* one prompt or model beats another!
  - When no evaluation exists yet: filters to rows where normalised responses differ across runs.
- Each row shows:
  - Header: `Row N` + Display ID + original `input_*` & `output_*` (collapsible or fixed left panel).
  - Columns/cards for each selected `(Prompt × Model)`: assessment pass/fail pills, latency/tokens, clamped response preview, and an **Inspect** button opening the side-by-side modal.

#### Multi-Sheet Comparison Excel Export (`ExportExperimentComparisonView`)
Reuses `core/services/excel_export.py`:
- **Sheet 1 — `Summary`:** Exact leaderboard table (Prompt, Prompt Version, Model, Status, Rows Completed, Errors, Accuracy %, Sens/Spec if applicable, Tokens In/Out, Est. Cost AUD, Duration).
- **Sheet 2 — `Row Comparison`:** One row per `TestCaseRow` (`row_number`, Display ID, `input_*`, `output_*`, then for each run: `<RunLabel>_response` and `<RunLabel>_score`).
- **Sheet 3 — `Export Info`:** Experiment metadata, timestamp, dataset version, row selection spec, and any warnings.

### 4. Access Control (`core/access.py`)
Add `visible_experiments(user)` and `editable_experiments(user)` mirroring `visible_test_runs(user)`:
- An `Experiment` is visible if its `test_case_version.test_case` is in `visible_projects(user)` AND every child run's `model_config` is visible (or hide/mask any unshared model configs gracefully; simplest and consistent with `visible_test_runs`: filter child runs through `visible_test_runs(user)` and require `test_case` visibility for the `Experiment`).

---

## Implementation Plan

| Concern | Location |
|---|---|
| `Experiment` model + `TestRun.experiment` & `experiment_order` FKs | `core/models.py` + `uv run python manage.py makemigrations` |
| `visible_experiments` / `editable_experiments` access helpers | `core/access.py` |
| Pair matrix form + full pair validation (PHI, attachments, eval config) + combined cost estimator | `core/forms.py`, `core/views/experiments.py` (new) |
| Per-model chained dispatch + auto-eval trigger on run completion | `core/tasks.py` |
| Create Experiment matrix UI, Leaderboard + Heatmap view, Row-by-Row Comparison & Disagreement filter | `core/templates/core/experiment_list.html`, `experiment_create.html`, `experiment_detail.html`, `experiment_compare.html` (new) |
| Multi-sheet comparison `.xlsx` export | `core/services/excel_export.py`, `core/views/exports.py` |
| Navigation & project/run cross-links ("New Experiment", breadcrumb on `testrun_detail.html`) | `core/templates/core/testrun_list.html`, `testrun_detail.html`, `testcase_detail.html`, `core/urls.py` |
| Tests | `core/tests.py` |

---

## Testing Plan

Run via `uv run python manage.py test`:

1. Creating an `Experiment` with an asymmetric set of pairs (e.g. `P1×M1, P2×M1, P2×M2, P3×M3`) creates 1 `Experiment` and 4 `TestRun`s with identical `test_case_version` and `row_selection_spec`, in the expected `experiment_order`.
2. Validation rejects: empty pair selection, duplicate pairs, prompt belonging to a different project, non-PHI-approved model on a PHI project, incompatible attachment MIME types, or `EvalType.HUMAN` as `auto_eval_config`.
3. Same-model runs are chained sequentially per model while different-model runs dispatch independently.
4. When `auto_eval_config` is set, completing a child `TestRun` automatically creates and dispatches an `EvaluationRun` for that config (and does not duplicate it on retry/re-invocation).
5. `ExperimentEvaluateAllView` dispatches evaluations only for terminal child runs that don't already have an evaluation for that config revision.
6. `ExperimentCancelView` cancels all pending/running child runs without touching already-completed runs.
7. `ExperimentDetailView` computes accurate leaderboard metrics (accuracy, sens/spec, cost, latency) across child runs and renders the matrix view cleanly even with sparse/asymmetric pairs.
8. `ExperimentRowCompareView` with `disagreements_only=1` returns only rows where child run assessments differ.
9. `ExportExperimentComparisonView` produces a valid `.xlsx` with `Summary`, `Row Comparison`, and `Export Info` sheets.
10. Access control: users without access to the project receive 404 on all experiment endpoints.

---

## Success Criteria

- A researcher can set up and launch an asymmetric multi-pair benchmark (`P1×M1, P2×M1, P3×M1, P4×M1, P2×M2, P3×M3`) in under 30 seconds from a single screen, with a clear combined cost estimate before clicking Start.
- Results and evaluation scores automatically aggregate into a sortable leaderboard and Prompt×Model heatmap.
- Researchers can inspect side-by-side outputs row-by-row, filter straight to disagreements between prompts/models, and export the entire comparison to Excel in one click.
