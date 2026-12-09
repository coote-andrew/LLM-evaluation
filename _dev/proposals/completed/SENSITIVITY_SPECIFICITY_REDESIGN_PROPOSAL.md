# Sensitivity & Specificity Redesign Proposal

> **Scope:** UAT item #5 from `User_Acceptance_testing.md`.
> **Feature area:** Diagnostic accuracy metrics (`core/views/evaluations.py`, `core/templates/core/evaluationconfig_form.html`, `core/templates/core/evaluationrun_detail.html`, and `core/guides/`).

---

## Why (Problem & Motivation)

During UAT, users reported that the sensitivity and specificity settings in Evaluation Configs are confusing and unintuitive. Inspecting `core/views/evaluations.py` (`compute_sens_spec`, lines 580–658) and `core/templates/core/evaluationconfig_form.html` (lines 892–918) reveals **four root causes** — one of which is a serious conceptual bug:

### 1. Conflating *"Model predicted Positive"* with *"Model got the answer right"*
Today, `compute_sens_spec` treats `assessment[name]` (the boolean result of an evaluation check) as the model's **Positive / Negative prediction** (`eval_passed`).
- That works for a **Keyword Match** check like *"response mentions 'sepsis'"*, where `True` means *"the model predicted sepsis (Positive)"* and `False` means *"the model did not (Negative)"*.
- It is **fundamentally wrong** for **Field Match** (and most **AI Judge** / **Human Review** checks), where `assessment[name] == True` means ***"the model's answer matched the expected column"***!
  - Concrete example: suppose `output_has_sepsis = "no"` (Ground Truth = **Negative**) and the model correctly predicts `"no"`.
  - Field Match evaluates `"no" == "no"` → `assessment["output_has_sepsis"] = True`.
  - `compute_sens_spec` sees `ground_truth = False` and `eval_passed = True` → classifies a **100% correct negative** as a **False Positive (FP)**!
  - A perfect classifier ends up with **0% Specificity**.

### 2. Permissive, silent ground-truth coercion
`_ground_truth_positive(value)` (lines 520–549) treats **any unrecognised non-empty string** as **Positive** (`return True`). Values such as `"N/A"`, `"unknown"`, `"borderline"`, or `"unable to assess"` are silently counted as Positive cases, distorting Sensitivity and PPV without any warning.

### 3. Exposed on fields where Sensitivity/Specificity makes no sense
`buildSensSpecRow` is rendered unconditionally on *every* field — including free-text notes, 0–10 integer scores, and multi-class fields — without explaining that diagnostic metrics only apply to **binary (Positive vs. Negative)** outcomes.

### 4. Cryptic UI and hidden overall accuracy
- In `evaluationconfig_form.html`, the UI shows only a bare checkbox `Track sensitivity / specificity` and `Ground truth column:` with zero explanation of what counts as Positive vs. Negative.
- In `evaluationrun_detail.html` (line 41), enabling `sens_spec` hides the `Overall accuracy` card (`{% if accuracy and not sens_spec %}`), and the confusion matrix shows raw chips `TP 36`, `FP 4`, `TN 52`, `FN 8` without plain-English interpretation or a standard 2×2 table.

---

## UX Philosophy: Simple by Default, Clear Instructions

Sensitivity and Specificity are core clinical metrics, so researchers shouldn't need to reverse-engineer Cicada's internals to trust them.

- **Simple default:** Sensitivity/Specificity stays **off** by default. Regular accuracy/field-match evaluations remain completely uncluttered.
- **Only appear where valid:** Only offer the diagnostic metrics toggle on checks/fields that can actually produce a binary prediction (e.g. Keyword checks, Field Match fields, Python/AI Judge/Human boolean prediction fields — never on free-text or integer score fields).
- **Explicit, plain-English configuration ("What counts as Positive?"):**
  Instead of guessing how a check maps to Positive/Negative, the user explicitly confirms two things (with smart defaults pre-filled):
  1. **Ground truth column (`output_*`):** Which spreadsheet column holds the true clinical outcome?
     - *What counts as Positive?* Default preset: `true, yes, 1, positive, present` (editable comma-separated list, or pick a specific value like `sepsis` / `malignant`).
     - *What counts as Negative?* Default preset: `false, no, 0, negative, absent` (editable; option to treat blank cells as **Exclude / Skip** [recommended default] or **Negative**).
  2. **Model prediction source:**
     - **For Field Match (JSON output field):** Reads the **actual model JSON value** (e.g. `response_parsed["output_has_sepsis"]`) — NOT the match boolean! Applies the same Positive/Negative rule (or an explicit positive value) to determine whether the model predicted Positive or Negative.
     - **For Keyword Match:** Check passing = **Predicted Positive**, check failing = **Predicted Negative** (explained explicitly: *"Passing this check means the model predicted Positive"*).
     - **For AI Judge / Human Review / Python:** Explicit radio choice with plain-English preview:
       - *"This boolean field directly records whether the **model predicted Positive** (e.g. `model_flagged_sepsis = true/false`)"* → uses boolean directly as prediction.
       - Note clearly: *"Do not enable this on a general 'Is the answer correct?' field — correctness is already shown as Accuracy."*
- **Live worked example in the config builder:** As soon as the user ticks the toggle, show a tiny 2-line preview box:
  > **How each row will be classified:**
  > If `output_has_sepsis` is **Positive** (`yes`) and the model outputs **Positive** (`yes`) → **True Positive (TP)**.
  > If `output_has_sepsis` is **Negative** (`no`) and the model outputs **Negative** (`no`) → **True Negative (TN)**.
  > Rows with blank or unrecognised values (e.g. `N/A`) are **excluded** and counted separately so they never skew your metrics.

---

## Goals

- Fix the prediction-vs-correctness bug for Field Match so Sensitivity, Specificity, PPV, and NPV reflect the model's actual binary predictions against ground truth.
- Replace silent "any non-empty string = Positive" coercion with explicit, transparent Positive/Negative vocabularies and an **Unclassified / Excluded** counter.
- Hide Sens/Spec controls on non-binary field types (free text, integer).
- Display **both** Overall Accuracy and Diagnostic Metrics (Sensitivity, Specificity, PPV, NPV, F1 optional/secondary) together on `evaluationrun_detail.html`, alongside an intuitive **2×2 Confusion Matrix table** and plain-English takeaway sentences.
- Preserve backwards compatibility for historical `EvaluationConfig` revisions created before this change (honouring immutable revision governance).

## Non-goals

- Multi-class confusion matrices (e.g. 5×5 tables) or ROC-AUC curves (binary classification first; multi-class can be a future extension if needed).
- Mutating historical `EvaluationConfig` revisions in place.

---

## Proposed Technical Design

### 1. Explicit `sens_spec_config` Schema in `scoring_criteria`

Keep `EvaluationConfig.scoring_criteria` JSON backwards-compatible while introducing an explicit structured block on checks/fields that enable diagnostic metrics:

```json
{
  "name": "output_has_sepsis",
  "match_type": "exact",
  "sens_spec": true,
  "expected_output_column": "output_has_sepsis",
  "sens_spec_config": {
    "prediction_source": "model_field_value",
    "positive_values": ["true", "yes", "1", "positive", "present"],
    "negative_values": ["false", "no", "0", "negative", "absent"],
    "blank_policy": "exclude",
    "case_sensitive": false
  }
}
```

#### `prediction_source` Modes

| Eval Type | Allowed `prediction_source` | How Model Prediction (`bool \| None`) is Derived |
|---|---|---|
| `field_match` | `"model_field_value"` (default & only mode) | Reads `response_parsed[field_name]` (NOT `assessment[field_name]`) and classifies using `positive_values` / `negative_values` / `blank_policy`. |
| `keyword_match` | `"check_boolean"` (default) | `assessment[check_name]` (`True` → Predicted Positive, `False` → Predicted Negative). |
| `ai_judge`, `human`, `python_eval` | `"assessment_boolean"` (only allowed on `type == "boolean"` fields) | `assessment[field_name]` (`True` → Predicted Positive, `False` → Predicted Negative), with clear UI guidance that the boolean represents *model predicted positive*, not *answer was correct*. |

#### Strict Value Classification Helper (`core/services/diagnostic_metrics.py`)

Create a dedicated, thoroughly tested service `core/services/diagnostic_metrics.py`:

```python
DEFAULT_POSITIVE_VALUES = ("true", "yes", "1", "positive", "present")
DEFAULT_NEGATIVE_VALUES = ("false", "no", "0", "negative", "absent")

def classify_binary_value(
    value,
    *,
    positive_values: list[str] | tuple[str, ...] = DEFAULT_POSITIVE_VALUES,
    negative_values: list[str] | tuple[str, ...] = DEFAULT_NEGATIVE_VALUES,
    blank_policy: str = "exclude",  # "exclude" | "negative"
    case_sensitive: bool = False,
) -> bool | None:
    """Return True (Positive), False (Negative), or None (Excluded/Unclassified)."""
```

Rules:
- `isinstance(value, bool)` → returns `value` directly.
- `None` or empty/whitespace-only string → `False` if `blank_policy == "negative"` else `None` (excluded).
- Numbers: `1` / `1.0` → `True`, `0` / `0.0` → `False` (when `"1"`/`"0"` are in the configured sets); any other number checks stringified form against configured sets, otherwise returns `None`.
- Strings: strip whitespace, fold case unless `case_sensitive=True`, match against `positive_values` / `negative_values`. Anything not in either set returns `None` (unclassified) — **never silently coerced to Positive**.

#### Backwards Compatibility for Legacy Revisions
- Historical `EvaluationConfig` revisions that have `"sens_spec": true` and **no** `"sens_spec_config"` key continue to compute cleanly:
  - For legacy `field_match` configs, show a subtle info banner on `evaluationrun_detail.html` noting that older v1 revisions used legacy matching rules and recommending creating a new revision for explicit binary prediction mapping (or opt to compute using `model_field_value` for `field_match` — **recommended:** immediately fix `field_match` to read `model_field_value` since reading the match boolean was an unambiguous bug, while keeping legacy `blank_policy="negative"` only when `sens_spec_config` is absent).

### 2. Metrics Calculation Output (`compute_sens_spec`)

For each tracked check/field, return:

```python
{
    "name": "output_has_sepsis",
    "expected_output_column": "output_has_sepsis",
    "prediction_source": "model_field_value",
    "tp": 36, "fp": 4, "tn": 52, "fn": 8,
    "classified_total": 100,
    "excluded_ground_truth": 3,   # e.g. blank or "N/A" in expected column
    "excluded_prediction": 2,     # e.g. model error, invalid JSON, or ambiguous text
    "excluded_total": 5,
    "sensitivity": 0.818,         # TP / (TP + FN)  (also formatted as 81.8%)
    "specificity": 0.929,         # TN / (TN + FP)
    "ppv": 0.900,                 # TP / (TP + FP)
    "npv": 0.867,                 # TN / (TN + FN)
    "prevalence": 0.440,          # (TP + FN) / classified_total
    "plain_summary": {
        "sensitivity": "Caught 36 of 44 actual positive cases (81.8%)",
        "specificity": "Correctly cleared 52 of 56 actual negative cases (92.9%)",
        "ppv": "When the model predicted positive (40 times), it was right 36 times (90.0%)",
        "npv": "When the model predicted negative (60 times), it was right 52 times (86.7%)",
    },
}
```

*Why include `excluded_ground_truth` and `excluded_prediction`?*
If a researcher ran 100 rows and the model returned unparseable JSON on 5 rows, silently dropping them without a count hides model failures. Displaying *"Based on 95 classified rows (5 excluded: 2 ambiguous ground truth, 3 unparseable/non-binary model outputs)"* makes the numbers 100% auditable.

### 3. Evaluation Config UI (`core/templates/core/evaluationconfig_form.html`)

- **Hide Sens/Spec** on non-boolean fields in Human Review, AI Judge, and Python Eval (dynamically show/hide when the user switches Field Type between `boolean`, `integer`, and `text`).
- **For Field Match:** Default `expected_output_column` automatically to the field's own `name` (since Field Match already maps `output_<x>` to JSON key `output_<x>`!) so the user doesn't even have to pick the column twice.
- **Collapsible "Positive / Negative values" customisation:**
  - By default, display a clean summary chip: `Positive: yes, true, 1, positive, present · Negative: no, false, 0, negative, absent · Blanks: skip` with an **Edit values** link.
  - Clicking **Edit values** expands two text inputs (`Positive values`, `Negative values`) and a `Blank cell handling` dropdown (`Skip / Exclude (recommended)` vs `Treat blank as Negative`).
  - This keeps the default form super clean while supporting domain-specific labels (e.g. `Positive: malignant` / `Negative: benign`).
- **Inline "What is Sensitivity / Specificity?" help popover** and a new help guide in `core/guides/sensitivity-and-specificity.md` linked directly from the form and from the results card.

### 4. Evaluation Results Display (`core/templates/core/evaluationrun_detail.html`)

- **Always show Overall Accuracy alongside Sensitivity / Specificity** (remove `and not sens_spec` from line 41) — accuracy and diagnostic metrics answer different questions and complement each other.
- Render a clear **2×2 Confusion Matrix table** for each tracked metric:

```text
                      │ Actual Positive (GT) │ Actual Negative (GT)
──────────────────────┼──────────────────────┼──────────────────────
Model Predicted +     │  TP: 36              │  FP: 4  (false alarm)
Model Predicted −     │  FN: 8  (missed)     │  TN: 52
```

- Show percentages (`81.8%` rather than `0.818`, or `81.8% (0.818)`) with the plain-English subtitle under each card (e.g. *"Caught 36 of 44 actual positives"*).
- If `excluded_total > 0`, show an amber info line detailing how many rows were excluded due to ground-truth blanks/unrecognised values vs. model output errors/non-binary responses.
- Add a small **"How to read these numbers"** collapsible legend for non-statisticians.

---

## Implementation Plan

| Concern | Location |
|---|---|
| New diagnostic metrics engine (`classify_binary_value`, `compute_sens_spec`, plain-English summaries) | `core/services/diagnostic_metrics.py` (new) |
| Wire `compute_sens_spec` + server-side validation of `sens_spec_config` on create/edit | `core/views/evaluations.py` |
| Redesign Sens/Spec builder row (hide on non-boolean, auto-fill Field Match column, collapsible value presets, live worked example) | `core/templates/core/evaluationconfig_form.html` |
| Render 2×2 confusion matrix, percentages, plain-English subtitles, excluded-row counts, and keep Overall Accuracy visible | `core/templates/core/evaluationrun_detail.html` |
| Plain-English help article on Sensitivity, Specificity, PPV, and NPV | `core/guides/sensitivity-and-specificity.md` (new) |
| Tests covering all 4 eval types, Field Match bug fix, custom vocabularies, excluded rows, and legacy configs | `core/tests.py` |

---

## Testing Plan

Run via `uv run python manage.py test`:

1. **Field Match regression test (the core bug fix):** Ground truth `["yes", "yes", "no", "no"]`, model JSON `["yes", "no", "no", "yes"]` → verifies `TP=1, FN=1, TN=1, FP=1` (Sens=50%, Spec=50%), and when model matches all 4 (`["yes", "yes", "no", "no"]`), verifies `TP=2, TN=2, FP=0, FN=0` (Sens=100%, Spec=100%) — proving correct negatives are never counted as FPs.
2. **Keyword Match test:** Check passes on 3/4 positive rows and 1/4 negative rows → verifies `TP=3, FN=1, FP=1, TN=3`.
3. **Custom positive/negative vocabulary:** e.g. `positive_values=["malignant"]`, `negative_values=["benign"]` classifies correctly and excludes `"indeterminate"` with `excluded_ground_truth=1`.
4. **Blank policy:** `blank_policy="exclude"` excludes blank ground truth; `blank_policy="negative"` counts blank ground truth as Negative.
5. **Model failure / non-JSON output:** Excluded from TP/FP/TN/FN and counted in `excluded_prediction`.
6. **Zero-denominator edge cases:** All-positive dataset (`TN+FP == 0`) returns `specificity=None` without division-by-zero; UI renders `—` cleanly.
7. **Evaluation detail view:** Renders both Overall Accuracy and Sensitivity/Specificity cards together, 2×2 matrix cells, and excluded-row count when > 0.
8. **Legacy revision compatibility:** Existing `EvaluationConfig` without `sens_spec_config` still renders without errors.

---

## Success Criteria

- A Field Match evaluation on a perfect binary classifier reports **100% Sensitivity and 100% Specificity** (fixing the current 0% Specificity bug).
- Users never see Sens/Spec options on non-binary fields (free text / integer).
- Researchers can configure binary diagnostic metrics in two clicks using sensible defaults, or customise positive/negative values for domain terminology.
- Every number on the evaluation detail page is accompanied by a plain-English clinical explanation and an auditable excluded-row count.
