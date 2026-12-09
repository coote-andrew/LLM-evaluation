---
title: Sensitivity, Specificity, PPV, and NPV
summary: Plain-English guide to binary diagnostic accuracy metrics and how to configure them
group: Evaluation types
order: 20
---

When an LLM answers a **yes / no** (binary) clinical question — such as *"Does this discharge summary indicate sepsis?"* or *"Is this lesion malignant?"* — **Overall accuracy** alone can be misleading, especially when positive cases are rare.

Diagnostic accuracy metrics break performance down into four clear numbers alongside a **2×2 confusion matrix**.

## The four outcomes (2×2 matrix)

| | Actual Positive (Ground Truth) | Actual Negative (Ground Truth) |
|---|---|---|
| **Model Predicted Positive** | **True Positive (TP)** — caught a real positive case | **False Positive (FP)** — false alarm |
| **Model Predicted Negative** | **False Negative (FN)** — missed a real positive case | **True Negative (TN)** — correctly cleared a negative case |

## What each metric means

- **Sensitivity** (`TP / (TP + FN)`): *Of all actual positive cases, how many did the model catch?* High sensitivity means few missed cases.
- **Specificity** (`TN / (TN + FP)`): *Of all actual negative cases, how many did the model correctly clear?* High specificity means few false alarms.
- **PPV (Positive Predictive Value)** (`TP / (TP + FP)`): *When the model predicts Positive, how often is it right?*
- **NPV (Negative Predictive Value)** (`TN / (TN + FN)`): *When the model predicts Negative, how often is it right?*

## How to configure it in Cicada

Sensitivity / Specificity is **off by default**. Enable it only on fields or checks that represent a **binary prediction** (Positive vs. Negative):

1. **Field Match (JSON output field):** Cicada reads the **model's actual JSON value** (e.g. `response_parsed["output_has_sepsis"]`) and compares it to your selected `output_*` ground-truth column using your Positive/Negative value lists.
2. **Keyword Match:** Passing the check counts as **Predicted Positive**; failing the check counts as **Predicted Negative**.
3. **AI Judge / Human Review / Python Eval (boolean fields only):** The boolean must record whether the **model predicted Positive** (for example `model_flagged_sepsis = true/false`). **Do not** enable Sensitivity / Specificity on a general *"Is the answer correct?"* boolean — correctness is already shown as **Overall accuracy**.

## Positive / Negative values & excluded rows

By default, Cicada recognises:

- **Positive:** `true`, `yes`, `y`, `1`, `positive`, `present`
- **Negative:** `false`, `no`, `n`, `0`, `negative`, `absent`
- **Blank cells:** Excluded (skipped) so missing labels never silently inflate or deflate metrics.

Click **Edit values** in the evaluation config form to customise these lists for domain-specific terminology (for example, Positive: `malignant`, Negative: `benign`).

Any row whose ground truth or model output is blank, unparseable JSON, a model error, or an unrecognised string (such as `"N/A"` or `"indeterminate"`) is **excluded** from TP/FP/TN/FN and reported explicitly in the excluded-row count on the evaluation results page.
