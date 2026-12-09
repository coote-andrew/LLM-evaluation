"""Diagnostic accuracy metrics (Sensitivity, Specificity, PPV, NPV) for binary evaluations."""

from __future__ import annotations

import math

from core.models import EvalType, ResultStatus

DEFAULT_POSITIVE_VALUES: tuple[str, ...] = ("true", "yes", "y", "1", "positive", "present")
DEFAULT_NEGATIVE_VALUES: tuple[str, ...] = ("false", "no", "n", "0", "negative", "absent")
VALID_BLANK_POLICIES: tuple[str, ...] = ("exclude", "negative")

ALLOWED_PREDICTION_SOURCES: dict[str, tuple[str, ...]] = {
    EvalType.FIELD_MATCH: ("model_field_value",),
    EvalType.KEYWORD_MATCH: ("check_boolean",),
    EvalType.AI_JUDGE: ("assessment_boolean",),
    EvalType.HUMAN: ("assessment_boolean",),
    EvalType.PYTHON_EVAL: ("assessment_boolean",),
}


def _normalise_vocab(values: list[str] | tuple[str, ...], case_sensitive: bool) -> set[str]:
    result: set[str] = set()
    for v in values:
        s = str(v).strip()
        if not s:
            continue
        result.add(s if case_sensitive else s.lower())
    return result


def classify_binary_value(
    value,
    *,
    positive_values: list[str] | tuple[str, ...] = DEFAULT_POSITIVE_VALUES,
    negative_values: list[str] | tuple[str, ...] = DEFAULT_NEGATIVE_VALUES,
    blank_policy: str = "exclude",
    case_sensitive: bool = False,
) -> bool | None:
    """Classify a value as True (Positive), False (Negative), or None (Excluded/Unclassified).

    Never silently coerces unrecognised non-empty strings to Positive.
    """
    if isinstance(value, bool):
        return value

    if value is None:
        return False if blank_policy == "negative" else None

    pos_set = _normalise_vocab(positive_values, case_sensitive)
    neg_set = _normalise_vocab(negative_values, case_sensitive)

    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None
        candidates = [str(value)]
        if isinstance(value, float) and value.is_integer():
            candidates.insert(0, str(int(value)))
        for cand in candidates:
            key = cand if case_sensitive else cand.lower()
            if key in pos_set:
                return True
            if key in neg_set:
                return False
        return None

    s = str(value).strip()
    if s == "":
        return False if blank_policy == "negative" else None

    key = s if case_sensitive else s.lower()
    if key in pos_set:
        return True
    if key in neg_set:
        return False
    return None


def _criteria_items_for_eval_type(eval_type: str, scoring_criteria: dict) -> list[dict]:
    if eval_type == EvalType.KEYWORD_MATCH:
        return list(scoring_criteria.get("checks", []))
    if eval_type == EvalType.FIELD_MATCH:
        return list(scoring_criteria.get("fields", []))
    if eval_type == EvalType.AI_JUDGE:
        return list(scoring_criteria.get("output_fields", []))
    if eval_type == EvalType.HUMAN:
        return list(scoring_criteria.get("review_fields", []))
    if eval_type == EvalType.PYTHON_EVAL:
        return list(scoring_criteria.get("output_fields", []))
    return []


def _resolved_expected_column(eval_type: str, item: dict) -> str:
    """Return the ground truth column name for a sens_spec item.

    For Field Match, the field name itself matches the spreadsheet's expected
    output column, so we assume it automatically when expected_output_column
    is not explicitly set.
    """
    col = str(item.get("expected_output_column", "")).strip()
    if col:
        return col
    if eval_type == EvalType.FIELD_MATCH:
        return str(item.get("name", "")).strip()
    return ""


def validate_sens_spec_criteria(eval_type: str, scoring_criteria: dict) -> list[str]:
    """Validate sens_spec and sens_spec_config blocks on scoring_criteria items."""
    errors: list[str] = []
    if not isinstance(scoring_criteria, dict):
        return errors

    items = _criteria_items_for_eval_type(eval_type, scoring_criteria)
    allowed_sources = ALLOWED_PREDICTION_SOURCES.get(eval_type, ())
    requires_boolean_type = eval_type in (
        EvalType.AI_JUDGE,
        EvalType.HUMAN,
        EvalType.PYTHON_EVAL,
    )

    for item in items:
        if not isinstance(item, dict) or not item.get("sens_spec"):
            continue
        name = item.get("name") or "unnamed"

        if requires_boolean_type and item.get("type") != "boolean":
            errors.append(
                f"Sensitivity / specificity on '{name}' is only supported for boolean fields."
            )

        if not _resolved_expected_column(eval_type, item):
            errors.append(
                f"Select a ground truth column for sensitivity / specificity on '{name}'."
            )

        cfg = item.get("sens_spec_config")
        if cfg is None:
            continue
        if not isinstance(cfg, dict):
            errors.append(f"Invalid sens_spec_config on '{name}': expected an object.")
            continue

        pred_source = cfg.get("prediction_source")
        if pred_source is not None and pred_source not in allowed_sources:
            errors.append(
                f"Invalid prediction_source '{pred_source}' for '{name}' on {eval_type}."
            )

        blank_policy = cfg.get("blank_policy")
        if blank_policy is not None and blank_policy not in VALID_BLANK_POLICIES:
            errors.append(
                f"Invalid blank_policy '{blank_policy}' on '{name}' (must be 'exclude' or 'negative')."
            )

        case_sensitive = bool(cfg.get("case_sensitive", False))
        pos_vals = cfg.get("positive_values")
        neg_vals = cfg.get("negative_values")

        if pos_vals is not None:
            if not isinstance(pos_vals, list) or not _normalise_vocab(pos_vals, case_sensitive):
                errors.append(
                    f"Positive values for '{name}' must contain at least one non-empty value."
                )
        if neg_vals is not None:
            if not isinstance(neg_vals, list) or not _normalise_vocab(neg_vals, case_sensitive):
                errors.append(
                    f"Negative values for '{name}' must contain at least one non-empty value."
                )

        if isinstance(pos_vals, list) and isinstance(neg_vals, list):
            overlap = _normalise_vocab(pos_vals, case_sensitive) & _normalise_vocab(
                neg_vals, case_sensitive
            )
            if overlap:
                overlap_str = ", ".join(sorted(overlap))
                errors.append(
                    f"Positive and negative values overlap on '{name}': {overlap_str}."
                )

    return errors


def resolve_sens_spec_config(eval_type: str, item: dict) -> tuple[dict, bool]:
    """Return (normalised_config, is_legacy) for a sens_spec-enabled check/field."""
    raw_cfg = item.get("sens_spec_config")
    is_legacy = not isinstance(raw_cfg, dict)
    cfg = raw_cfg if isinstance(raw_cfg, dict) else {}

    allowed_sources = ALLOWED_PREDICTION_SOURCES.get(eval_type, ("assessment_boolean",))
    default_source = allowed_sources[0]
    prediction_source = cfg.get("prediction_source")
    if prediction_source not in allowed_sources:
        prediction_source = default_source

    default_blank_policy = "negative" if is_legacy else "exclude"
    blank_policy = cfg.get("blank_policy", default_blank_policy)
    if blank_policy not in VALID_BLANK_POLICIES:
        blank_policy = default_blank_policy

    positive_values = cfg.get("positive_values")
    if not isinstance(positive_values, (list, tuple)) or not positive_values:
        positive_values = list(DEFAULT_POSITIVE_VALUES)
    else:
        positive_values = [str(v).strip() for v in positive_values if str(v).strip()]
        if not positive_values:
            positive_values = list(DEFAULT_POSITIVE_VALUES)

    negative_values = cfg.get("negative_values")
    if not isinstance(negative_values, (list, tuple)) or not negative_values:
        negative_values = list(DEFAULT_NEGATIVE_VALUES)
    else:
        negative_values = [str(v).strip() for v in negative_values if str(v).strip()]
        if not negative_values:
            negative_values = list(DEFAULT_NEGATIVE_VALUES)

    resolved = {
        "prediction_source": prediction_source,
        "positive_values": positive_values,
        "negative_values": negative_values,
        "blank_policy": blank_policy,
        "case_sensitive": bool(cfg.get("case_sensitive", False)),
    }
    return resolved, is_legacy


def get_sens_spec_checks(eval_run) -> list[dict]:
    """Return checks/fields from scoring_criteria with sens_spec=True and expected_output_column set."""
    criteria = eval_run.evaluation_config.scoring_criteria or {}
    eval_type = eval_run.evaluation_config.eval_type
    items = _criteria_items_for_eval_type(eval_type, criteria)
    requires_boolean = eval_type in (
        EvalType.AI_JUDGE,
        EvalType.HUMAN,
        EvalType.PYTHON_EVAL,
    )

    flagged = []
    for item in items:
        if not isinstance(item, dict):
            continue
        expected_col = _resolved_expected_column(eval_type, item)
        if not (item.get("sens_spec") and expected_col):
            continue
        if requires_boolean and item.get("type") not in (None, "boolean"):
            continue
        if item.get("expected_output_column") != expected_col:
            item = {**item, "expected_output_column": expected_col}
        flagged.append(item)
    return flagged


def _pct(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round((numerator / denominator) * 100.0, 1)


def _ratio(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 3)


def compute_sens_spec_details(eval_run) -> tuple[list[dict] | None, list[dict]]:
    """Compute sensitivity/specificity summaries AND per-row classification details.

    Returns ``(summary_list_or_None, row_details)``. Each entry in ``row_details``
    contains row metadata plus a ``fields`` dict keyed by check/field name with
    ``raw_gt``, ``gt_class``, ``raw_pred``, ``pred_class``, and ``outcome``.
    """
    flagged = get_sens_spec_checks(eval_run)
    if not flagged:
        return None, []

    results = list(
        eval_run.results.select_related(
            "test_run_result__test_case_row"
        ).order_by("test_run_result__test_case_row__row_number")
    )
    if not results:
        return None, []

    from core.services.row_history import attach_historical_to_eval_results

    attach_historical_to_eval_results(results, eval_run_timestamp=eval_run.created_at)

    eval_type = eval_run.evaluation_config.eval_type
    stats: dict[str, dict] = {}
    for item in flagged:
        name = item["name"]
        resolved_cfg, is_legacy = resolve_sens_spec_config(eval_type, item)
        stats[name] = {
            "tp": 0,
            "fp": 0,
            "tn": 0,
            "fn": 0,
            "excluded_ground_truth": 0,
            "excluded_prediction": 0,
            "excluded_total": 0,
            "item": item,
            "config": resolved_cfg,
            "is_legacy": is_legacy,
        }

    row_details: list[dict] = []
    for er in results:
        trr = er.test_run_result
        tcr = trr.test_case_row
        expected_fields = getattr(er, "historical_expected_fields", None)
        if expected_fields is None:
            expected_fields = tcr.expected_output_fields or {}
        assessment = er.assessment or {}

        per_field: dict[str, dict] = {}
        for item in flagged:
            name = item["name"]
            s = stats[name]
            cfg = s["config"]
            col = item["expected_output_column"]

            raw_gt = expected_fields.get(col)
            gt = classify_binary_value(
                raw_gt,
                positive_values=cfg["positive_values"],
                negative_values=cfg["negative_values"],
                blank_policy=cfg["blank_policy"],
                case_sensitive=cfg["case_sensitive"],
            )

            pred_source = cfg["prediction_source"]
            if pred_source == "model_field_value":
                if trr.status != ResultStatus.SUCCESS or not isinstance(trr.response_parsed, dict):
                    raw_pred = None
                    pred = None
                else:
                    raw_pred = trr.response_parsed.get(name)
                    pred = classify_binary_value(
                        raw_pred,
                        positive_values=cfg["positive_values"],
                        negative_values=cfg["negative_values"],
                        blank_policy=cfg["blank_policy"],
                        case_sensitive=cfg["case_sensitive"],
                    )
            else:
                raw_pred = assessment.get(name)
                pred = raw_pred if isinstance(raw_pred, bool) else None

            if gt is None or pred is None:
                if gt is None:
                    s["excluded_ground_truth"] += 1
                if pred is None:
                    s["excluded_prediction"] += 1
                s["excluded_total"] += 1
                if gt is None and pred is None:
                    outcome = "Excluded (GT & Pred)"
                elif gt is None:
                    outcome = "Excluded (GT)"
                else:
                    outcome = "Excluded (Pred)"
            elif gt and pred:
                s["tp"] += 1
                outcome = "TP"
            elif gt and not pred:
                s["fn"] += 1
                outcome = "FN"
            elif not gt and pred:
                s["fp"] += 1
                outcome = "FP"
            else:
                s["tn"] += 1
                outcome = "TN"

            per_field[name] = {
                "raw_gt": raw_gt,
                "gt_class": "Positive" if gt is True else ("Negative" if gt is False else "Excluded"),
                "raw_pred": raw_pred,
                "pred_class": "Positive" if pred is True else ("Negative" if pred is False else "Excluded"),
                "outcome": outcome,
            }

        row_details.append({
            "row": tcr,
            "row_number": tcr.row_number,
            "status": trr.status,
            "eval_result": er,
            "test_run_result": trr,
            "expected_fields": expected_fields,
            "fields": per_field,
        })

    output = []
    for name, s in stats.items():
        tp, fp, tn, fn = s["tp"], s["fp"], s["tn"], s["fn"]
        classified_total = tp + fp + tn + fn
        excluded_total = s["excluded_total"]
        if classified_total == 0 and excluded_total == 0:
            continue

        sens = _ratio(tp, tp + fn)
        spec = _ratio(tn, tn + fp)
        ppv = _ratio(tp, tp + fp)
        npv = _ratio(tn, tn + fn)
        prevalence = _ratio(tp + fn, classified_total)

        sens_pct = _pct(tp, tp + fn)
        spec_pct = _pct(tn, tn + fp)
        ppv_pct = _pct(tp, tp + fp)
        npv_pct = _pct(tn, tn + fn)
        prev_pct = _pct(tp + fn, classified_total)

        plain_summary = {
            "sensitivity": (
                f"Caught {tp} of {tp + fn} actual positive cases ({sens_pct}%)"
                if (tp + fn) > 0
                else "No actual positive cases in classified rows"
            ),
            "specificity": (
                f"Correctly cleared {tn} of {tn + fp} actual negative cases ({spec_pct}%)"
                if (tn + fp) > 0
                else "No actual negative cases in classified rows"
            ),
            "ppv": (
                f"When the model predicted positive ({tp + fp} times), it was right {tp} times ({ppv_pct}%)"
                if (tp + fp) > 0
                else "Model never predicted positive"
            ),
            "npv": (
                f"When the model predicted negative ({tn + fn} times), it was right {tn} times ({npv_pct}%)"
                if (tn + fn) > 0
                else "Model never predicted negative"
            ),
        }

        output.append({
            "name": name,
            "expected_output_column": s["item"]["expected_output_column"],
            "prediction_source": s["config"]["prediction_source"],
            "sens_spec_config": s["config"],
            "is_legacy": s["is_legacy"],
            "tp": tp,
            "fp": fp,
            "tn": tn,
            "fn": fn,
            "total": classified_total,
            "classified_total": classified_total,
            "excluded_ground_truth": s["excluded_ground_truth"],
            "excluded_prediction": s["excluded_prediction"],
            "excluded_total": excluded_total,
            "sensitivity": sens,
            "specificity": spec,
            "ppv": ppv,
            "npv": npv,
            "prevalence": prevalence,
            "sensitivity_pct": sens_pct,
            "specificity_pct": spec_pct,
            "ppv_pct": ppv_pct,
            "npv_pct": npv_pct,
            "prevalence_pct": prev_pct,
            "plain_summary": plain_summary,
        })

    return (output if output else None), row_details


def compute_sens_spec(eval_run) -> list[dict] | None:
    """Compute sensitivity, specificity, PPV, NPV, prevalence, and exclusion counts."""
    summary, _ = compute_sens_spec_details(eval_run)
    return summary
