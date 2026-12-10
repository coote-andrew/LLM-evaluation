"""Evaluation views: configure, run, human review."""

from __future__ import annotations

import json

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import mark_safe
from django.views import View
from django.views.generic import DetailView, ListView

from core.access import (
    editable_projects,
    visible_evaluation_configs,
    visible_evaluation_runs,
    visible_model_configs,
    visible_test_runs,
)
from core.models import (
    AssessorType,
    EvalRunStatus,
    EvalType,
    EvaluationConfig,
    EvaluationResult,
    EvaluationRun,
    EvaluationShareLink,
    ModelConfig,
    RunStatus,
    TestRun,
    TestRunResult,
    default_share_link_expiry,
)
from core.services.diagnostic_metrics import (
    compute_sens_spec,
    compute_sens_spec_details,
    get_sens_spec_checks as _get_sens_spec_checks,
    validate_sens_spec_criteria,
)
from core.services.task_dispatch import dispatch_task
from core.tasks import (
    execute_ai_judge_eval,
    execute_field_match_eval,
    execute_keyword_eval,
    execute_python_eval,
)


TERMINAL_TEST_RUN_STATUSES = (
    RunStatus.COMPLETED,
    RunStatus.FAILED,
    RunStatus.CANCELLED,
)


def _validate_evaluation_definition(
    eval_type: str,
    scoring_criteria: dict,
    judge_model: ModelConfig | None,
) -> list[str]:
    """Return configuration errors that would otherwise produce incomplete scoring."""
    errors = []
    if eval_type == EvalType.FIELD_MATCH and any(
        field.get("match_type") == "llm_judge"
        for field in scoring_criteria.get("fields", [])
    ) and not judge_model:
        errors.append("Select a judge model for LLM-judged field-match fields.")
    if eval_type == EvalType.AI_JUDGE and not judge_model:
        errors.append("Select a judge model for an AI judge evaluation.")
    errors.extend(validate_sens_spec_criteria(eval_type, scoring_criteria))
    return errors


# ---------------------------------------------------------------------------
# Evaluation config
# ---------------------------------------------------------------------------

def _project_output_columns(test_case) -> list[str]:
    """Return deduplicated output_* columns across all versions (latest first) + label columns."""
    seen: set[str] = set()
    cols: list[str] = []
    for version in test_case.versions.prefetch_related("label_columns").order_by("-version_number"):
        for col in version.output_columns or []:
            if col and col not in seen:
                seen.add(col)
                cols.append(col)
        for col in version.label_columns.all().order_by("display_order", "name"):
            if col.name and col.name not in seen:
                seen.add(col.name)
                cols.append(col.name)
    return cols


class EvaluationConfigCreateView(LoginRequiredMixin, View):
    """Create an evaluation config for a test case."""

    template_name = "core/evaluationconfig_form.html"

    def _get_test_case(self, test_case_id):
        return get_object_or_404(editable_projects(self.request.user), pk=test_case_id)

    def _base_context(self, test_case, form_data=None, editing=None):
        output_columns = _project_output_columns(test_case)
        if form_data and not form_data.get("scoring_criteria_json"):
            form_data = form_data.copy()
            form_data["scoring_criteria_json"] = form_data.get(
                "scoring_criteria", "{}"
            )
        return {
            "test_case": test_case,
            "eval_types": EvalType.choices,
            "model_configs": visible_model_configs(self.request.user).filter(
                is_active=True
            ).order_by("name"),
            "form_data": form_data or {},
            "output_columns": output_columns,
            **({"editing": editing} if editing else {}),
        }

    def get(self, request, test_case_id):
        test_case = self._get_test_case(test_case_id)
        return render(request, self.template_name, self._base_context(test_case))

    def post(self, request, test_case_id):
        test_case = self._get_test_case(test_case_id)
        name = request.POST.get("name", "").strip()
        eval_type = request.POST.get("eval_type", "")
        raw_criteria = request.POST.get("scoring_criteria", "{}").strip()
        judge_prompt = request.POST.get("judge_prompt_template", "").strip()
        judge_model_id = request.POST.get("judge_model_config", "").strip()

        if not name:
            messages.error(request, "Name is required.")
            return render(request, self.template_name, self._base_context(test_case, request.POST))

        try:
            scoring_criteria = json.loads(raw_criteria) if raw_criteria else {}
        except json.JSONDecodeError as e:
            messages.error(request, f"Invalid JSON in scoring criteria: {e}")
            return render(request, self.template_name, self._base_context(test_case, request.POST))

        judge_model = None
        if judge_model_id:
            try:
                judge_model = visible_model_configs(request.user).get(pk=judge_model_id)
            except ModelConfig.DoesNotExist:
                messages.error(request, "The selected judge model is unavailable.")
                return render(request, self.template_name, self._base_context(test_case, request.POST))

        errors = _validate_evaluation_definition(eval_type, scoring_criteria, judge_model)
        if errors:
            for error in errors:
                messages.error(request, error)
            return render(request, self.template_name, self._base_context(test_case, request.POST))

        config = EvaluationConfig.objects.create(
            test_case=test_case,
            name=name,
            eval_type=eval_type,
            judge_prompt_template=judge_prompt,
            judge_model_config=judge_model,
            scoring_criteria=scoring_criteria,
            created_by=request.user,
        )
        messages.success(request, f"Evaluation config '{config.name}' created.")
        return redirect("core:testcase_detail", pk=test_case.pk)


class EvaluationConfigUpdateView(LoginRequiredMixin, View):
    """Edit an existing evaluation config."""

    template_name = "core/evaluationconfig_form.html"

    def _get_config(self, pk):
        return get_object_or_404(
            EvaluationConfig.objects.filter(
                test_case__in=editable_projects(self.request.user)
            ).select_related("test_case"),
            pk=pk,
        )

    def _base_context(self, config, form_data=None):
        output_columns = _project_output_columns(config.test_case)
        if form_data and not form_data.get("scoring_criteria_json"):
            form_data = form_data.copy()
            form_data["scoring_criteria_json"] = form_data.get(
                "scoring_criteria", "{}"
            )
        return {
            "test_case": config.test_case,
            "eval_types": EvalType.choices,
            "model_configs": visible_model_configs(self.request.user).filter(
                is_active=True
            ).order_by("name"),
            "editing": config,
            "output_columns": output_columns,
            "revision_history": EvaluationConfig.objects.filter(
                config_group=config.config_group,
            ).order_by("-version_number"),
            "form_data": form_data or {
                "name": config.name,
                "eval_type": config.eval_type,
                "judge_prompt_template": config.judge_prompt_template,
                "scoring_criteria_json": json.dumps(config.scoring_criteria),
                "judge_model_config": str(config.judge_model_config_id) if config.judge_model_config_id else "",
            },
        }

    def get(self, request, pk):
        config = self._get_config(pk)
        return render(request, self.template_name, self._base_context(config))

    def post(self, request, pk):
        config = self._get_config(pk)
        test_case = config.test_case
        name = request.POST.get("name", "").strip()
        eval_type = request.POST.get("eval_type", "")
        raw_criteria = request.POST.get("scoring_criteria", "{}").strip()
        judge_prompt = request.POST.get("judge_prompt_template", "").strip()
        judge_model_id = request.POST.get("judge_model_config", "").strip()

        if not name:
            messages.error(request, "Name is required.")
            return render(request, self.template_name, self._base_context(config, request.POST))

        try:
            scoring_criteria = json.loads(raw_criteria) if raw_criteria else {}
        except json.JSONDecodeError as e:
            messages.error(request, f"Invalid JSON in scoring criteria: {e}")
            return render(request, self.template_name, self._base_context(config, request.POST))

        judge_model = None
        if judge_model_id:
            try:
                judge_model = visible_model_configs(request.user).get(pk=judge_model_id)
            except ModelConfig.DoesNotExist:
                messages.error(request, "The selected judge model is unavailable.")
                return render(request, self.template_name, self._base_context(config, request.POST))

        errors = _validate_evaluation_definition(eval_type, scoring_criteria, judge_model)
        if errors:
            for error in errors:
                messages.error(request, error)
            return render(request, self.template_name, self._base_context(config, request.POST))

        with transaction.atomic():
            latest = EvaluationConfig.objects.select_for_update().get(
                config_group=config.config_group,
                is_current=True,
            )
            latest.is_current = False
            latest.save(update_fields=["is_current"])
            revision = EvaluationConfig.objects.create(
                config_group=latest.config_group,
                version_number=latest.version_number + 1,
                is_current=True,
                test_case=test_case,
                name=name,
                eval_type=eval_type,
                judge_prompt_template=judge_prompt,
                judge_model_config=judge_model,
                scoring_criteria=scoring_criteria,
                created_by=request.user,
            )
        messages.success(request, f"Created revision v{revision.version_number} of '{revision.name}'.")
        return redirect("core:evaluationconfig_edit", pk=revision.pk)


# ---------------------------------------------------------------------------
# Evaluation run: start + detail
# ---------------------------------------------------------------------------

class EvaluationRunCreateView(LoginRequiredMixin, View):
    """Start an evaluation run against a completed test run."""

    template_name = "core/evaluationrun_create.html"

    def _context(self, test_run, form_data=None, errors=None):
        configs = visible_evaluation_configs(self.request.user).filter(
            test_case=test_run.test_case_version.test_case
        ).select_related("judge_model_config")
        output_columns = test_run.test_case_version.output_columns or []
        return {
            "test_run": test_run,
            "configs": configs.filter(is_current=True),
            "archived_configs": configs.filter(is_current=False),
            "eval_types": EvalType.choices,
            "model_configs": visible_model_configs(self.request.user).filter(
                is_active=True
            ).order_by("name"),
            "output_columns": output_columns,
            "form_data": form_data or {},
            "errors": errors or [],
        }

    def get(self, request, test_run_id):
        test_run = get_object_or_404(visible_test_runs(request.user), pk=test_run_id)
        if test_run.status not in TERMINAL_TEST_RUN_STATUSES:
            messages.error(request, "Evaluation is available when the test run completes, fails, or is cancelled.")
            return redirect("core:testrun_detail", pk=test_run.pk)
        return render(request, self.template_name, self._context(test_run))

    def post(self, request, test_run_id):
        test_run = get_object_or_404(visible_test_runs(request.user), pk=test_run_id)
        if test_run.status not in TERMINAL_TEST_RUN_STATUSES:
            messages.error(request, "Evaluation is available when the test run completes, fails, or is cancelled.")
            return redirect("core:testrun_detail", pk=test_run.pk)
        action = request.POST.get("action", "start")

        # --- create a new config inline, then continue ---
        if action == "create_config":
            get_object_or_404(
                editable_projects(request.user),
                pk=test_run.test_case_version.test_case_id,
            )
            name = request.POST.get("new_config_name", "").strip()
            eval_type = request.POST.get("new_eval_type", "")
            raw_criteria = request.POST.get("new_scoring_criteria", "{}").strip()
            errors = []
            if not name:
                errors.append("Config name is required.")
            try:
                criteria = json.loads(raw_criteria) if raw_criteria else {}
            except json.JSONDecodeError as e:
                errors.append(f"Invalid JSON: {e}")
                criteria = {}
            if errors:
                return render(request, self.template_name,
                              self._context(test_run, request.POST, errors))
            judge_model_id = request.POST.get("new_judge_model", "").strip()
            judge_model = None
            if judge_model_id:
                try:
                    judge_model = visible_model_configs(request.user).get(pk=judge_model_id)
                except ModelConfig.DoesNotExist:
                    errors.append("The selected judge model is unavailable.")
            errors.extend(_validate_evaluation_definition(eval_type, criteria, judge_model))
            if errors:
                return render(request, self.template_name,
                              self._context(test_run, request.POST, errors))
            EvaluationConfig.objects.create(
                test_case=test_run.test_case_version.test_case,
                name=name,
                eval_type=eval_type,
                judge_prompt_template=request.POST.get("new_judge_prompt", "").strip(),
                judge_model_config=judge_model,
                scoring_criteria=criteria,
                created_by=request.user,
            )
            messages.success(request, f"Config '{name}' created.")
            return redirect(request.path)

        # --- start the evaluation run ---
        config_id = request.POST.get("evaluation_config")
        is_gold = request.POST.get("is_gold_standard") == "on"

        if not config_id:
            ctx = self._context(test_run)
            ctx["errors"] = ["Please select an evaluation config."]
            return render(request, self.template_name, ctx)

        config = get_object_or_404(
            visible_evaluation_configs(request.user),
            pk=config_id,
            test_case=test_run.test_case_version.test_case,
        )

        errors = _validate_evaluation_definition(
            config.eval_type,
            config.scoring_criteria or {},
            config.judge_model_config,
        )
        if errors:
            return render(request, self.template_name, self._context(test_run, errors=errors))

        eval_run = EvaluationRun.objects.create(
            evaluation_config=config,
            test_run=test_run,
            is_gold_standard=is_gold,
            created_by=request.user,
        )

        if config.eval_type == EvalType.KEYWORD_MATCH:
            dispatch_task(execute_keyword_eval, eval_run.pk)
            messages.success(request, "Keyword evaluation started.")
            return redirect("core:evaluationrun_detail", pk=eval_run.pk)

        if config.eval_type == EvalType.HUMAN:
            return redirect("core:human_review", eval_run_id=eval_run.pk)

        if config.eval_type == EvalType.AI_JUDGE:
            dispatch_task(execute_ai_judge_eval, eval_run.pk)
            messages.success(request, "AI judge evaluation started.")
            return redirect("core:evaluationrun_detail", pk=eval_run.pk)

        if config.eval_type == EvalType.FIELD_MATCH:
            dispatch_task(execute_field_match_eval, eval_run.pk)
            messages.success(request, "Field match evaluation started.")
            return redirect("core:evaluationrun_detail", pk=eval_run.pk)

        if config.eval_type == EvalType.PYTHON_EVAL:
            dispatch_task(execute_python_eval, eval_run.pk)
            messages.success(request, "Python script evaluation started.")
            return redirect("core:evaluationrun_detail", pk=eval_run.pk)

        messages.warning(request, "Unknown evaluation type.")
        return redirect("core:evaluationrun_detail", pk=eval_run.pk)


class EvaluationRunListView(LoginRequiredMixin, ListView):
    """List all evaluation runs."""

    model = EvaluationRun
    template_name = "core/evaluationrun_list.html"
    context_object_name = "eval_runs"
    paginate_by = 30

    def get_queryset(self):
        return visible_evaluation_runs(self.request.user).select_related(
            "evaluation_config__test_case",
            "test_run__model_config",
        ).prefetch_related("results").order_by("-created_at")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["eval_runs_with_accuracy"] = [
            (er, compute_accuracy(er)) for er in ctx["eval_runs"]
        ]
        return ctx


def describe_config(config) -> list[str]:
    """
    Return a list of plain-English sentences describing what an evaluation
    config checks, suitable for display at the top of an eval run page.
    """
    criteria = config.scoring_criteria or {}
    lines = []

    if config.eval_type == EvalType.KEYWORD_MATCH:
        for check in criteria.get("checks", []):
            name = check.get("name", "unnamed")
            ctype = check.get("type", "")
            phrase = check.get("phrase") or check.get("expected_value", "")
            path = check.get("json_path", "")
            case = "case-sensitive" if check.get("case_sensitive") else "case-insensitive"
            ss_col = check.get("expected_output_column", "")
            ss_badge = (
                f' <span style="font-size:0.7rem; background:rgba(124,196,255,0.15); '
                f'color:var(--accent); border-radius:3px; padding:0.1rem 0.35rem; '
                f'margin-left:0.3rem;">sens/spec ← {ss_col}</span>'
                if check.get("sens_spec") and ss_col else ""
            )
            if ctype == "contains_phrase":
                lines.append(f'<strong>{name}</strong>: response contains "{phrase}" ({case}){ss_badge}')
            elif ctype == "json_key_contains":
                lines.append(f'<strong>{name}</strong>: JSON field <code>{path}</code> contains "{phrase}" ({case}){ss_badge}')
            elif ctype == "json_key_equals":
                lines.append(f'<strong>{name}</strong>: JSON field <code>{path}</code> equals "{phrase}" ({case}){ss_badge}')
            else:
                lines.append(f'<strong>{name}</strong>: {ctype}{ss_badge}')

    elif config.eval_type == EvalType.HUMAN:
        for field in criteria.get("review_fields", []):
            label = field.get("label") or field.get("name", "unnamed")
            ftype = field.get("type", "text")
            ss_col = field.get("expected_output_column", "")
            ss_badge = (
                f' <span style="font-size:0.7rem; background:rgba(124,196,255,0.15); '
                f'color:var(--accent); border-radius:3px; padding:0.1rem 0.35rem; '
                f'margin-left:0.3rem;">sens/spec ← {ss_col}</span>'
                if field.get("sens_spec") and ss_col else ""
            )
            if ftype == "boolean":
                lines.append(f'<strong>{label}</strong> — yes / no{ss_badge}')
            elif ftype == "integer":
                lo, hi = field.get("min", 0), field.get("max", 10)
                lines.append(f'<strong>{label}</strong> — integer {lo}–{hi}{ss_badge}')
            else:
                lines.append(f'<strong>{label}</strong> — free text{ss_badge}')

    elif config.eval_type == EvalType.AI_JUDGE:
        for field in criteria.get("output_fields", []):
            label = field.get("label") or field.get("name", "unnamed")
            ftype = field.get("type", "text")
            ss_col = field.get("expected_output_column", "")
            ss_badge = (
                f' <span style="font-size:0.7rem; background:rgba(124,196,255,0.15); '
                f'color:var(--accent); border-radius:3px; padding:0.1rem 0.35rem; '
                f'margin-left:0.3rem;">sens/spec ← {ss_col}</span>'
                if field.get("sens_spec") and ss_col else ""
            )
            if ftype == "boolean":
                lines.append(f'<strong>{label}</strong> — boolean (used for accuracy){ss_badge}')
            elif ftype == "integer":
                lo, hi = field.get("min", 0), field.get("max", 10)
                lines.append(f'<strong>{label}</strong> — integer {lo}–{hi}{ss_badge}')
            else:
                lines.append(f'<strong>{label}</strong> — free text{ss_badge}')

    elif config.eval_type == EvalType.FIELD_MATCH:
        cs = criteria.get("case_sensitive", False)
        cs_label = "case-sensitive" if cs else "case-insensitive"
        for field in criteria.get("fields", []):
            name = field.get("name", "unnamed")
            match_type = field.get("match_type", "exact")
            ss_col = field.get("expected_output_column", "")
            ss_badge = (
                f' <span style="font-size:0.7rem; background:rgba(124,196,255,0.15); '
                f'color:var(--accent); border-radius:3px; padding:0.1rem 0.35rem; '
                f'margin-left:0.3rem;">sens/spec ← {ss_col}</span>'
                if field.get("sens_spec") and ss_col else ""
            )
            if match_type == "exact":
                lines.append(f'<strong>{name}</strong>: exact match ({cs_label}){ss_badge}')
            else:
                lines.append(f'<strong>{name}</strong>: LLM-judged match{ss_badge}')

    elif config.eval_type == EvalType.PYTHON_EVAL:
        output_fields = criteria.get("output_fields", [])
        if output_fields:
            for field in output_fields:
                name = field.get("name", "unnamed")
                ftype = field.get("type", "text")
                ss_col = field.get("expected_output_column", "")
                ss_badge = (
                    f' <span style="font-size:0.7rem; background:rgba(124,196,255,0.15); '
                    f'color:var(--accent); border-radius:3px; padding:0.1rem 0.35rem; '
                    f'margin-left:0.3rem;">sens/spec ← {ss_col}</span>'
                    if ftype == "boolean" and field.get("sens_spec") and ss_col else ""
                )
                if ftype == "boolean":
                    lines.append(f'<strong>{name}</strong> — boolean (used for accuracy){ss_badge}')
                elif ftype == "integer":
                    lo, hi = field.get("min", 0), field.get("max", 10)
                    lines.append(f'<strong>{name}</strong> — integer {lo}–{hi}')
                else:
                    lines.append(f'<strong>{name}</strong> — free text')
        else:
            lines.append('Custom Python script — output fields inferred from <code>result</code> dict')

    return [mark_safe(line) for line in lines]


def _ground_truth_positive(value) -> bool | None:
    """
    Interpret an expected_output_fields value as a boolean ground truth.

    Returns True (positive), False (negative), or None if the value is
    ambiguous / cannot be interpreted.

    Handles:
      - Python bool: True / False
      - Numbers: 0 → False (negative); any non-zero number → True (positive)
        e.g. 1, 2, 0.5, -1 are all positive; only 0 / 0.0 is negative
      - Strings: 'true','yes','1','positive','present' → True
                 'false','no','0','negative','absent','' → False
      - None / empty → False (absent = negative)
      - Any other non-empty string → True (value present = positive)
        e.g. 'diabetes', 'E11.9', '2' are all positive
    """
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("true", "yes", "1", "positive", "present"):
        return True
    if s in ("false", "no", "0", "negative", "absent", ""):
        return False
    # Non-empty string that doesn't match a negative keyword → positive
    return True


def compute_accuracy(eval_run) -> dict | None:
    """
    Return accuracy stats for a completed evaluation run.

    A row is counted as "correct" if every boolean field in its assessment is True.
    Returns None if there are no results or no boolean fields.
    """
    results = list(eval_run.results.all())
    if not results:
        return None

    if eval_run.evaluation_config.eval_type == EvalType.FIELD_MATCH:
        field_names = [
            field["name"]
            for field in eval_run.evaluation_config.scoring_criteria.get("fields", [])
            if field.get("name")
        ]
        if not field_names:
            return None

        field_totals = {name: 0.0 for name in field_names}
        row_scores = []
        perfect_rows = 0
        for result in results:
            assessment = result.assessment or {}
            scores = []
            for name in field_names:
                value = assessment.get(name)
                if value is True:
                    score = 1.0
                elif value is False or value is None:
                    score = 0.0
                elif isinstance(value, (int, float)):
                    score = max(0.0, min(1.0, float(value)))
                else:
                    score = 0.0
                field_totals[name] += score
                scores.append(score)
            row_score = sum(scores) / len(scores)
            row_scores.append(row_score)
            if row_score == 1.0:
                perfect_rows += 1

        total = len(results)
        return {
            "correct": perfect_rows,
            "total": total,
            "pct": round(sum(row_scores) / total * 100, 1),
            "is_partial_score": True,
            "per_field": [
                {
                    "name": name,
                    "correct": sum(
                        1
                        for result in results
                        if result.assessment.get(name) is True
                        or result.assessment.get(name) == 1.0
                    ),
                    "pct": round(field_totals[name] / total * 100, 1),
                }
                for name in field_names
            ],
        }

    bool_fields = [
        f["name"]
        for f in eval_run.evaluation_config.scoring_criteria.get("review_fields", [])
        + eval_run.evaluation_config.scoring_criteria.get("checks", [])
        + eval_run.evaluation_config.scoring_criteria.get("output_fields", [])
        if f.get("type") == "boolean"
    ]
    # For keyword_match the checks themselves are boolean-valued in the assessment
    if eval_run.evaluation_config.eval_type == EvalType.KEYWORD_MATCH:
        # All keys in assessment are boolean check results
        sample = results[0].assessment if results else {}
        bool_fields = [k for k, v in sample.items() if isinstance(v, bool)]
    # For python_eval: use declared output_fields of type boolean; if none declared,
    # infer from the first result's assessment
    elif eval_run.evaluation_config.eval_type == EvalType.PYTHON_EVAL:
        declared = [
            f["name"]
            for f in eval_run.evaluation_config.scoring_criteria.get("output_fields", [])
            if f.get("type") == "boolean"
        ]
        if declared:
            bool_fields = declared
        else:
            sample = results[0].assessment if results else {}
            bool_fields = [k for k, v in sample.items() if isinstance(v, bool)]

    if not bool_fields:
        return None

    total = len(results)
    correct = 0
    field_stats: dict[str, int] = {f: 0 for f in bool_fields}

    for r in results:
        assessment = r.assessment or {}
        row_correct = all(assessment.get(f) is True for f in bool_fields)
        if row_correct:
            correct += 1
        for f in bool_fields:
            if assessment.get(f) is True:
                field_stats[f] += 1

    pct = round(correct / total * 100, 1) if total else 0
    return {
        "correct": correct,
        "total": total,
        "pct": pct,
        "per_field": [
            {"name": f, "correct": field_stats[f],
             "pct": round(field_stats[f] / total * 100, 1) if total else 0}
            for f in bool_fields
        ],
    }


class EvaluationRunDetailView(LoginRequiredMixin, DetailView):
    """Show results of a completed evaluation run."""

    model = EvaluationRun
    template_name = "core/evaluationrun_detail.html"
    context_object_name = "eval_run"

    def get_queryset(self):
        return visible_evaluation_runs(self.request.user).select_related(
            "evaluation_config",
            "test_run__test_case_version__test_case",
            "test_run__prompt_template",
            "test_run__model_config",
        )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["accuracy"] = compute_accuracy(self.object)
        ctx["sens_spec"] = compute_sens_spec(self.object)
        ctx["config_description"] = describe_config(self.object.evaluation_config)
        version = self.object.test_run.test_case_version
        ctx["output_columns"] = version.output_columns or []

        try:
            page_size = int(self.request.GET.get("page_size", 50))
        except (TypeError, ValueError):
            page_size = 50
        page_size = min(max(page_size, 10), 100)

        results_qs = (
            self.object.results
            .select_related("test_run_result__test_case_row")
            .order_by("test_run_result__test_case_row__row_number")
        )
        paginator = Paginator(results_qs, page_size)
        page_obj = paginator.get_page(self.request.GET.get("page", 1))
        id_column = version.id_column
        page_results = list(page_obj.object_list)
        for er in page_results:
            er.display_id = er.test_run_result.test_case_row.get_display_id(id_column)

        from core.services.row_history import attach_historical_to_eval_results

        ctx["edited_after_eval_count"] = attach_historical_to_eval_results(
            page_results, eval_run_timestamp=self.object.created_at
        )

        ctx["page_obj"] = page_obj
        ctx["page_results"] = page_results
        ctx["id_column"] = id_column
        ctx["is_paginated"] = paginator.num_pages > 1
        ctx["page_size"] = page_size

        active_share_link = (
            self.object.share_links.filter(
                revoked_at__isnull=True,
                expires_at__gt=timezone.now(),
            )
            .order_by("-created_at")
            .first()
        )
        ctx["active_share_link"] = active_share_link
        ctx["share_link_url"] = (
            self.request.build_absolute_uri(
                reverse(
                    "core:evaluationrun_shared_detail",
                    kwargs={"token": active_share_link.token},
                )
            )
            if active_share_link
            else None
        )
        return ctx


class EvaluationShareLinkCreateView(LoginRequiredMixin, View):
    """Generate (or return active) time-limited de-identified share link for an evaluation."""

    def post(self, request, pk):
        eval_run = get_object_or_404(visible_evaluation_runs(request.user), pk=pk)
        now = timezone.now()
        regenerate = request.POST.get("regenerate") == "1"

        active_qs = eval_run.share_links.filter(
            revoked_at__isnull=True,
            expires_at__gt=now,
        )
        if regenerate:
            active_qs.update(revoked_at=now)
            share_link = EvaluationShareLink.objects.create(
                evaluation_run=eval_run,
                created_by=request.user,
                expires_at=default_share_link_expiry(),
            )
            messages.success(
                request,
                f"New de-identified share link generated (expires {share_link.expires_at:%d %b %Y}).",
            )
        else:
            share_link = active_qs.order_by("-created_at").first()
            if share_link is None:
                share_link = EvaluationShareLink.objects.create(
                    evaluation_run=eval_run,
                    created_by=request.user,
                    expires_at=default_share_link_expiry(),
                )
                messages.success(
                    request,
                    f"De-identified share link created (expires {share_link.expires_at:%d %b %Y}).",
                )
        return redirect("core:evaluationrun_detail", pk=eval_run.pk)


class EvaluationShareLinkRevokeView(LoginRequiredMixin, View):
    """Revoke all active de-identified share links for an evaluation."""

    def post(self, request, pk):
        eval_run = get_object_or_404(visible_evaluation_runs(request.user), pk=pk)
        now = timezone.now()
        revoked_count = eval_run.share_links.filter(
            revoked_at__isnull=True,
            expires_at__gt=now,
        ).update(revoked_at=now)
        if revoked_count:
            messages.success(request, "De-identified share link revoked.")
        else:
            messages.info(request, "No active share link to revoke.")
        return redirect("core:evaluationrun_detail", pk=eval_run.pk)


class SharedEvaluationDetailView(View):
    """Unauthenticated, de-identified evaluation summary accessible via an active share token."""

    def get(self, request, token):
        share_link = (
            EvaluationShareLink.objects.select_related(
                "evaluation_run__evaluation_config",
                "evaluation_run__test_run__prompt_template",
                "evaluation_run__test_run__model_config",
                "evaluation_run__test_run__test_case_version",
            )
            .filter(token=token)
            .first()
        )
        if share_link is None:
            response = render(
                request,
                "core/evaluationrun_shared_unavailable.html",
                {"reason": "not_found"},
                status=404,
            )
            response["X-Robots-Tag"] = "noindex, nofollow"
            response["Cache-Control"] = "no-store"
            return response

        if share_link.is_revoked:
            response = render(
                request,
                "core/evaluationrun_shared_unavailable.html",
                {"reason": "revoked"},
                status=410,
            )
            response["X-Robots-Tag"] = "noindex, nofollow"
            response["Cache-Control"] = "no-store"
            return response

        if share_link.is_expired:
            response = render(
                request,
                "core/evaluationrun_shared_unavailable.html",
                {"reason": "expired", "expired_at": share_link.expires_at},
                status=410,
            )
            response["X-Robots-Tag"] = "noindex, nofollow"
            response["Cache-Control"] = "no-store"
            return response

        eval_run = share_link.evaluation_run
        test_run = eval_run.test_run
        prompt_template = test_run.prompt_template
        version = test_run.test_case_version

        input_columns = list(version.input_columns or [])
        output_columns = list(version.output_columns or [])
        file_columns = list(version.file_columns or [])
        label_columns = list(
            version.label_columns.order_by("display_order", "name").values_list(
                "name", flat=True
            )
        )
        known_cols = set(input_columns) | set(output_columns) | set(file_columns) | set(label_columns)
        other_columns = [c for c in (version.column_names or []) if c not in known_cols]

        is_print_mode = request.GET.get("print", "").strip().lower() in ("1", "true", "yes")

        response = render(
            request,
            "core/evaluationrun_shared_detail.html",
            {
                "share_link": share_link,
                "eval_run": eval_run,
                "accuracy": compute_accuracy(eval_run),
                "sens_spec": compute_sens_spec(eval_run),
                "results_count": eval_run.results.count(),
                "prompt_template": prompt_template,
                "prompt_text": test_run.prompt_snapshot or prompt_template.template_text,
                "judge_prompt_text": eval_run.evaluation_config.judge_prompt_template,
                "model_name": test_run.model_config.name,
                "input_columns": input_columns,
                "output_columns": output_columns,
                "file_columns": file_columns,
                "label_columns": label_columns,
                "other_columns": other_columns,
                "has_columns": bool(
                    input_columns
                    or output_columns
                    or file_columns
                    or label_columns
                    or other_columns
                ),
                "is_print_mode": is_print_mode,
            },
        )
        response["X-Robots-Tag"] = "noindex, nofollow"
        response["Cache-Control"] = "no-store"
        return response


class EvaluationSensSpecBucketView(LoginRequiredMixin, View):
    """HTMX partial: modal listing rows in a confusion matrix bucket (TP/FP/FN/TN/EXCLUDED)."""

    BUCKET_META = {
        "TP": ("True Positives (TP)", "rgba(63,185,80,0.16)", "#3fb950"),
        "FP": ("False Positives (FP — False Alarms)", "rgba(248,81,73,0.16)", "#f85149"),
        "FN": ("False Negatives (FN — Missed)", "rgba(227,179,65,0.18)", "#e3b341"),
        "TN": ("True Negatives (TN)", "rgba(63,185,80,0.12)", "#3fb950"),
        "EXCLUDED": ("Excluded Rows", "rgba(227,179,65,0.16)", "#e3b341"),
    }
    MAX_ROWS = 200

    def get(self, request, pk):
        eval_run = get_object_or_404(
            visible_evaluation_runs(request.user).select_related(
                "evaluation_config",
                "test_run__test_case_version__test_case",
            ),
            pk=pk,
        )
        field_name = (request.GET.get("field") or "").strip()
        bucket = (request.GET.get("bucket") or "").strip().upper()
        if bucket not in self.BUCKET_META:
            bucket = "FN"

        summary, row_details = compute_sens_spec_details(eval_run)
        expected_column = ""
        if summary:
            for item in summary:
                if item["name"] == field_name:
                    expected_column = item["expected_output_column"]
                    break
            if not field_name and summary:
                field_name = summary[0]["name"]
                expected_column = summary[0]["expected_output_column"]

        version = eval_run.test_run.test_case_version
        id_column = (version.id_column or version.test_case.default_id_column or "").strip()
        input_cols = list(version.input_columns or [])
        output_cols = list(version.output_columns or [])

        matching = []
        for item in row_details:
            finfo = item["fields"].get(field_name)
            if not finfo:
                continue
            outcome = finfo["outcome"]
            is_match = (
                outcome.startswith("Excluded")
                if bucket == "EXCLUDED"
                else outcome == bucket
            )
            if not is_match:
                continue

            row_obj = item["row"]
            trr = item["test_run_result"]
            er = item["eval_result"]
            in_fields = row_obj.input_fields or {}
            exp_fields = item["expected_fields"] or {}

            ordered_inputs = [
                (col, in_fields.get(col, ""))
                for col in (input_cols or list(in_fields.keys()))
            ]
            ordered_expected = [
                (col, exp_fields.get(col, ""))
                for col in (output_cols or list(exp_fields.keys()))
            ]

            raw_gt = finfo["raw_gt"]
            raw_pred = finfo["raw_pred"]
            matching.append({
                "row_number": item["row_number"],
                "row_id": row_obj.get_display_id(id_column) if id_column else "",
                "eval_result_pk": er.pk,
                "status": item["status"],
                "outcome": outcome,
                "raw_gt_display": "(blank)" if raw_gt is None or str(raw_gt).strip() == "" else str(raw_gt),
                "raw_pred_display": "(blank)" if raw_pred is None or str(raw_pred).strip() == "" else str(raw_pred),
                "input_items": ordered_inputs,
                "expected_items": ordered_expected,
                "raw_response": trr.raw_response or "",
                "error_message": trr.error_message or "",
            })

        truncated = len(matching) > self.MAX_ROWS
        bucket_label, bucket_bg, bucket_color = self.BUCKET_META[bucket]
        return render(
            request,
            "core/_sens_spec_bucket_modal.html",
            {
                "eval_run": eval_run,
                "version": version,
                "field_name": field_name,
                "expected_column": expected_column,
                "bucket": bucket,
                "bucket_label": bucket_label,
                "bucket_bg": bucket_bg,
                "bucket_color": bucket_color,
                "matching_rows": matching[: self.MAX_ROWS],
                "truncated": truncated,
                "max_rows": self.MAX_ROWS,
            },
        )


class EvaluationResultInspectView(LoginRequiredMixin, View):
    """HTMX partial: side-by-side modal for an evaluation result row."""

    def get(self, request, eval_pk, eval_result_pk):
        eval_run = get_object_or_404(
            visible_evaluation_runs(request.user).select_related(
                "evaluation_config",
                "test_run__test_case_version__test_case",
                "test_run__prompt_template",
                "test_run__model_config",
            ),
            pk=eval_pk,
        )
        eval_result = get_object_or_404(
            EvaluationResult.objects.select_related("test_run_result__test_case_row"),
            pk=eval_result_pk,
            evaluation_run=eval_run,
        )
        result = eval_result.test_run_result
        row = result.test_case_row
        id_column = eval_run.test_run.test_case_version.id_column
        display_id = row.get_display_id(id_column)

        prev_er = (
            EvaluationResult.objects.filter(
                evaluation_run=eval_run,
                test_run_result__test_case_row__row_number__lt=row.row_number,
            )
            .order_by("-test_run_result__test_case_row__row_number")
            .values_list("pk", flat=True)
            .first()
        )
        next_er = (
            EvaluationResult.objects.filter(
                evaluation_run=eval_run,
                test_run_result__test_case_row__row_number__gt=row.row_number,
            )
            .order_by("test_run_result__test_case_row__row_number")
            .values_list("pk", flat=True)
            .first()
        )

        return render(request, "core/_row_inspector_modal.html", {
            "mode": "evaluation",
            "eval_run": eval_run,
            "eval_result": eval_result,
            "test_run": eval_run.test_run,
            "result": result,
            "row": row,
            "id_column": id_column,
            "display_id": display_id,
            "prev_url": (
                reverse(
                    "core:evaluationrun_result_inspect",
                    kwargs={"eval_pk": eval_run.pk, "eval_result_pk": prev_er},
                )
                if prev_er
                else None
            ),
            "next_url": (
                reverse(
                    "core:evaluationrun_result_inspect",
                    kwargs={"eval_pk": eval_run.pk, "eval_result_pk": next_er},
                )
                if next_er
                else None
            ),
        })


class EvaluationConfigDeleteView(LoginRequiredMixin, View):
    """Delete an unused configuration revision and promote its predecessor."""

    def post(self, request, pk):
        config = get_object_or_404(
            EvaluationConfig.objects.filter(
                test_case__in=editable_projects(request.user)
            ).select_related("test_case"),
            pk=pk,
        )
        with transaction.atomic():
            config = EvaluationConfig.objects.select_for_update().get(pk=config.pk)
            test_case_pk = config.test_case_id
            name = config.name
            if config.evaluation_runs.exists():
                messages.error(
                    request,
                    f"Evaluation config '{name}' v{config.version_number} is retained because evaluation runs use it.",
                )
                return redirect("core:testcase_detail", pk=test_case_pk)

            predecessor = None
            if config.is_current:
                predecessor = (
                    EvaluationConfig.objects.select_for_update()
                    .filter(
                        config_group=config.config_group,
                        version_number__lt=config.version_number,
                    )
                    .order_by("-version_number")
                    .first()
                )
            config.delete()
            if predecessor:
                predecessor.is_current = True
                predecessor.save(update_fields=["is_current"])

        messages.success(request, f"Evaluation config '{name}' deleted.")
        return redirect("core:testcase_detail", pk=test_case_pk)

    def get(self, request, pk):
        config = get_object_or_404(
            EvaluationConfig.objects.filter(
                test_case__in=editable_projects(request.user)
            ).select_related("test_case"),
            pk=pk,
        )
        return redirect("core:testcase_detail", pk=config.test_case_id)


class EvaluationRunDeleteView(LoginRequiredMixin, View):
    """Delete an evaluation run and all its results."""

    def post(self, request, pk):
        eval_run = get_object_or_404(
            EvaluationRun.objects.filter(
                test_run__test_case_version__test_case__in=editable_projects(request.user)
            ).select_related("evaluation_config"),
            pk=pk,
        )
        test_run_pk = eval_run.test_run_id
        name = eval_run.evaluation_config.name
        eval_run.delete()
        messages.success(request, f"Evaluation '{name}' deleted.")
        return redirect("core:testrun_detail", pk=test_run_pk)

    def get(self, request, pk):
        return redirect(
            "core:testrun_detail",
            pk=get_object_or_404(
                EvaluationRun.objects.filter(
                    test_run__test_case_version__test_case__in=editable_projects(request.user)
                ),
                pk=pk,
            ).test_run_id,
        )


# ---------------------------------------------------------------------------
# Human review
# ---------------------------------------------------------------------------

class HumanReviewView(LoginRequiredMixin, View):
    """Step through rows one at a time for human review."""

    template_name = "core/human_review.html"

    def _get_eval_run(self, eval_run_id):
        return get_object_or_404(
            visible_evaluation_runs(self.request.user).select_related(
                "evaluation_config",
                "test_run__test_case_version__test_case",
            ),
            pk=eval_run_id,
        )

    def get(self, request, eval_run_id):
        eval_run = self._get_eval_run(eval_run_id)
        row_number = int(request.GET.get("row", 1))

        results = list(
            TestRunResult.objects.filter(test_run=eval_run.test_run)
            .select_related("test_case_row")
            .order_by("test_case_row__row_number")
        )

        if not results:
            messages.warning(request, "This test run has no results to review.")
            return redirect("core:evaluationrun_detail", pk=eval_run.pk)

        total = len(results)
        idx = max(0, min(row_number - 1, total - 1))
        current_result = results[idx]

        existing = EvaluationResult.objects.filter(
            evaluation_run=eval_run,
            test_run_result=current_result,
        ).first()

        raw_review_fields = eval_run.evaluation_config.scoring_criteria.get("review_fields", [
            {"name": "correct", "type": "boolean", "label": "Is the output correct?"},
            {"name": "notes", "type": "text", "label": "Reviewer notes"},
        ])

        existing_assessment = existing.assessment if existing else {}
        # Attach the saved value to each field dict so templates don't need dict lookups
        review_fields = []
        for f in raw_review_fields:
            field = dict(f)
            field["saved_value"] = existing_assessment.get(field["name"], "")
            review_fields.append(field)

        reviewed_ids = set(
            EvaluationResult.objects.filter(evaluation_run=eval_run)
            .values_list("test_run_result_id", flat=True)
        )

        id_column = eval_run.test_run.test_case_version.id_column
        current_display_id = current_result.test_case_row.get_display_id(id_column)

        return render(request, self.template_name, {
            "eval_run": eval_run,
            "current_result": current_result,
            "id_column": id_column,
            "current_display_id": current_display_id,
            "existing_notes": existing.notes if existing else "",
            "review_fields": review_fields,
            "row_number": idx + 1,
            "total": total,
            "prev_row": idx if idx > 0 else None,
            "next_row": idx + 2 if idx < total - 1 else None,
            "reviewed_count": len(reviewed_ids),
            "is_reviewed": current_result.pk in reviewed_ids,
        })

    def post(self, request, eval_run_id):
        eval_run = self._get_eval_run(eval_run_id)
        result_id = request.POST.get("result_id")
        current_result = get_object_or_404(TestRunResult, pk=result_id, test_run=eval_run.test_run)
        row_number = int(request.POST.get("row_number", 1))

        review_fields = eval_run.evaluation_config.scoring_criteria.get("review_fields", [
            {"name": "correct", "type": "boolean", "label": "Is the output correct?"},
            {"name": "notes", "type": "text", "label": "Reviewer notes"},
        ])

        assessment = {}
        for field in review_fields:
            fname = field["name"]
            ftype = field.get("type", "text")
            if ftype == "boolean":
                assessment[fname] = request.POST.get(fname) == "true"
            elif ftype == "integer":
                try:
                    assessment[fname] = int(request.POST.get(fname, 0))
                except ValueError:
                    assessment[fname] = None
            else:
                assessment[fname] = request.POST.get(fname, "")

        notes = request.POST.get("notes", "")

        EvaluationResult.objects.update_or_create(
            evaluation_run=eval_run,
            test_run_result=current_result,
            defaults={
                "assessor_type": AssessorType.HUMAN,
                "assessor_id": str(request.user),
                "assessment": assessment,
                "notes": notes,
            },
        )

        total = TestRunResult.objects.filter(test_run=eval_run.test_run).count()
        reviewed = EvaluationResult.objects.filter(evaluation_run=eval_run).count()

        if reviewed >= total:
            eval_run.status = EvalRunStatus.COMPLETED
            eval_run.completed_at = timezone.now()
            eval_run.save(update_fields=["status", "completed_at"])

        next_row = int(request.POST.get("next_row") or 0)
        if next_row:
            return redirect(f"{reverse('core:human_review', args=[eval_run.pk])}?row={next_row}")
        return redirect("core:evaluationrun_detail", pk=eval_run.pk)
