"""Forms for the evaluation workbench."""

import uuid

from django import forms
from django.contrib.auth import get_user_model
from django.urls import reverse_lazy

from core.access import (
    editable_projects,
    visible_model_configs,
    visible_projects,
    visible_prompt_templates,
)
from core.models import (
    AuthType,
    ModelConfig,
    Project,
    ShareRole,
    PromptTemplate,
    Provider,
    TestCaseVersion,
    Visibility,
)


class TestCaseUploadForm(forms.Form):
    """Form for uploading a CSV/Excel manifest and optional ZIP attachments."""

    test_case = forms.ModelChoiceField(
        queryset=Project.objects.none(),
        required=False,
        empty_label="Create new test case",
        help_text="Leave empty to create a new test case",
    )
    file = forms.FileField(
        label="Manifest CSV or Excel file",
        help_text=(
            "Columns must be prefixed with input_, output_, or file_. Use the "
            "separate ZIP field below for files referenced by file_ columns."
        ),
        widget=forms.ClearableFileInput(attrs={"accept": ".csv,.xlsx,.xls"}),
    )
    bundle = forms.FileField(
        required=False,
        label="Attachment ZIP file (optional)",
        help_text=(
            "Contains files referenced by file_ columns in the manifest: plain text, "
            "CSV, PDF, JPEG, PNG, GIF, or WebP."
        ),
        widget=forms.ClearableFileInput(attrs={"accept": ".zip"}),
    )
    group_by_columns = forms.CharField(
        required=False,
        label="Group by columns (optional)",
        help_text=(
            "Comma-separated list of input_ columns that are static per group "
            "(e.g. input_csn, input_admission_date). Each unique combination "
            "becomes one test case row. All other input_ columns are collected "
            "into an input_notes array. Leave blank for normal flat upload."
        ),
    )
    sort_by_column = forms.CharField(
        required=False,
        label="Sort notes by column (optional)",
        help_text=(
            "Column name to sort notes within each group (e.g. input_note_date). "
            "Only used when group by columns are set."
        ),
    )
    id_column = forms.CharField(
        required=False,
        label="Row display ID column (optional)",
        help_text=(
            "Name of an input_ or output_ column (e.g. input_csn or input_case_id) "
            "shown beside the row number in runs, evaluations, and human review. "
            "You don't need to use this column in your prompt template."
        ),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.fields["test_case"].queryset = editable_projects(user).order_by("name")


class ProjectForm(forms.ModelForm):
    """Create or rename a project."""

    class Meta:
        model = Project
        fields = ["name", "description", "contains_phi", "visibility"]

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is None or not getattr(user, "is_staff", False):
            self.fields.pop("visibility")
        self.fields["contains_phi"].help_text = (
            "Warning: PHI data has governance requirements that must be met "
            "before use. Only models with all PHI approval checkboxes completed "
            "can run against this data."
        )


class ShareForm(forms.Form):
    """Add or update explicit shares for one or more users."""

    users = forms.ModelMultipleChoiceField(
        queryset=get_user_model().objects.none(),
        label="People to add",
        help_text="Select one or more people. Use Ctrl (Windows) or Command (Mac) to select multiple people.",
        widget=forms.SelectMultiple(attrs={"class": "user-search", "size": 6}),
    )
    role = forms.ChoiceField(
        choices=ShareRole.choices,
        help_text="The selected role is applied to every person you add.",
    )

    def __init__(self, *args, owner=None, **kwargs):
        super().__init__(*args, **kwargs)
        users = get_user_model().objects.order_by("username")
        if owner is not None:
            users = users.exclude(pk=owner.pk)
        self.fields["users"].queryset = users


class PromptTemplateForm(forms.ModelForm):
    """Create/edit prompt template."""

    class Meta:
        model = PromptTemplate
        fields = ["name", "template_text", "response_format"]
        widgets = {
            "template_text": forms.Textarea(
                attrs={
                    "rows": 18,
                    "class": "prompt-editor-textarea",
                    "placeholder": "Write your prompt here. Click any {input_*} placeholder above to insert it.",
                }
            ),
        }


class ModelConfigForm(forms.ModelForm):
    """Create/edit model configuration."""

    attachment_types = forms.CharField(
        required=False,
        label="Supported attachment MIME types",
        help_text=(
            "Comma-separated types this exact model/deployment can receive, e.g. "
            "image/png or image/jpeg. For vLLM, PDFs are rendered to JPEG pages, "
            "so enable image/jpeg (or image/*). Leave blank for text-only."
        ),
    )

    class Meta:
        model = ModelConfig
        fields = [
            "name",
            "provider",
            "auth_type",
            "api_endpoint",
            "api_key",
            "azure_tenant_id",
            "azure_client_id",
            "azure_client_secret",
            "azure_token_scope",
            "model_name",
            "default_temperature",
            "default_max_tokens",
            "default_timeout",
            "rate_limit_rpm",
            "max_concurrency",
            "attachment_types",
            "is_agent",
            "agent_alias",
            "is_active",
            "phi_hosted_in_australia",
            "phi_no_training_on_data",
            "phi_secure_storage_di_approved",
            "phi_individual_ethics_approval",
            "cost_per_1m_input_tokens",
            "cost_per_1m_output_tokens",
            "visibility",
        ]
        widgets = {
            "api_key": forms.PasswordInput(
                attrs={"autocomplete": "new-password"},
                render_value=False,
            ),
            "azure_client_secret": forms.PasswordInput(
                attrs={"autocomplete": "new-password"},
                render_value=False,
            ),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is None or not getattr(user, "is_staff", False):
            self.fields.pop("visibility")
        if self.instance and self.instance.pk:
            self.initial["attachment_types"] = ", ".join(
                self.instance.attachment_types or []
            )
        self.fields["api_key"].required = False
        self.fields["api_key"].help_text = "Leave blank to keep the existing API key."
        self.fields["azure_tenant_id"].label = "Azure tenant ID"
        self.fields["azure_tenant_id"].help_text = "Directory (tenant) ID from Microsoft Entra ID."
        self.fields["azure_client_id"].label = "Azure client ID"
        self.fields["azure_client_id"].help_text = "Application (client) ID from the app registration."
        self.fields["azure_client_secret"].required = False
        self.fields["azure_client_secret"].label = "Azure client secret"
        self.fields["azure_client_secret"].help_text = "Leave blank to keep the existing client secret."
        self.fields["azure_token_scope"].label = "Azure token scope"
        self.fields["azure_token_scope"].help_text = (
            "Usually https://cognitiveservices.azure.com/.default"
        )
        self.fields["model_name"].help_text = (
            "For Azure OpenAI classic, use the deployment name. For Azure AI Foundry "
            "and OpenAI-compatible endpoints, use the model name."
        )
        from django.conf import settings as django_settings
        self.fields["max_concurrency"].help_text = (
            f"Maximum concurrent LLM requests (1 = sequential). "
            f"Hard-capped at {django_settings.MAX_MODEL_CONCURRENCY}."
        )
        self.fields["cost_per_1m_input_tokens"].label = "Cost per 1M input tokens (AUD)"
        self.fields["cost_per_1m_output_tokens"].label = "Cost per 1M output tokens (AUD)"
        self.fields["cost_per_1m_input_tokens"].required = False
        self.fields["cost_per_1m_output_tokens"].required = False

    def clean_max_concurrency(self):
        from django.conf import settings as django_settings

        value = self.cleaned_data.get("max_concurrency") or 1
        cap = max(1, int(django_settings.MAX_MODEL_CONCURRENCY))
        if value > cap:
            raise forms.ValidationError(
                f"max_concurrency cannot exceed MAX_MODEL_CONCURRENCY ({cap})."
            )
        return max(1, value)

    def clean_attachment_types(self):
        raw = self.cleaned_data.get("attachment_types") or ""
        values = [value.strip().lower() for value in raw.split(",") if value.strip()]
        invalid = [value for value in values if "/" not in value or " " in value]
        if invalid:
            raise forms.ValidationError(
                "Enter comma-separated MIME types, for example image/png."
            )
        return list(dict.fromkeys(values))

    def _has_saved_secret(self, field_name):
        if not self.instance or not self.instance.pk:
            return False
        return bool(getattr(self.instance, field_name, ""))

    def _validate_uuid_field(self, cleaned, field_name):
        value = cleaned.get(field_name)
        if not value:
            return
        try:
            uuid.UUID(value)
        except (TypeError, ValueError):
            self.add_error(field_name, "Enter a valid UUID.")

    def clean(self):
        cleaned = super().clean()
        auth_type = cleaned.get("auth_type")
        provider = cleaned.get("provider")
        api_key = cleaned.get("api_key")
        azure_tenant_id = cleaned.get("azure_tenant_id")
        azure_client_id = cleaned.get("azure_client_id")
        azure_client_secret = cleaned.get("azure_client_secret")

        self._validate_uuid_field(cleaned, "azure_tenant_id")
        self._validate_uuid_field(cleaned, "azure_client_id")

        if auth_type == AuthType.AZURE_CLIENT_SECRET:
            if provider not in (Provider.AZURE_OPENAI, Provider.AZURE_AI_FOUNDRY):
                self.add_error(
                    "auth_type",
                    "Azure app registration authentication is only available for Azure providers.",
                )
            if not azure_tenant_id:
                self.add_error("azure_tenant_id", "Azure tenant ID is required.")
            if not azure_client_id:
                self.add_error("azure_client_id", "Azure client ID is required.")
            if not azure_client_secret and not self._has_saved_secret("azure_client_secret"):
                self.add_error("azure_client_secret", "Azure client secret is required.")
        else:
            cleaned["azure_tenant_id"] = ""
            cleaned["azure_client_id"] = ""
            cleaned["azure_client_secret"] = ""

        api_key_required_providers = {
            Provider.AZURE_OPENAI,
            Provider.AZURE_AI_FOUNDRY,
            Provider.OPENAI,
            Provider.ANTHROPIC,
        }
        if (
            auth_type == AuthType.API_KEY
            and provider in api_key_required_providers
            and not api_key
            and not self._has_saved_secret("api_key")
        ):
            self.add_error("api_key", "API key is required for this provider.")

        is_agent = cleaned.get("is_agent")
        agent_alias = cleaned.get("agent_alias")
        if is_agent and not agent_alias:
            self.add_error(
                "agent_alias",
                "Agent alias is required when 'Is agent' is enabled.",
            )
        if not is_agent and agent_alias:
            # Keep uniqueness meaningful: only agent configs own an alias.
            cleaned["agent_alias"] = None
        return cleaned

    def save(self, commit=True):
        instance = super().save(commit=False)
        if not instance._state.adding:
            saved = type(self.instance).objects.get(pk=self.instance.pk)
            if (
                self.cleaned_data.get("auth_type") == AuthType.API_KEY
                and not self.cleaned_data.get("api_key")
            ):
                instance.api_key = saved.api_key
            elif self.cleaned_data.get("auth_type") != AuthType.API_KEY:
                instance.api_key = ""
            if (
                self.cleaned_data.get("auth_type") == AuthType.AZURE_CLIENT_SECRET
                and not self.cleaned_data.get("azure_client_secret")
            ):
                instance.azure_client_secret = saved.azure_client_secret
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class TestRunCreateForm(forms.Form):
    """Create a new test run."""

    SELECTION_MODE_CHOICES = [
        ("all", "All rows"),
        ("first_n", "First N rows"),
        ("custom", "Specific rows & ranges"),
    ]

    test_case_version = forms.ModelChoiceField(
        queryset=TestCaseVersion.objects.none(),
        label="Test case version",
    )
    prompt_template = forms.ModelChoiceField(
        queryset=PromptTemplate.objects.none(),
        label="Prompt template",
    )
    model_config = forms.ModelChoiceField(
        queryset=ModelConfig.objects.none(),
        label="Model",
    )
    selection_mode = forms.ChoiceField(
        choices=SELECTION_MODE_CHOICES,
        initial="all",
        required=False,
        label="Rows to run",
    )
    row_limit = forms.IntegerField(
        required=False,
        min_value=1,
        label="Number of rows",
        help_text="Run the first N rows of the dataset",
    )
    row_selection = forms.CharField(
        required=False,
        label="Specific rows & ranges",
        help_text="Enter 1-indexed row numbers separated by commas, e.g. 1, 2, 3-7, 15, 20-25.",
    )
    only_labelled_rows = forms.BooleanField(
        required=False,
        label="Only run on rows with ground-truth labels",
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        if user is None:
            self.fields["test_case_version"].queryset = TestCaseVersion.objects.select_related(
                "test_case"
            )
            self.fields["prompt_template"].queryset = PromptTemplate.objects.filter(
                is_active=True
            ).select_related("test_case")
            self.fields["model_config"].queryset = ModelConfig.objects.filter(is_active=True)
        else:
            self.fields["test_case_version"].queryset = (
                TestCaseVersion.objects.filter(test_case__in=visible_projects(user))
                .select_related("test_case")
            )
            self.fields["prompt_template"].queryset = visible_prompt_templates(
                user
            ).select_related("test_case")
            self.fields["model_config"].queryset = visible_model_configs(user).filter(
                is_active=True
            )
        self.fields["test_case_version"].widget.attrs.update({
            "hx-get": reverse_lazy("core:testrun_prompt_template_options"),
            "hx-trigger": "change",
            "hx-target": "#id_prompt_template",
            "hx-swap": "innerHTML",
            "hx-include": "#id_prompt_template",
        })

        test_case_version = self._selected_test_case_version()
        if test_case_version:
            self.fields["prompt_template"].queryset = (
                (
                    PromptTemplate.objects.filter(is_active=True)
                    if user is None
                    else visible_prompt_templates(user)
                ).filter(test_case=test_case_version.test_case)
                .select_related("test_case")
            )

    def _selected_test_case_version(self):
        value = self.data.get("test_case_version") if self.is_bound else None
        if not value:
            value = self.initial.get("test_case_version")
        if isinstance(value, TestCaseVersion):
            return value
        if not value:
            return None
        try:
            return self.fields["test_case_version"].queryset.get(pk=value)
        except (TestCaseVersion.DoesNotExist, ValueError, TypeError):
            return None

    def clean(self):
        cleaned = super().clean()
        version = cleaned.get("test_case_version")
        model_config = cleaned.get("model_config")
        if version and model_config:
            if version.test_case.contains_phi and not model_config.is_phi_approved:
                self.add_error(
                    "model_config",
                    "This test case contains PHI. Only models with all PHI "
                    "approval checkboxes completed may be used.",
                )
            from core.services.llm_client import validate_attachments

            attachments = [
                {
                    "name": attachment.relative_path,
                    "mime_type": attachment.mime_type,
                }
                for attachment in version.attachments.all()
            ]
            errors = validate_attachments(model_config, attachments)
            if errors:
                self.add_error(
                    "model_config",
                    "This model cannot run the selected dataset: " + " ".join(errors),
                )

        mode = cleaned.get("selection_mode") or ""
        row_limit = cleaned.get("row_limit")
        row_selection = (cleaned.get("row_selection") or "").strip()

        if not mode:
            mode = "first_n" if row_limit else "all"
        cleaned["selection_mode"] = mode

        if version:
            max_row = version.row_count
            only_labelled = bool(cleaned.get("only_labelled_rows"))
            if only_labelled:
                from core.models import TestCaseRow

                labelled_count = TestCaseRow.objects.filter(
                    version=version, has_expected_output=True
                ).count()
                if labelled_count == 0:
                    self.add_error(
                        "only_labelled_rows",
                        "This dataset version has no labelled rows yet. Add labels first or uncheck this option.",
                    )
            else:
                labelled_count = max_row

            if mode == "all":
                cleaned["row_limit"] = None
                cleaned["resolved_ranges"] = []
                cleaned["canonical_selection_spec"] = "all"
                cleaned["selected_row_count"] = labelled_count if only_labelled else max_row
            elif mode == "first_n":
                if not row_limit:
                    self.add_error("row_limit", "Enter the number of rows to run.")
                else:
                    effective = min(row_limit, labelled_count if only_labelled else max_row)
                    cleaned["resolved_ranges"] = [] if only_labelled else ([[1, effective]] if effective > 0 else [])
                    cleaned["canonical_selection_spec"] = (
                        f"first {effective} labelled"
                        if only_labelled
                        else (f"1-{effective}" if effective > 1 else ("1" if effective == 1 else ""))
                    )
                    cleaned["selected_row_count"] = effective
            elif mode == "custom":
                from core.services.row_selector import RowSelectionError, parse_row_spec

                cleaned["row_limit"] = None
                try:
                    parsed = parse_row_spec(row_selection, max_row)
                    cleaned["resolved_ranges"] = parsed.as_json_ranges()
                    cleaned["canonical_selection_spec"] = parsed.canonical_spec
                    cleaned["selected_row_count"] = parsed.row_count
                except RowSelectionError as exc:
                    self.add_error("row_selection", str(exc))

        return cleaned


class TestRunExpandForm(forms.Form):
    """Expand an existing terminal TestRun by adding another execution segment."""

    EXPAND_MODE_CHOICES = [
        ("remaining", "All remaining rows"),
        ("next_n", "Next N remaining rows"),
        ("custom", "Specific rows / ranges"),
        ("retry_failed", "Retry previously failed rows"),
    ]

    expand_mode = forms.ChoiceField(
        choices=EXPAND_MODE_CHOICES,
        initial="remaining",
    )
    next_n = forms.IntegerField(required=False, min_value=1)
    row_selection = forms.CharField(required=False)
    retry_failed = forms.BooleanField(required=False)

    def __init__(self, *args, test_run=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.test_run = test_run

    def clean(self):
        cleaned = super().clean()
        mode = cleaned.get("expand_mode")
        if mode == "next_n":
            if not cleaned.get("next_n"):
                self.add_error("next_n", "Enter how many remaining rows to run.")
        elif mode == "custom":
            from core.services.row_selector import RowSelectionError, parse_row_spec

            max_row = self.test_run.test_case_version.row_count if self.test_run else 0
            try:
                parsed = parse_row_spec(cleaned.get("row_selection") or "", max_row)
                cleaned["parsed_selection"] = parsed
            except RowSelectionError as exc:
                self.add_error("row_selection", str(exc))
        return cleaned
