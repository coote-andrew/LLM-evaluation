"""Multi-pair Experiment (batch prompt x model) views and side-by-side comparison."""

from __future__ import annotations

from collections import OrderedDict

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Avg, Count
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View
from django.views.generic import ListView

from core.access import (
    editable_experiments,
    editable_projects,
    visible_evaluation_configs,
    visible_experiments,
    visible_model_configs,
    visible_projects,
    visible_prompt_templates,
    visible_test_runs,
)
from core.models import (
    EvalType,
    EvaluationConfig,
    EvaluationResult,
    EvaluationRun,
    Experiment,
    ModelConfig,
    PromptTemplate,
    RunStatus,
    SegmentSelectionMode,
    TestCaseRow,
    TestCaseVersion,
    TestRun,
    TestRunResult,
    TestRunSegment,
)
from core.services.costing import format_aud
from core.services.diagnostic_metrics import compute_sens_spec
from core.services.excel_export import XLSX_CONTENT_TYPE, build_experiment_comparison_xlsx
from core.services.llm_client import validate_attachments
from core.services.row_selector import RowSelectionError, parse_row_spec
from core.services.task_dispatch import dispatch_task, dispatch_task_chain
from core.tasks import (
    execute_ai_judge_eval,
    execute_field_match_eval,
    execute_keyword_eval,
    execute_python_eval,
    execute_test_run,
)
from core.views.evaluations import _validate_evaluation_definition, compute_accuracy

MAX_EXPERIMENT_PAIRS = 50
TERMINAL_STATUSES = (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED)


def _eval_task_for_type(eval_type: str):
    return {
        EvalType.KEYWORD_MATCH: execute_keyword_eval,
        EvalType.FIELD_MATCH: execute_field_match_eval,
        EvalType.AI_JUDGE: execute_ai_judge_eval,
        EvalType.PYTHON_EVAL: execute_python_eval,
    }.get(eval_type)


def _build_experiment_summary(experiment: Experiment, user, eval_config_id: str | None = None):
    """Build leaderboard rows, heatmap matrix, and eval config choices for an Experiment."""
    runs = list(
        visible_test_runs(user)
        .filter(experiment=experiment)
        .select_related("prompt_template", "model_config", "test_case_version")
        .prefetch_related("evaluation_runs__evaluation_config", "evaluation_runs__results")
        .order_by("experiment_order", "created_at")
    )

    # Available eval configs attached to any child run + project current configs
    eval_configs_seen: dict = OrderedDict()
    for r in runs:
        for er in r.evaluation_runs.all():
            eval_configs_seen[str(er.evaluation_config_id)] = er.evaluation_config

    selected_eval_config = None
    if eval_config_id and eval_config_id in eval_configs_seen:
        selected_eval_config = eval_configs_seen[eval_config_id]
    elif experiment.auto_eval_config_id and str(experiment.auto_eval_config_id) in eval_configs_seen:
        selected_eval_config = eval_configs_seen[str(experiment.auto_eval_config_id)]
    elif eval_configs_seen:
        selected_eval_config = next(iter(eval_configs_seen.values()))

    latency_map = {
        row["test_run_id"]: round(row["avg_lat"]) if row["avg_lat"] is not None else None
        for row in TestRunResult.objects.filter(test_run__in=runs, latency_ms__isnull=False)
        .values("test_run_id")
        .annotate(avg_lat=Avg("latency_ms"))
    }

    summary_rows = []
    prompts_ordered: dict = OrderedDict()
    models_ordered: dict = OrderedDict()
    heatmap_cells: dict[tuple[str, str], dict] = {}

    for run in runs:
        matching_eval = None
        if selected_eval_config:
            for er in run.evaluation_runs.all():
                if er.evaluation_config_id == selected_eval_config.pk:
                    matching_eval = er
                    break

        acc = compute_accuracy(matching_eval) if matching_eval else None
        ss = compute_sens_spec(matching_eval) if matching_eval else None
        ss_text = ""
        if ss:
            first = ss[0]
            s_pct = f"{first['sensitivity_pct']}%" if first["sensitivity_pct"] is not None else "—"
            sp_pct = f"{first['specificity_pct']}%" if first["specificity_pct"] is not None else "—"
            ss_text = f"Sens {s_pct} / Spec {sp_pct}"

        cost = run.model_config.estimate_cost_aud(
            run.total_input_tokens or 0,
            run.total_output_tokens or 0,
        )
        row_info = {
            "run": run,
            "eval_run": matching_eval,
            "accuracy": acc,
            "accuracy_pct": acc["pct"] if acc else None,
            "sens_spec": ss,
            "sens_spec_summary": ss_text,
            "avg_latency_ms": latency_map.get(run.pk),
            "cost_aud": cost,
            "cost_display": format_aud(cost) if cost is not None else "—",
        }
        summary_rows.append(row_info)

        pid = str(run.prompt_template_id)
        mid = str(run.model_config_id)
        prompts_ordered[pid] = run.prompt_template
        models_ordered[mid] = run.model_config
        heatmap_cells[(pid, mid)] = row_info

    heatmap_rows = []
    for pid, pt in prompts_ordered.items():
        cells = [heatmap_cells.get((pid, mid)) for mid in models_ordered]
        heatmap_rows.append({"prompt": pt, "cells": cells})

    return {
        "runs": runs,
        "summary_rows": summary_rows,
        "selected_eval_config": selected_eval_config,
        "eval_configs_seen": list(eval_configs_seen.values()),
        "heatmap_models": list(models_ordered.values()),
        "heatmap_rows": heatmap_rows,
    }


class ExperimentListView(LoginRequiredMixin, ListView):
    """List multi-pair experiments visible to the user."""

    model = Experiment
    template_name = "core/experiment_list.html"
    context_object_name = "experiments"
    paginate_by = 20

    def get_queryset(self):
        return (
            visible_experiments(self.request.user)
            .select_related(
                "test_case_version__test_case",
                "auto_eval_config",
                "created_by",
            )
            .prefetch_related("runs")
            .order_by("-created_at")
        )


class ExperimentCreateView(LoginRequiredMixin, View):
    """Create and launch a multi-pair (prompt x model) Experiment."""

    template_name = "core/experiment_create.html"

    def _context(self, request, selected_version=None, errors=None, post_data=None):
        versions = list(
            TestCaseVersion.objects.filter(test_case__in=visible_projects(request.user))
            .select_related("test_case")
            .order_by("test_case__name", "-version_number")
        )
        if selected_version is None and versions:
            vid = request.GET.get("version") or (post_data.get("test_case_version") if post_data else None)
            if vid:
                selected_version = next((v for v in versions if str(v.pk) == str(vid)), None)
            if selected_version is None:
                tc_id = request.GET.get("test_case")
                if tc_id:
                    selected_version = next((v for v in versions if str(v.test_case_id) == str(tc_id)), None)
            if selected_version is None:
                selected_version = versions[0]

        prompts = []
        eval_configs = []
        labelled_count = 0
        if selected_version:
            prompts = list(
                visible_prompt_templates(request.user)
                .filter(test_case=selected_version.test_case)
                .order_by("name", "-version_number")
            )
            eval_configs = list(
                visible_evaluation_configs(request.user)
                .filter(test_case=selected_version.test_case, is_current=True)
                .exclude(eval_type=EvalType.HUMAN)
                .order_by("name")
            )
            labelled_count = TestCaseRow.objects.filter(
                version=selected_version, has_expected_output=True
            ).count()

        models = list(
            visible_model_configs(request.user).filter(is_active=True).order_by("name")
        )
        return {
            "versions": versions,
            "selected_version": selected_version,
            "prompts": prompts,
            "models": models,
            "eval_configs": eval_configs,
            "labelled_count": labelled_count,
            "errors": errors or [],
            "post_data": post_data or {},
            "selected_pairs": set(post_data.getlist("pairs")) if hasattr(post_data, "getlist") else set(),
        }

    def get(self, request):
        return render(request, self.template_name, self._context(request))

    def post(self, request):
        name = (request.POST.get("name") or "").strip()
        description = (request.POST.get("description") or "").strip()
        version_id = (request.POST.get("test_case_version") or "").strip()
        selection_mode = (request.POST.get("selection_mode") or "all").strip()
        row_limit_raw = (request.POST.get("row_limit") or "").strip()
        row_selection_raw = (request.POST.get("row_selection") or "").strip()
        only_labelled = request.POST.get("only_labelled_rows") == "on"
        auto_eval_id = (request.POST.get("auto_eval_config") or "").strip()
        raw_pairs = request.POST.getlist("pairs")

        errors: list[str] = []
        version = None
        if version_id:
            version = (
                TestCaseVersion.objects.filter(
                    test_case__in=visible_projects(request.user), pk=version_id
                )
                .select_related("test_case")
                .first()
            )
        if version is None:
            errors.append("Select a valid dataset version.")

        if not name:
            errors.append("Experiment name is required.")

        # Validate pairs
        parsed_pairs: list[tuple[str, str]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for token in raw_pairs:
            if ":" not in token:
                errors.append(f"Invalid pair '{token}'.")
                continue
            pid, mid = token.split(":", 1)
            key = (pid.strip(), mid.strip())
            if key in seen_pairs:
                errors.append("Duplicate (prompt, model) pairs are not allowed.")
                continue
            seen_pairs.add(key)
            parsed_pairs.append(key)

        if not parsed_pairs:
            errors.append("Select at least one (prompt × model) pair.")
        elif len(parsed_pairs) > MAX_EXPERIMENT_PAIRS:
            errors.append(f"Experiments are limited to {MAX_EXPERIMENT_PAIRS} pairs at a time.")

        resolved_pairs: list[tuple[PromptTemplate, ModelConfig]] = []
        if version and parsed_pairs and not errors:
            prompt_map = {
                str(p.pk): p
                for p in visible_prompt_templates(request.user).filter(
                    test_case=version.test_case, pk__in=[p for p, _ in parsed_pairs]
                )
            }
            model_map = {
                str(m.pk): m
                for m in visible_model_configs(request.user).filter(
                    is_active=True, pk__in=[m for _, m in parsed_pairs]
                )
            }
            attachments = [
                {"name": a.relative_path, "mime_type": a.mime_type}
                for a in version.attachments.all()
            ]
            for pid, mid in parsed_pairs:
                pt = prompt_map.get(pid)
                mc = model_map.get(mid)
                if pt is None:
                    errors.append("One or more selected prompts do not belong to this project.")
                    break
                if mc is None:
                    errors.append("One or more selected models are unavailable.")
                    break
                if version.test_case.contains_phi and not mc.is_phi_approved:
                    errors.append(
                        f"Model '{mc.name}' cannot run on PHI project '{version.test_case.name}'."
                    )
                att_errs = validate_attachments(mc, attachments)
                if att_errs:
                    errors.append(f"Model '{mc.name}': " + " ".join(att_errs))
                resolved_pairs.append((pt, mc))

        # Validate row selection
        resolved_ranges: list[list[int]] = []
        canonical_spec = "all"
        row_limit = None
        selected_count = version.row_count if version else 0
        if version:
            labelled_count = TestCaseRow.objects.filter(
                version=version, has_expected_output=True
            ).count()
            if only_labelled and labelled_count == 0:
                errors.append("This dataset version has no labelled rows yet.")
            if selection_mode == "all":
                canonical_spec = "all"
                selected_count = labelled_count if only_labelled else version.row_count
            elif selection_mode == "first_n":
                try:
                    row_limit = int(row_limit_raw)
                    if row_limit < 1:
                        raise ValueError()
                except ValueError:
                    errors.append("Enter a positive integer for First N rows.")
                else:
                    eff_max = labelled_count if only_labelled else version.row_count
                    eff = min(row_limit, eff_max)
                    resolved_ranges = [] if only_labelled else ([[1, eff]] if eff > 0 else [])
                    canonical_spec = f"1-{eff}" if eff > 1 else ("1" if eff == 1 else "")
                    selected_count = eff
            elif selection_mode == "custom":
                try:
                    parsed = parse_row_spec(row_selection_raw, version.row_count)
                    resolved_ranges = parsed.as_json_ranges()
                    canonical_spec = parsed.canonical_spec
                    selected_count = parsed.row_count
                except RowSelectionError as exc:
                    errors.append(str(exc))
            else:
                errors.append(f"Invalid selection mode '{selection_mode}'.")

        # Validate optional auto_eval_config
        auto_eval_config = None
        if auto_eval_id and version:
            auto_eval_config = visible_evaluation_configs(request.user).filter(
                pk=auto_eval_id, test_case=version.test_case
            ).first()
            if auto_eval_config is None:
                errors.append("Selected auto-evaluation config is unavailable for this project.")
            elif auto_eval_config.eval_type == EvalType.HUMAN:
                errors.append("Human review evaluations cannot be auto-run.")
            else:
                eval_errs = _validate_evaluation_definition(
                    auto_eval_config.eval_type,
                    auto_eval_config.scoring_criteria or {},
                    auto_eval_config.judge_model_config,
                )
                errors.extend(eval_errs)

        if errors:
            return render(
                request,
                self.template_name,
                self._context(request, selected_version=version, errors=errors, post_data=request.POST),
            )

        runs_by_model: dict[str, list[tuple[str, str]]] = OrderedDict()
        with transaction.atomic():
            experiment = Experiment.objects.create(
                name=name,
                description=description,
                test_case_version=version,
                row_selection_spec=canonical_spec,
                only_labelled_rows=only_labelled,
                auto_eval_config=auto_eval_config,
                created_by=request.user,
            )
            for idx, (pt, mc) in enumerate(resolved_pairs, start=1):
                run = TestRun.objects.create(
                    test_case_version=version,
                    prompt_template=pt,
                    model_config=mc,
                    row_limit=row_limit,
                    row_selection_spec=canonical_spec,
                    only_labelled_rows=only_labelled,
                    prompt_snapshot=pt.template_text,
                    rows_total=selected_count,
                    experiment=experiment,
                    experiment_order=idx,
                    created_by=request.user,
                )
                seg = TestRunSegment.objects.create(
                    test_run=run,
                    sequence_number=1,
                    selection_mode=selection_mode,
                    selection_spec=canonical_spec,
                    row_ranges=resolved_ranges,
                    rows_requested=selected_count,
                    created_by=request.user,
                )
                runs_by_model.setdefault(str(mc.pk), []).append((str(run.id), str(seg.id)))

        # Dispatch one sequential chain per model so same-model runs don't hammer one endpoint
        for pairs_for_model in runs_by_model.values():
            dispatch_task_chain([(execute_test_run, args) for args in pairs_for_model])

        messages.success(
            request,
            f"Experiment '{experiment.name}' started with {len(resolved_pairs)} run(s).",
        )
        return redirect("core:experiment_detail", pk=experiment.pk)


class ExperimentDetailView(LoginRequiredMixin, View):
    """Experiment summary leaderboard, heatmap matrix, and batch actions."""

    template_name = "core/experiment_detail.html"

    def get(self, request, pk):
        experiment = get_object_or_404(
            visible_experiments(request.user).select_related(
                "test_case_version__test_case",
                "auto_eval_config",
                "created_by",
            ),
            pk=pk,
        )
        data = _build_experiment_summary(
            experiment, request.user, eval_config_id=request.GET.get("eval_config")
        )
        has_active = any(
            r.status in (RunStatus.PENDING, RunStatus.RUNNING) for r in data["runs"]
        )
        can_edit = editable_projects(request.user).filter(
            pk=experiment.test_case_version.test_case_id
        ).exists()
        project_eval_configs = list(
            visible_evaluation_configs(request.user)
            .filter(test_case=experiment.test_case_version.test_case, is_current=True)
            .exclude(eval_type=EvalType.HUMAN)
            .order_by("name")
        )
        return render(
            request,
            self.template_name,
            {
                "experiment": experiment,
                "can_edit": can_edit,
                "has_active": has_active,
                "project_eval_configs": project_eval_configs,
                **data,
            },
        )


class ExperimentRowCompareView(LoginRequiredMixin, View):
    """Paginated row-by-row side-by-side comparison across child runs."""

    template_name = "core/experiment_compare.html"

    def get(self, request, pk):
        experiment = get_object_or_404(
            visible_experiments(request.user).select_related(
                "test_case_version__test_case", "auto_eval_config"
            ),
            pk=pk,
        )
        summary = _build_experiment_summary(
            experiment, request.user, eval_config_id=request.GET.get("eval_config")
        )
        all_runs = summary["runs"]
        selected_run_ids = set(request.GET.getlist("runs"))
        runs = [r for r in all_runs if not selected_run_ids or str(r.pk) in selected_run_ids]
        selected_eval_config = summary["selected_eval_config"]
        disagreements_only = request.GET.get("disagreements_only") == "1"

        # Gather all TestCaseRows that appear in any selected run
        row_ids = (
            TestRunResult.objects.filter(test_run__in=runs)
            .values_list("test_case_row_id", flat=True)
            .distinct()
        )
        rows_list = list(
            TestCaseRow.objects.filter(id__in=row_ids).order_by("row_number")
        )

        # Build lookup maps for results & eval assessments
        trr_map: dict[tuple, TestRunResult] = {}
        for trr in TestRunResult.objects.filter(test_run__in=runs):
            trr_map[(trr.test_run_id, trr.test_case_row_id)] = trr

        eval_map: dict[tuple, EvaluationResult] = {}
        if selected_eval_config:
            eval_runs = EvaluationRun.objects.filter(
                test_run__in=runs, evaluation_config=selected_eval_config
            )
            for er in EvaluationResult.objects.filter(evaluation_run__in=eval_runs).select_related(
                "test_run_result"
            ):
                eval_map[(er.test_run_result.test_run_id, er.test_run_result.test_case_row_id)] = er

        id_column = experiment.test_case_version.id_column
        comparisons = []
        for row_obj in rows_list:
            cells = []
            signatures = set()
            for r in runs:
                trr = trr_map.get((r.pk, row_obj.pk))
                er = eval_map.get((r.pk, row_obj.pk))
                assessment = er.assessment if er else None
                if selected_eval_config and assessment is not None:
                    sig = tuple(sorted((k, str(v)) for k, v in assessment.items()))
                    signatures.add(sig)
                elif trr is not None:
                    signatures.add((trr.raw_response or "").strip().lower())
                cells.append({
                    "run": r,
                    "result": trr,
                    "eval_result": er,
                    "assessment": assessment,
                })
            if disagreements_only and len(signatures) <= 1:
                continue
            comparisons.append({
                "row": row_obj,
                "display_id": row_obj.get_display_id(id_column),
                "cells": cells,
            })

        paginator = Paginator(comparisons, 15)
        page_obj = paginator.get_page(request.GET.get("page", 1))

        return render(
            request,
            self.template_name,
            {
                "experiment": experiment,
                "all_runs": all_runs,
                "runs": runs,
                "selected_run_ids": selected_run_ids,
                "eval_configs_seen": summary["eval_configs_seen"],
                "selected_eval_config": selected_eval_config,
                "disagreements_only": disagreements_only,
                "id_column": id_column,
                "page_obj": page_obj,
                "is_paginated": paginator.num_pages > 1,
                "total_matching_rows": len(comparisons),
            },
        )


class ExperimentEvaluateAllView(LoginRequiredMixin, View):
    """Launch one EvaluationConfig across all terminal child runs that lack it."""

    def post(self, request, pk):
        experiment = get_object_or_404(
            editable_experiments(request.user).select_related("test_case_version__test_case"),
            pk=pk,
        )
        config_id = (request.POST.get("evaluation_config") or "").strip()
        config = get_object_or_404(
            visible_evaluation_configs(request.user),
            pk=config_id,
            test_case=experiment.test_case_version.test_case,
        )
        if config.eval_type == EvalType.HUMAN:
            messages.error(request, "Human review evaluations cannot be batch-dispatched.")
            return redirect("core:experiment_detail", pk=experiment.pk)

        errs = _validate_evaluation_definition(
            config.eval_type, config.scoring_criteria or {}, config.judge_model_config
        )
        if errs:
            for e in errs:
                messages.error(request, e)
            return redirect("core:experiment_detail", pk=experiment.pk)

        eval_task = _eval_task_for_type(config.eval_type)
        terminal_runs = experiment.runs.filter(status__in=TERMINAL_STATUSES)
        dispatched = 0
        for run in terminal_runs:
            eval_run, created = EvaluationRun.objects.get_or_create(
                evaluation_config=config,
                test_run=run,
                defaults={"created_by": request.user},
            )
            if created and eval_task:
                dispatch_task(eval_task, str(eval_run.pk))
                dispatched += 1

        if dispatched:
            messages.success(
                request,
                f"Started '{config.name}' evaluation on {dispatched} completed run(s).",
            )
        else:
            messages.info(
                request,
                f"All completed runs in this experiment already have an evaluation for '{config.name}'.",
            )
        return redirect("core:experiment_detail", pk=experiment.pk)


class ExperimentCancelView(LoginRequiredMixin, View):
    """Cancel all pending/running child runs in an Experiment."""

    def post(self, request, pk):
        experiment = get_object_or_404(editable_experiments(request.user), pk=pk)
        cancelled = experiment.runs.filter(
            status__in=(RunStatus.PENDING, RunStatus.RUNNING)
        ).update(status=RunStatus.CANCELLED)
        if cancelled:
            messages.success(request, f"Cancelled {cancelled} active run(s) in '{experiment.name}'.")
        else:
            messages.info(request, "No active runs to cancel.")
        return redirect("core:experiment_detail", pk=experiment.pk)


class ExportExperimentComparisonView(LoginRequiredMixin, View):
    """Export an Experiment's Summary + Row Comparison to a multi-sheet .xlsx file."""

    def get(self, request, pk):
        experiment = get_object_or_404(
            visible_experiments(request.user).select_related("test_case_version__test_case"),
            pk=pk,
        )
        summary = _build_experiment_summary(
            experiment, request.user, eval_config_id=request.GET.get("eval_config")
        )
        runs = summary["runs"]
        selected_eval_config = summary["selected_eval_config"]
        version = experiment.test_case_version

        row_ids = (
            TestRunResult.objects.filter(test_run__in=runs)
            .values_list("test_case_row_id", flat=True)
            .distinct()
        )
        rows_list = list(TestCaseRow.objects.filter(id__in=row_ids).order_by("row_number"))

        trr_map = {
            (trr.test_run_id, trr.test_case_row_id): trr
            for trr in TestRunResult.objects.filter(test_run__in=runs)
        }
        eval_map = {}
        if selected_eval_config:
            eval_runs = EvaluationRun.objects.filter(
                test_run__in=runs, evaluation_config=selected_eval_config
            )
            for er in EvaluationResult.objects.filter(evaluation_run__in=eval_runs).select_related(
                "test_run_result"
            ):
                eval_map[(er.test_run_result.test_run_id, er.test_run_result.test_case_row_id)] = er

        run_labels = [
            f"#{r.experiment_order or idx} {r.prompt_template.name} x {r.model_config.name}"
            for idx, r in enumerate(runs, start=1)
        ]
        id_column = version.id_column or ""
        row_comparisons = []
        for row_obj in rows_list:
            cells = []
            for lbl, r in zip(run_labels, runs):
                trr = trr_map.get((r.pk, row_obj.pk))
                er = eval_map.get((r.pk, row_obj.pk))
                score_str = ""
                if er and er.assessment:
                    score_str = ", ".join(f"{k}={v}" for k, v in er.assessment.items())
                cells.append({
                    "label": lbl,
                    "raw_response": trr.raw_response if trr else "",
                    "score_summary": score_str,
                })
            row_comparisons.append({
                "row": row_obj,
                "display_id": row_obj.get_display_id(id_column),
                "cells": cells,
            })

        content = build_experiment_comparison_xlsx(
            experiment,
            summary["summary_rows"],
            row_comparisons,
            run_labels,
            input_columns=list(version.input_columns or []),
            output_columns=list(version.output_columns or []),
            id_column=id_column,
            exported_by=request.user.username,
        )
        filename = f"experiment_{str(experiment.id)[:8]}_comparison.xlsx"
        response = HttpResponse(content, content_type=XLSX_CONTENT_TYPE)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response
