"""
Cicada - Core models.

Data model per proposal.md section 4.
"""

import calendar
import secrets
import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

from encrypted_model_fields.fields import EncryptedCharField


class UserProfile(models.Model):
    """Per-user account settings that extend Django's built-in user."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='profile',
    )
    must_change_password = models.BooleanField(default=False)

    def __str__(self):
        return f"Profile for {self.user}"


class EntraIdentity(models.Model):
    """A stable Entra object identity linked to one local Django user."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="entra_identity",
    )
    tenant_id = models.CharField(max_length=36)
    object_id = models.CharField(max_length=36)
    issuer = models.URLField(max_length=255)
    last_known_upn = models.CharField(max_length=254, blank=True)
    last_login_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant_id", "object_id"],
                name="unique_entra_tenant_object",
            ),
        ]

    def __str__(self):
        return f"Entra identity for {self.user}"


class Visibility(models.TextChoices):
    PRIVATE = "private", "Private"
    SHARED = "shared", "Shared"
    PUBLIC = "public", "Public"


class ShareRole(models.TextChoices):
    VIEWER = "viewer", "Viewer"
    EDITOR = "editor", "Editor"


class TestCase(models.Model):
    """A named container for a particular evaluation task and its data."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    contains_phi = models.BooleanField(
        default=False,
        verbose_name="Contains sensitive data (PHI)",
        help_text=(
            "Mark if this test case includes PHI. PHI data may only be run "
            "through models with all PHI approval checkboxes completed."
        ),
    )
    default_id_column = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "Optional column name (e.g. input_csn) used as the row display ID "
            "for new uploads in this project."
        ),
    )
    visibility = models.CharField(
        max_length=10,
        choices=Visibility.choices,
        default=Visibility.PUBLIC,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_test_cases',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.name


class ProjectShare(models.Model):
    """An explicit user's access to a shared project."""

    project = models.ForeignKey(
        TestCase,
        on_delete=models.CASCADE,
        related_name="shares",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="project_shares",
    )
    role = models.CharField(
        max_length=10,
        choices=ShareRole.choices,
        default=ShareRole.VIEWER,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [["project", "user"]]

    def __str__(self):
        return f"{self.project}: {self.user} ({self.role})"


# Public domain terminology while the persisted Django model keeps its
# established name for migration compatibility.
Project = TestCase


class TestCaseVersion(models.Model):
    """A specific CSV/Excel manifest upload for a project."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    test_case = models.ForeignKey(
        TestCase,
        on_delete=models.CASCADE,
        related_name='versions',
    )
    version_number = models.PositiveIntegerField()
    original_filename = models.CharField(max_length=255)
    column_names = models.JSONField(default=list)  # List of all column names
    input_columns = models.JSONField(default=list)  # Columns starting with input_
    output_columns = models.JSONField(default=list)  # Columns starting with output_
    file_columns = models.JSONField(default=list)  # Columns starting with file_
    id_column = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "Optional column name whose value identifies each row in runs, "
            "evaluations, and human review."
        ),
    )
    row_count = models.PositiveIntegerField(default=0)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='uploaded_versions',
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['test_case', '-version_number']
        unique_together = [['test_case', 'version_number']]

    def __str__(self):
        return f"{self.test_case.name} v{self.version_number}"


class TestCaseRow(models.Model):
    """One row from a project version."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.ForeignKey(
        TestCaseVersion,
        on_delete=models.CASCADE,
        related_name='rows',
    )
    row_number = models.PositiveIntegerField()  # 1-indexed
    input_fields = models.JSONField(default=dict)  # input_ column values
    expected_output_fields = models.JSONField(default=dict)  # output_ column values
    file_fields = models.JSONField(default=dict)  # file_ column paths in the bundle
    has_expected_output = models.BooleanField(
        default=False,
        db_index=True,
        help_text="True when at least one output_* column has a non-empty value.",
    )

    class Meta:
        ordering = ['version', 'row_number']
        unique_together = [['version', 'row_number']]

    def __str__(self):
        return f"Row {self.row_number} of {self.version}"

    def compute_has_expected_output(self) -> bool:
        """Return True when at least one expected_output_fields value is non-empty."""
        for val in (self.expected_output_fields or {}).values():
            if val is not None and str(val).strip() != "":
                return True
        return False

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is None or "expected_output_fields" in update_fields or "has_expected_output" in update_fields:
            self.has_expected_output = self.compute_has_expected_output()
            if update_fields is not None and "has_expected_output" not in update_fields:
                kwargs["update_fields"] = list(update_fields) + ["has_expected_output"]
        super().save(*args, **kwargs)

    def get_display_id(self, id_column: str | None = None) -> str:
        """Return the row's configured display ID value, or empty string if unset."""
        col = self.version.id_column if id_column is None else id_column
        if not col:
            return ""
        if col in (self.input_fields or {}):
            val = self.input_fields.get(col)
        elif col in (self.expected_output_fields or {}):
            val = self.expected_output_fields.get(col)
        else:
            val = None
        return "" if val is None else str(val).strip()

    @property
    def display_id(self) -> str:
        return self.get_display_id()


class RowEditFieldGroup(models.TextChoices):
    INPUT = 'input', 'Input field'
    EXPECTED_OUTPUT = 'expected_output', 'Expected output / label'


class RowEditSource(models.TextChoices):
    MANUAL_EDIT = 'manual_edit', 'Manual cell edit'
    IN_APP_LABEL = 'in_app_label', 'In-app labelling'


class TestCaseRowEdit(models.Model):
    """Immutable audit log entry for an in-place cell edit on a TestCaseRow."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    row = models.ForeignKey(
        TestCaseRow,
        on_delete=models.CASCADE,
        related_name='edits',
    )
    field_group = models.CharField(
        max_length=20,
        choices=RowEditFieldGroup.choices,
    )
    column_name = models.CharField(max_length=255)
    old_value = models.TextField(blank=True, default="")
    new_value = models.TextField(blank=True, default="")
    had_key_before = models.BooleanField(default=True)
    source = models.CharField(
        max_length=20,
        choices=RowEditSource.choices,
        default=RowEditSource.MANUAL_EDIT,
    )
    reason = models.CharField(max_length=500, blank=True, default="")
    edited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='row_edits',
    )
    edited_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-edited_at']
        indexes = [
            models.Index(fields=['row', 'edited_at']),
        ]

    def __str__(self):
        return f"Edit {self.column_name} on {self.row} @ {self.edited_at:%Y-%m-%d %H:%M}"


class LabelFieldType(models.TextChoices):
    BOOLEAN = 'boolean', 'Boolean (Yes / No)'
    SINGLE_SELECT = 'single_select', 'Predefined list (single choice)'
    MULTI_SELECT = 'multi_select', 'Predefined list (multiple choice)'
    FREEFORM_LIST = 'freeform_list', 'Free-form list (tags)'
    TEXT = 'text', 'Free text'


class DatasetLabelColumn(models.Model):
    """Schema metadata for an in-app human label column on a TestCaseVersion."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.ForeignKey(
        TestCaseVersion,
        on_delete=models.CASCADE,
        related_name='label_columns',
    )
    name = models.CharField(
        max_length=255,
        help_text="Stored as an output_* column name in version.output_columns.",
    )
    label = models.CharField(
        max_length=255,
        blank=True,
        help_text="Human-friendly question or prompt shown to labellers.",
    )
    field_type = models.CharField(
        max_length=20,
        choices=LabelFieldType.choices,
        default=LabelFieldType.TEXT,
    )
    choices = models.JSONField(
        default=list,
        blank=True,
        help_text="Allowed options for single_select / multi_select types.",
    )
    display_order = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_label_columns',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['version', 'display_order', 'created_at']
        unique_together = [['version', 'name']]

    def __str__(self):
        return f"{self.name} ({self.get_field_type_display()}) on {self.version}"


def project_attachment_upload_to(instance, filename):
    """Place attachments under the owning immutable project version."""
    return f"project_versions/{instance.version_id}/{filename}"


def testcase_attachment_upload_to(instance, filename):
    """Legacy upload path retained so historical migrations remain importable."""
    return f"testcase_versions/{instance.version_id}/{filename}"


class TestCaseAttachment(models.Model):
    """One referenced attachment stored once for a project version."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.ForeignKey(
        TestCaseVersion,
        on_delete=models.CASCADE,
        related_name="attachments",
    )
    relative_path = models.CharField(max_length=500)
    file = models.FileField(upload_to=testcase_attachment_upload_to, max_length=700)
    mime_type = models.CharField(max_length=100)
    size_bytes = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["version", "relative_path"]
        unique_together = [["version", "relative_path"]]

    def __str__(self):
        return self.relative_path


# Public domain terminology while the persisted Django model keeps its
# established name for migration compatibility.
ProjectVersion = TestCaseVersion
ProjectRow = TestCaseRow
ProjectAttachment = TestCaseAttachment


class ResponseFormat(models.TextChoices):
    JSON = 'json', 'JSON'
    FREE_TEXT = 'free_text', 'Free text'


class PromptTemplate(models.Model):
    """Reusable text template with {column_name} placeholders.

    Templates are versioned: each edit creates a new PromptTemplate row with an
    incremented version_number.  All versions share the same ``name`` and
    ``test_case``; ``parent_template`` points to the immediately preceding
    version (null for v1).  The highest version_number for a given
    (test_case, name) pair is considered the *current* version.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    test_case = models.ForeignKey(
        TestCase,
        on_delete=models.CASCADE,
        related_name='prompt_templates',
    )
    name = models.CharField(max_length=255)
    version_number = models.PositiveIntegerField(default=1)
    parent_template = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='child_versions',
    )
    template_text = models.TextField()
    response_format = models.CharField(
        max_length=20,
        choices=ResponseFormat.choices,
        default=ResponseFormat.FREE_TEXT,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_prompt_templates',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive templates are retained for historical runs but cannot be selected for new runs.",
    )

    class Meta:
        ordering = ['test_case', 'name', '-version_number']
        unique_together = [['test_case', 'name', 'version_number']]

    def __str__(self):
        return f"{self.name} v{self.version_number} ({self.test_case.name})"

    @property
    def is_latest(self):
        """True if this is the highest-versioned template for this (test_case, name)."""
        return not PromptTemplate.objects.filter(
            test_case=self.test_case,
            name=self.name,
            version_number__gt=self.version_number,
        ).exists()


class Provider(models.TextChoices):
    AZURE_OPENAI = 'azure_openai', 'Azure OpenAI (classic deployment)'
    AZURE_AI_FOUNDRY = 'azure_ai_foundry', 'Azure AI Foundry'
    OPENAI = 'openai', 'OpenAI'
    ANTHROPIC = 'anthropic', 'Anthropic'
    VLLM = 'vllm', 'vLLM'
    LOCAL = 'local', 'Local (e.g. Ollama)'
    CUSTOM = 'custom', 'Custom'


class AuthType(models.TextChoices):
    API_KEY = 'api_key', 'API key'
    AZURE_CLIENT_SECRET = 'azure_client_secret', 'Azure app registration'


class ModelConfig(models.Model):
    """Saved record of how to reach a particular LLM."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    provider = models.CharField(
        max_length=20,
        choices=Provider.choices,
        default=Provider.OPENAI,
    )
    auth_type = models.CharField(
        max_length=30,
        choices=AuthType.choices,
        default=AuthType.API_KEY,
    )
    api_endpoint = models.URLField(max_length=500, blank=True)
    api_key = EncryptedCharField(max_length=500, blank=True)
    azure_tenant_id = models.CharField(max_length=36, blank=True)
    azure_client_id = models.CharField(max_length=36, blank=True)
    azure_client_secret = EncryptedCharField(max_length=500, blank=True)
    azure_token_scope = models.CharField(
        max_length=255,
        blank=True,
        default="https://cognitiveservices.azure.com/.default",
    )
    model_name = models.CharField(max_length=255)
    default_temperature = models.FloatField(default=0.0)
    default_max_tokens = models.PositiveIntegerField(default=4096)
    default_timeout = models.FloatField(
        default=120.0,
        help_text="HTTP timeout in seconds for LLM API requests",
    )
    rate_limit_rpm = models.PositiveIntegerField(
        default=60,
        help_text="Requests per minute for throttling",
    )
    max_concurrency = models.PositiveIntegerField(
        default=1,
        help_text=(
            "Maximum number of concurrent requests to this model (1 = sequential). "
            "Clamped at runtime by MAX_MODEL_CONCURRENCY to protect the database "
            "connection budget."
        ),
    )
    attachment_types = models.JSONField(
        default=list,
        blank=True,
        help_text=(
            "Attachment MIME types this specific model accepts, for example "
            "image/png or application/pdf. Leave empty for text-only."
        ),
    )
    is_agent = models.BooleanField(
        default=False,
        help_text=(
            "If true, this endpoint is a clinical_graphs agent service exposing "
            "pattern workflows via OpenAI-compatible /v1/chat/completions. "
            "`model_name` should be the pattern alias (e.g. 'clinical_note_analysis')."
        ),
    )
    agent_alias = models.SlugField(
        max_length=100,
        blank=True,
        null=True,
        unique=True,
        help_text=(
            "Unique short name for this agent endpoint as referenced by Django UI "
            "and by the generated llm_providers.yaml. Only meaningful when "
            "is_agent=True. Leave blank for regular LLM configs."
        ),
    )
    is_active = models.BooleanField(default=True)
    phi_hosted_in_australia = models.BooleanField(
        default=False,
        verbose_name="Model is hosted on Australian shores",
    )
    phi_no_training_on_data = models.BooleanField(
        default=False,
        verbose_name="Confirm no training on data",
    )
    phi_secure_storage_di_approved = models.BooleanField(
        default=False,
        verbose_name=(
            "Confirm data is stored securely and approval from "
            "Digital Innovation for use"
        ),
    )
    phi_individual_ethics_approval = models.BooleanField(
        default=False,
        verbose_name="Individual ethics approval to use this model",
    )
    cost_per_1m_input_tokens = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        null=True,
        blank=True,
        help_text="Optional AUD cost per 1 million input tokens.",
    )
    cost_per_1m_output_tokens = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        null=True,
        blank=True,
        help_text="Optional AUD cost per 1 million output tokens.",
    )
    visibility = models.CharField(
        max_length=10,
        choices=Visibility.choices,
        default=Visibility.PUBLIC,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_model_configs',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Model configuration'
        verbose_name_plural = 'Model configurations'

    def __str__(self):
        return self.name

    @property
    def is_phi_approved(self) -> bool:
        """True when all PHI governance checkboxes are confirmed."""
        return (
            self.phi_hosted_in_australia
            and self.phi_no_training_on_data
            and self.phi_secure_storage_di_approved
            and self.phi_individual_ethics_approval
        )

    def estimate_cost_aud(
        self,
        input_tokens: int,
        output_tokens: int,
    ) -> Decimal | None:
        """Rough AUD cost from token counts using current per-1M rates."""
        from core.services.costing import estimate_cost_aud

        return estimate_cost_aud(
            self.cost_per_1m_input_tokens,
            self.cost_per_1m_output_tokens,
            input_tokens,
            output_tokens,
        )


class ModelConfigShare(models.Model):
    """An explicit user's access to a shared model configuration."""

    model_config = models.ForeignKey(
        ModelConfig,
        on_delete=models.CASCADE,
        related_name="shares",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="model_config_shares",
    )
    role = models.CharField(
        max_length=10,
        choices=ShareRole.choices,
        default=ShareRole.VIEWER,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [["model_config", "user"]]

    def __str__(self):
        return f"{self.model_config}: {self.user} ({self.role})"


class AgentAssetKind(models.TextChoices):
    """Kinds of asset exposed by the agents service registry.

    Mirrors the ``kind`` field on ``GET /admin/registry`` responses.
    """
    TOOL = 'tool', 'Tool'
    NODE = 'node', 'Node'
    PATTERN = 'pattern', 'Pattern'
    SYSTEM_PROMPT = 'system_prompt', 'System prompt'


class AgentAsset(models.Model):
    """Metadata-only cache of an asset published by the agents service.

    One row per (kind, name). The agent service owns the source files and is
    always authoritative. This table exists so Django can show pickers and
    listings without round-tripping the agents admin API on every request.

    See ``docs/AGENTS_SERVICE_GUIDE.md`` for the full contract and invariants
    we rely on from the agent service.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=20, choices=AgentAssetKind.choices)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, default="")
    # Populated by the most recent sync; a missing asset on sync marks it
    # inactive rather than deleting (TestRuns may FK versions of it).
    is_active = models.BooleanField(default=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['kind', 'name']
        unique_together = [['kind', 'name']]

    def __str__(self):
        return f"{self.get_kind_display()} / {self.name}"


class AgentAssetVersion(models.Model):
    """Metadata for one cut (or @latest) version of an agent asset.

    No source is ever stored here — the agents service streams source and
    diffs on demand via its admin API. ``content_hash`` is what lets Django
    detect drift and deduplicate entries across syncs.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    asset = models.ForeignKey(
        AgentAsset,
        on_delete=models.CASCADE,
        related_name='versions',
    )
    label = models.CharField(
        max_length=40,
        help_text="E.g. '1.2' for a cut snapshot or '@latest' for the working copy.",
    )
    file_path = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="Path within the agents repo, for display only.",
    )
    content_hash = models.CharField(
        max_length=80,
        help_text="sha256:<hex> of the file bytes as reported by the agents service.",
    )
    git_sha = models.CharField(max_length=80, blank=True, default="")
    declared_params = models.JSONField(default=dict, blank=True)
    # Dotted keys like "tool.snomed_lookup" → version label string.
    pinned_deps = models.JSONField(default=dict, blank=True)
    is_working_copy = models.BooleanField(
        default=False,
        help_text="True for the synthetic @latest row tracking the working copy.",
    )
    is_deprecated = models.BooleanField(default=False)
    ready = models.BooleanField(
        default=True,
        help_text="False if the agents service reported a sandbox-import failure.",
    )
    import_error = models.TextField(blank=True, default="")
    created_at_agent = models.DateTimeField(
        null=True, blank=True,
        help_text="Timestamp reported by the agents service (source-of-truth).",
    )
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['asset', '-label']
        unique_together = [['asset', 'label']]

    def __str__(self):
        return f"{self.asset} @ {self.label}"


class RunStatus(models.TextChoices):
    PENDING = 'pending', 'Pending'
    RUNNING = 'running', 'Running'
    COMPLETED = 'completed', 'Completed'
    FAILED = 'failed', 'Failed'
    CANCELLED = 'cancelled', 'Cancelled'


class TestRun(models.Model):
    """A single execution of one prompt template against one model."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    test_case_version = models.ForeignKey(
        TestCaseVersion,
        on_delete=models.CASCADE,
        related_name='test_runs',
    )
    prompt_template = models.ForeignKey(
        PromptTemplate,
        on_delete=models.CASCADE,
        related_name='test_runs',
    )
    model_config = models.ForeignKey(
        ModelConfig,
        on_delete=models.CASCADE,
        related_name='test_runs',
    )
    parent_run = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='continuation_runs',
    )
    status = models.CharField(
        max_length=20,
        choices=RunStatus.choices,
        default=RunStatus.PENDING,
    )
    row_limit = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="If set, only process first N rows",
    )
    row_selection_spec = models.TextField(
        blank=True,
        default="",
        help_text="Human-readable summary of selected rows (e.g. 'all', '1-10', '1,2,3-7,8,9').",
    )
    only_labelled_rows = models.BooleanField(
        default=False,
        help_text="If true, only run rows that have at least one non-empty expected output label.",
    )
    experiment = models.ForeignKey(
        'Experiment',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='runs',
    )
    experiment_order = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Display order of this run within its parent Experiment.",
    )
    skip_rows_from_parent = models.BooleanField(
        default=False,
        help_text="If true, skip rows already processed in parent run",
    )
    rows_total = models.PositiveIntegerField(default=0)
    rows_completed = models.PositiveIntegerField(default=0)
    rows_failed = models.PositiveIntegerField(default=0)
    temperature_override = models.FloatField(null=True, blank=True)
    prompt_snapshot = models.TextField(
        blank=True,
        help_text="Full template text at time of run",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_test_runs',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    total_duration_seconds = models.FloatField(null=True, blank=True)
    total_input_tokens = models.PositiveIntegerField(default=0)
    total_output_tokens = models.PositiveIntegerField(default=0)
    error_message = models.TextField(
        blank=True,
        default="",
        help_text="Populated when the run fails unexpectedly",
    )

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Run {str(self.id)[:8]} - {self.prompt_template.name} @ {self.model_config.name}"


class SegmentSelectionMode(models.TextChoices):
    ALL = 'all', 'All rows'
    FIRST_N = 'first_n', 'First N rows'
    NEXT_N = 'next_n', 'Next N remaining rows'
    CUSTOM = 'custom', 'Specific rows / ranges'
    REMAINING = 'remaining', 'All remaining rows'
    RETRY_FAILED = 'retry_failed', 'Retry failed rows'


class TestRunSegment(models.Model):
    """One execution batch within a TestRun (initial run or later expansion)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    test_run = models.ForeignKey(
        TestRun,
        on_delete=models.CASCADE,
        related_name='segments',
    )
    sequence_number = models.PositiveIntegerField()
    selection_mode = models.CharField(
        max_length=20,
        choices=SegmentSelectionMode.choices,
        default=SegmentSelectionMode.ALL,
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
        related_name='created_run_segments',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['test_run', 'sequence_number']
        unique_together = [['test_run', 'sequence_number']]

    def __str__(self):
        return f"Run {str(self.test_run_id)[:8]} batch #{self.sequence_number} ({self.selection_mode})"


class EvalType(models.TextChoices):
    KEYWORD_MATCH = 'keyword_match', 'Keyword / phrase match'
    AI_JUDGE = 'ai_judge', 'AI judge'
    HUMAN = 'human', 'Human review'
    FIELD_MATCH = 'field_match', 'Field match (JSON output vs expected)'
    PYTHON_EVAL = 'python_eval', 'Python script'


class EvaluationConfig(models.Model):
    """An immutable revision of a reusable evaluation configuration."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    config_group = models.UUIDField(
        default=uuid.uuid4,
        editable=False,
        db_index=True,
        help_text="Stable identifier shared by every revision of this configuration.",
    )
    version_number = models.PositiveIntegerField(default=1)
    is_current = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Whether this is the newest revision in its configuration group.",
    )
    test_case = models.ForeignKey(
        TestCase,
        on_delete=models.CASCADE,
        related_name='evaluation_configs',
    )
    name = models.CharField(max_length=255)
    eval_type = models.CharField(max_length=20, choices=EvalType.choices)
    judge_prompt_template = models.TextField(
        blank=True,
        help_text="For AI judge: template with {input}, {output}, {expected} placeholders",
    )
    judge_model_config = models.ForeignKey(
        'ModelConfig',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='judge_configs',
        help_text="Which model to use as the judge",
    )
    scoring_criteria = models.JSONField(
        default=dict,
        help_text="Defines checks (keyword) or output fields (AI/human)",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_eval_configs',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['test_case', 'name']
        constraints = [
            models.UniqueConstraint(
                fields=['config_group', 'version_number'],
                name='unique_evaluation_config_revision',
            ),
        ]

    def __str__(self):
        return f"{self.name} v{self.version_number} ({self.get_eval_type_display()})"


class EvalRunStatus(models.TextChoices):
    PENDING = 'pending', 'Pending'
    IN_PROGRESS = 'in_progress', 'In progress'
    COMPLETED = 'completed', 'Completed'
    FAILED = 'failed', 'Failed'


class EvaluationRun(models.Model):
    """One execution of an evaluation config against a test run."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    evaluation_config = models.ForeignKey(
        EvaluationConfig,
        on_delete=models.CASCADE,
        related_name='evaluation_runs',
    )
    test_run = models.ForeignKey(
        TestRun,
        on_delete=models.CASCADE,
        related_name='evaluation_runs',
    )
    is_gold_standard = models.BooleanField(
        default=False,
        help_text="True if this is the authoritative human review",
    )
    status = models.CharField(
        max_length=20,
        choices=EvalRunStatus.choices,
        default=EvalRunStatus.PENDING,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_eval_runs',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Eval {str(self.id)[:8]} — {self.evaluation_config.name}"

    @property
    def results_count(self):
        return self.results.count()

    @property
    def completed_count(self):
        return self.results.count()


def _generate_share_token() -> str:
    """Return a cryptographically random URL-safe token for shared evaluation links."""
    return secrets.token_urlsafe(32)


def add_months(dt, months: int = 2):
    """Add calendar months to a datetime, clamping day to the target month's length."""
    month_index = dt.month - 1 + months
    year = dt.year + month_index // 12
    month = month_index % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def default_share_link_expiry():
    """Return the default expiry timestamp (2 calendar months from now)."""
    return add_months(timezone.now(), 2)


class EvaluationShareLink(models.Model):
    """Time-limited, unauthenticated share link for a de-identified evaluation summary."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    evaluation_run = models.ForeignKey(
        EvaluationRun,
        on_delete=models.CASCADE,
        related_name='share_links',
    )
    token = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        default=_generate_share_token,
        editable=False,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_eval_share_links',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(default=default_share_link_expiry)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Share link for Eval {str(self.evaluation_run_id)[:8]} (expires {self.expires_at:%Y-%m-%d})"

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    @property
    def is_expired(self) -> bool:
        return timezone.now() >= self.expires_at

    @property
    def is_active(self) -> bool:
        return not self.is_revoked and not self.is_expired


class AssessorType(models.TextChoices):
    AI = 'ai', 'AI'
    HUMAN = 'human', 'Human'


class EvaluationResult(models.Model):
    """Assessment of one test run result by a human or AI judge."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    evaluation_run = models.ForeignKey(
        EvaluationRun,
        on_delete=models.CASCADE,
        related_name='results',
    )
    test_run_result = models.ForeignKey(
        'TestRunResult',
        on_delete=models.CASCADE,
        related_name='evaluation_results',
    )
    assessor_type = models.CharField(max_length=10, choices=AssessorType.choices)
    assessor_id = models.CharField(max_length=255, help_text="User ID or model name")
    assessment = models.JSONField(
        default=dict,
        help_text="Scores/flags/notes — structure matches scoring_criteria",
    )
    notes = models.TextField(blank=True)
    judge_prompt_sent = models.TextField(
        blank=True,
        help_text="Exact prompt sent to the AI judge",
    )
    raw_judge_response = models.TextField(
        blank=True,
        help_text="Raw text response from the AI judge (for debugging)",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['evaluation_run', 'test_run_result__test_case_row__row_number']
        unique_together = [['evaluation_run', 'test_run_result']]

    def __str__(self):
        return f"EvalResult row {self.test_run_result.test_case_row.row_number}"


class ResultStatus(models.TextChoices):
    SUCCESS = 'success', 'Success'
    ERROR = 'error', 'Error'
    TIMEOUT = 'timeout', 'Timeout'


class TestRunResult(models.Model):
    """Result for one row in a test run."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    test_run = models.ForeignKey(
        TestRun,
        on_delete=models.CASCADE,
        related_name='results',
    )
    segment = models.ForeignKey(
        TestRunSegment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='results',
    )
    test_case_row = models.ForeignKey(
        TestCaseRow,
        on_delete=models.CASCADE,
        related_name='run_results',
    )
    prompt_sent = models.TextField()
    raw_response = models.TextField(blank=True)
    response_parsed = models.JSONField(null=True, blank=True)
    latency_ms = models.PositiveIntegerField(null=True, blank=True)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    attachment_metadata = models.JSONField(
        default=list,
        blank=True,
        help_text="Attachment paths, checksums, MIME types, and delivery strategy.",
    )
    status = models.CharField(
        max_length=20,
        choices=ResultStatus.choices,
        default=ResultStatus.SUCCESS,
    )
    error_message = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['test_run', 'test_case_row__row_number']
        unique_together = [['test_run', 'test_case_row']]

    def __str__(self):
        return f"Result row {self.test_case_row.row_number} - {self.status}"


class Experiment(models.Model):
    """A named batch of (prompt_template, model_config) TestRuns on one dataset version."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    test_case_version = models.ForeignKey(
        TestCaseVersion,
        on_delete=models.CASCADE,
        related_name='experiments',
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
        related_name='auto_experiments',
        help_text="Optional immutable EvaluationConfig revision automatically run on each child run upon completion.",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_experiments',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.name
