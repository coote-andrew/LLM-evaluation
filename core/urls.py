"""Core app URL configuration."""

from django.urls import path

from core.views.auth import RegisterView
from core.views.dashboard import DashboardView
from core.views.home import HomeView
from core.views.cases import (
    TestCaseCreateView,
    TestCaseDeleteView,
    TestCaseDetailView,
    TestCaseListView,
    TestCaseShareView,
    TestCaseUpdateView,
    TestCaseVersionIdColumnView,
    upload_csv_view,
)
from core.views.prompt_templates import (
    PromptTemplateActivateView,
    PromptTemplateCreateView,
    PromptTemplateDeleteView,
    PromptTemplateUpdateView,
)
from core.views.model_configs import (
    ModelConfigCreateView,
    ModelConfigListView,
    ModelConfigShareView,
    ModelConfigUpdateView,
)
from core.views.dataset_editor import (
    TestCaseRowEditView,
    TestCaseRowHistoryView,
    TestCaseVersionDataView,
)
from core.views.experiments import (
    ExperimentCancelView,
    ExperimentCreateView,
    ExperimentDetailView,
    ExperimentEvaluateAllView,
    ExperimentListView,
    ExperimentRowCompareView,
    ExportExperimentComparisonView,
)
from core.views.labelling import (
    DatasetLabelColumnCreateView,
    DatasetLabelColumnDeleteView,
    DatasetLabellingView,
)
from core.views.runs import (
    CancelTestRunView,
    TestRunCreateView,
    TestRunDeleteView,
    TestRunDetailView,
    TestRunExpandView,
    TestRunListView,
    TestRunPromptTemplateOptionsView,
    TestRunResultInspectView,
    TestRunResultsPartialView,
    TestRunStatusView,
)
from core.views.agents import (
    AgentAssetDetailView,
    AgentRegistryActionView,
    AgentRegistryView,
    AgentVersionDiffView,
    AgentVersionSourceView,
)
from core.views.exports import ExportEvaluationRunView, ExportSensSpecView, ExportTestRunView
from core.views.evaluations import (
    EvaluationConfigCreateView,
    EvaluationConfigDeleteView,
    EvaluationConfigUpdateView,
    EvaluationResultInspectView,
    EvaluationRunCreateView,
    EvaluationRunDeleteView,
    EvaluationRunDetailView,
    EvaluationRunListView,
    EvaluationSensSpecBucketView,
    EvaluationShareLinkCreateView,
    EvaluationShareLinkRevokeView,
    HumanReviewView,
    SharedEvaluationDetailView,
)
from core.views.help import HelpArticleView, HelpIndexView

app_name = "core"

urlpatterns = [
    path("", HomeView.as_view(), name="home"),
    path("dashboard/", DashboardView.as_view(), name="dashboard"),
    path("help/", HelpIndexView.as_view(), name="help"),
    path("help/<slug:slug>/", HelpArticleView.as_view(), name="help_article"),
    path("accounts/register/", RegisterView.as_view(), name="register"),
    path("test-cases/", TestCaseListView.as_view(), name="testcase_list"),
    path("test-cases/create/", TestCaseCreateView.as_view(), name="testcase_create"),
    path("test-cases/upload/", upload_csv_view, name="testcase_upload"),
    path(
        "test-cases/versions/<uuid:pk>/id-column/",
        TestCaseVersionIdColumnView.as_view(),
        name="testcaseversion_id_column",
    ),
    path(
        "test-cases/versions/<uuid:pk>/data/",
        TestCaseVersionDataView.as_view(),
        name="testcaseversion_data",
    ),
    path(
        "test-cases/versions/<uuid:version_pk>/rows/<uuid:row_pk>/edit/",
        TestCaseRowEditView.as_view(),
        name="testcaserow_edit",
    ),
    path(
        "test-cases/versions/<uuid:version_pk>/rows/<uuid:row_pk>/history/",
        TestCaseRowHistoryView.as_view(),
        name="testcaserow_history",
    ),
    path(
        "test-cases/versions/<uuid:pk>/label/",
        DatasetLabellingView.as_view(),
        name="testcaseversion_label",
    ),
    path(
        "test-cases/versions/<uuid:pk>/label-columns/create/",
        DatasetLabelColumnCreateView.as_view(),
        name="dataset_label_column_create",
    ),
    path(
        "test-cases/versions/<uuid:version_pk>/label-columns/<uuid:col_pk>/delete/",
        DatasetLabelColumnDeleteView.as_view(),
        name="dataset_label_column_delete",
    ),
    path("test-cases/<uuid:pk>/", TestCaseDetailView.as_view(), name="testcase_detail"),
    path("test-cases/<uuid:pk>/edit/", TestCaseUpdateView.as_view(), name="testcase_edit"),
    path("test-cases/<uuid:pk>/share/", TestCaseShareView.as_view(), name="testcase_share"),
    path("test-cases/<uuid:pk>/delete/", TestCaseDeleteView.as_view(), name="testcase_delete"),
    path(
        "test-cases/<uuid:test_case_id>/prompts/create/",
        PromptTemplateCreateView.as_view(),
        name="prompttemplate_create",
    ),
    path(
        "prompts/<uuid:pk>/edit/",
        PromptTemplateUpdateView.as_view(),
        name="prompttemplate_edit",
    ),
    path(
        "prompts/<uuid:pk>/delete/",
        PromptTemplateDeleteView.as_view(),
        name="prompttemplate_delete",
    ),
    path(
        "prompts/<uuid:pk>/activate/",
        PromptTemplateActivateView.as_view(),
        name="prompttemplate_activate",
    ),
    path(
        "test-cases/<uuid:test_case_id>/eval-configs/create/",
        EvaluationConfigCreateView.as_view(),
        name="evaluationconfig_create",
    ),
    path(
        "eval-configs/<uuid:pk>/edit/",
        EvaluationConfigUpdateView.as_view(),
        name="evaluationconfig_edit",
    ),
    path(
        "eval-configs/<uuid:pk>/delete/",
        EvaluationConfigDeleteView.as_view(),
        name="evaluationconfig_delete",
    ),
    path("models/", ModelConfigListView.as_view(), name="modelconfig_list"),
    path("models/create/", ModelConfigCreateView.as_view(), name="modelconfig_create"),
    path("models/<uuid:pk>/edit/", ModelConfigUpdateView.as_view(), name="modelconfig_edit"),
    path("models/<uuid:pk>/share/", ModelConfigShareView.as_view(), name="modelconfig_share"),
    path("runs/", TestRunListView.as_view(), name="testrun_list"),
    path("runs/create/", TestRunCreateView.as_view(), name="testrun_create"),
    path("runs/prompt-template-options/", TestRunPromptTemplateOptionsView.as_view(), name="testrun_prompt_template_options"),
    path("runs/<uuid:pk>/", TestRunDetailView.as_view(), name="testrun_detail"),
    path("runs/<uuid:pk>/delete/", TestRunDeleteView.as_view(), name="testrun_delete"),
    path("runs/<uuid:pk>/cancel/", CancelTestRunView.as_view(), name="testrun_cancel"),
    path("runs/<uuid:pk>/expand/", TestRunExpandView.as_view(), name="testrun_expand"),
    path("runs/<uuid:pk>/status/", TestRunStatusView.as_view(), name="testrun_status"),
    path("runs/<uuid:pk>/results-partial/", TestRunResultsPartialView.as_view(), name="testrun_results_partial"),
    path(
        "runs/<uuid:run_pk>/results/<uuid:result_pk>/inspect/",
        TestRunResultInspectView.as_view(),
        name="testrun_result_inspect",
    ),
    path("runs/<uuid:pk>/export/", ExportTestRunView.as_view(), name="testrun_export"),
    path("experiments/", ExperimentListView.as_view(), name="experiment_list"),
    path("experiments/create/", ExperimentCreateView.as_view(), name="experiment_create"),
    path("experiments/<uuid:pk>/", ExperimentDetailView.as_view(), name="experiment_detail"),
    path("experiments/<uuid:pk>/compare/", ExperimentRowCompareView.as_view(), name="experiment_compare"),
    path("experiments/<uuid:pk>/evaluate-all/", ExperimentEvaluateAllView.as_view(), name="experiment_evaluate_all"),
    path("experiments/<uuid:pk>/cancel/", ExperimentCancelView.as_view(), name="experiment_cancel"),
    path("experiments/<uuid:pk>/export/", ExportExperimentComparisonView.as_view(), name="experiment_export"),
    path("runs/<uuid:test_run_id>/evaluate/", EvaluationRunCreateView.as_view(), name="evaluationrun_create"),
    path("evaluations/", EvaluationRunListView.as_view(), name="evaluationrun_list"),
    path("evaluations/<uuid:pk>/", EvaluationRunDetailView.as_view(), name="evaluationrun_detail"),
    path(
        "evaluations/<uuid:eval_pk>/results/<uuid:eval_result_pk>/inspect/",
        EvaluationResultInspectView.as_view(),
        name="evaluationrun_result_inspect",
    ),
    path("evaluations/<uuid:pk>/delete/", EvaluationRunDeleteView.as_view(), name="evaluationrun_delete"),
    path("evaluations/<uuid:pk>/export/", ExportEvaluationRunView.as_view(), name="evaluationrun_export"),
    path("evaluations/<uuid:pk>/export-sens-spec/", ExportSensSpecView.as_view(), name="evaluationrun_export_sens_spec"),
    path("evaluations/<uuid:pk>/sens-spec-bucket/", EvaluationSensSpecBucketView.as_view(), name="evaluationrun_sens_spec_bucket"),
    path("evaluations/<uuid:pk>/share/", EvaluationShareLinkCreateView.as_view(), name="evaluationrun_share_create"),
    path("evaluations/<uuid:pk>/share/revoke/", EvaluationShareLinkRevokeView.as_view(), name="evaluationrun_share_revoke"),
    path("shared/evaluations/<str:token>/", SharedEvaluationDetailView.as_view(), name="evaluationrun_shared_detail"),
    path("evaluations/<uuid:eval_run_id>/review/", HumanReviewView.as_view(), name="human_review"),
    path("agents/", AgentRegistryView.as_view(), name="agent_registry"),
    path(
        "agents/actions/",
        AgentRegistryActionView.as_view(),
        name="agent_registry_actions",
    ),
    path(
        "agents/<str:kind>/<str:name>/",
        AgentAssetDetailView.as_view(),
        name="agent_asset_detail",
    ),
    path(
        "agents/<str:kind>/<str:name>/versions/<str:label>/source/",
        AgentVersionSourceView.as_view(),
        name="agent_version_source",
    ),
    path(
        "agents/<str:kind>/<str:name>/diff/",
        AgentVersionDiffView.as_view(),
        name="agent_version_diff",
    ),
]
