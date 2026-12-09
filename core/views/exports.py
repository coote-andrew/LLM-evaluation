"""Excel (.xlsx) export views for test runs and evaluation runs."""

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.views import View

from core.access import visible_evaluation_runs, visible_test_runs
from core.services.diagnostic_metrics import compute_sens_spec_details
from core.services.excel_export import (
    XLSX_CONTENT_TYPE,
    build_evaluation_run_excel,
    build_sens_spec_excel,
    build_test_run_excel,
)


def _wants_json_expansion(request) -> bool:
    raw = (request.GET.get("expand_json") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


class ExportTestRunView(LoginRequiredMixin, View):
    """Export all results from a test run as an Excel (.xlsx) workbook."""

    def get(self, request, pk):
        test_run = get_object_or_404(
            visible_test_runs(request.user).select_related(
                "test_case_version__test_case",
                "prompt_template",
                "model_config",
            ),
            pk=pk,
        )
        expand_json = _wants_json_expansion(request)
        payload = build_test_run_excel(
            test_run,
            expand_json=expand_json,
            exported_by=str(request.user),
        )
        run_id = str(test_run.id)[:8]
        filename = f"run_{run_id}.xlsx"
        response = HttpResponse(payload, content_type=XLSX_CONTENT_TYPE)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


class ExportEvaluationRunView(LoginRequiredMixin, View):
    """Export all results from an evaluation run as an Excel (.xlsx) workbook."""

    def get(self, request, pk):
        eval_run = get_object_or_404(
            visible_evaluation_runs(request.user).select_related(
                "evaluation_config",
                "test_run__test_case_version__test_case",
                "test_run__prompt_template",
                "test_run__model_config",
            ),
            pk=pk,
        )
        expand_json = _wants_json_expansion(request)
        payload = build_evaluation_run_excel(
            eval_run,
            expand_json=expand_json,
            exported_by=str(request.user),
        )
        eval_id = str(eval_run.id)[:8]
        filename = f"eval_{eval_id}.xlsx"
        response = HttpResponse(payload, content_type=XLSX_CONTENT_TYPE)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


class ExportSensSpecView(LoginRequiredMixin, View):
    """Export sensitivity/specificity summary and row-by-row analysis as .xlsx."""

    def get(self, request, pk):
        eval_run = get_object_or_404(
            visible_evaluation_runs(request.user).select_related(
                "evaluation_config",
                "test_run__test_case_version__test_case",
                "test_run__prompt_template",
                "test_run__model_config",
            ),
            pk=pk,
        )
        summary_metrics, row_details = compute_sens_spec_details(eval_run)
        if not summary_metrics:
            messages.warning(
                request,
                "This evaluation run has no sensitivity/specificity metrics to export.",
            )
            return redirect("core:evaluationrun_detail", pk=eval_run.pk)

        payload = build_sens_spec_excel(
            eval_run,
            summary_metrics,
            row_details,
            exported_by=str(request.user),
        )
        eval_id = str(eval_run.id)[:8]
        filename = f"sens_spec_{eval_id}.xlsx"
        response = HttpResponse(payload, content_type=XLSX_CONTENT_TYPE)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response
