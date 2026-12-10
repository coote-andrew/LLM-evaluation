"""
Core app tests.

Consolidated here to avoid unittest discovery conflicts with core/tests/ package.
"""

import csv
import io
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase
from django.test import TestCase as DjangoTestCase
from django.test import TransactionTestCase
from django.urls import reverse

from core.models import (
    AuthType,
    AssessorType,
    EvalRunStatus,
    EvalType,
    EvaluationConfig,
    EvaluationResult,
    EvaluationRun,
    ModelConfig,
    PromptTemplate,
    Provider,
    ResponseFormat,
    ResultStatus,
    RunStatus,
    ProjectShare,
    ShareRole,
    TestCase,
    TestCaseRow,
    TestCaseVersion,
    TestRun,
    TestRunResult,
    UserProfile,
    Visibility,
)
from core.views.cases import RECENT_RUNS_ON_PROJECT
from core.forms import TestRunCreateForm
from core.services.csv_parser import group_rows, parse_csv, parse_excel, parse_upload
from core.services.llm_client import (
    _build_auth_headers,
    _build_openai_compatible_url,
    _strip_think_tags,
)
from core.services.prompt_builder import build_prompt, get_placeholder_names, validate_template
from core.views.evaluations import compute_sens_spec, _ground_truth_positive

User = get_user_model()


# --- CSV Parser tests ---


class ParseCSVTests(DjangoTestCase):
    def test_parses_input_output_columns(self):
        content = "input_text,output_label\nhello,positive\ngoodbye,negative\n"
        result = parse_csv(content)
        self.assertEqual(result["column_names"], ["input_text", "output_label"])
        self.assertEqual(result["input_columns"], ["input_text"])
        self.assertEqual(result["output_columns"], ["output_label"])
        self.assertEqual(result["row_count"], 2)
        self.assertEqual(len(result["rows"]), 2)
        self.assertEqual(result["rows"][0]["input_fields"], {"input_text": "hello"})
        self.assertEqual(result["rows"][0]["expected_output_fields"], {"output_label": "positive"})

    def test_accepts_bytes(self):
        content = b"input_x\nval1\n"
        result = parse_csv(content)
        self.assertEqual(result["input_columns"], ["input_x"])
        self.assertEqual(result["rows"][0]["input_fields"], {"input_x": "val1"})

    def test_handles_empty_file(self):
        content = "input_x\n"
        result = parse_csv(content)
        self.assertEqual(result["row_count"], 0)
        self.assertEqual(result["rows"], [])

    def test_strips_whitespace_from_column_names(self):
        # CSV exported with spaces after commas, e.g. "input_unit, input_csn, ..."
        content = "input_unit, input_csn, input_notetext\nGastro,97333199,Some note\n"
        result = parse_csv(content)
        self.assertEqual(
            sorted(result["input_columns"]),
            ["input_csn", "input_notetext", "input_unit"],
        )
        self.assertEqual(result["rows"][0]["input_fields"]["input_csn"], "97333199")
        self.assertEqual(result["rows"][0]["input_fields"]["input_notetext"], "Some note")


class ParseUploadTests(DjangoTestCase):
    def test_csv_extension(self):
        content = b"input_a,output_b\na,b\n"
        result = parse_upload(content, "test.csv")
        self.assertEqual(result["input_columns"], ["input_a"])
        self.assertEqual(result["row_count"], 1)

    def test_xlsx_extension(self):
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(["input_x", "output_y"])
        ws.append(["data1", "label1"])
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        result = parse_upload(buf.getvalue(), "test.xlsx")
        self.assertEqual(result["input_columns"], ["input_x"])
        self.assertGreaterEqual(result["row_count"], 1)


# --- Grouped upload tests ---


class GroupRowsTests(DjangoTestCase):
    """Tests for group_rows() and parse_upload() grouped mode."""

    # Helpers

    def _flat_rows(self, data):
        """Build a flat row list from a list of input_fields dicts."""
        return [
            {"row_number": i + 1, "input_fields": fields, "expected_output_fields": {}}
            for i, fields in enumerate(data)
        ]

    def _flat_rows_with_output(self, data):
        return [
            {
                "row_number": i + 1,
                "input_fields": fields["input"],
                "expected_output_fields": fields["output"],
            }
            for i, fields in enumerate(data)
        ]

    # group_rows() unit tests

    def test_groups_two_admissions(self):
        rows = self._flat_rows([
            {"input_csn": "111", "input_note_date": "2026-01-01", "input_note_text": "First"},
            {"input_csn": "111", "input_note_date": "2026-01-02", "input_note_text": "Second"},
            {"input_csn": "222", "input_note_date": "2026-01-10", "input_note_text": "Only"},
        ])
        result = group_rows(rows, ["input_csn"])
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["input_fields"]["input_csn"], "111")
        self.assertEqual(len(result[0]["input_fields"]["input_notes"]), 2)
        self.assertEqual(result[1]["input_fields"]["input_csn"], "222")
        self.assertEqual(len(result[1]["input_fields"]["input_notes"]), 1)

    def test_row_numbers_are_sequential(self):
        rows = self._flat_rows([
            {"input_csn": "A", "input_text": "x"},
            {"input_csn": "B", "input_text": "y"},
            {"input_csn": "C", "input_text": "z"},
        ])
        result = group_rows(rows, ["input_csn"])
        self.assertEqual([r["row_number"] for r in result], [1, 2, 3])

    def test_sort_within_group(self):
        rows = self._flat_rows([
            {"input_csn": "111", "input_note_date": "2026-01-03", "input_note_text": "Third"},
            {"input_csn": "111", "input_note_date": "2026-01-01", "input_note_text": "First"},
            {"input_csn": "111", "input_note_date": "2026-01-02", "input_note_text": "Second"},
        ])
        result = group_rows(rows, ["input_csn"], sort_by_col="input_note_date")
        notes = result[0]["input_fields"]["input_notes"]
        self.assertEqual([n["input_note_date"] for n in notes], ["2026-01-01", "2026-01-02", "2026-01-03"])

    def test_single_note_admission(self):
        rows = self._flat_rows([
            {"input_csn": "999", "input_note_text": "Solo note"},
        ])
        result = group_rows(rows, ["input_csn"])
        self.assertEqual(len(result), 1)
        self.assertEqual(len(result[0]["input_fields"]["input_notes"]), 1)

    def test_composite_group_key(self):
        rows = self._flat_rows([
            {"input_csn": "111", "input_unit": "ICU", "input_note_text": "A"},
            {"input_csn": "111", "input_unit": "ICU", "input_note_text": "B"},
            {"input_csn": "111", "input_unit": "Ward", "input_note_text": "C"},
        ])
        result = group_rows(rows, ["input_csn", "input_unit"])
        self.assertEqual(len(result), 2)

    def test_static_fields_not_in_notes(self):
        rows = self._flat_rows([
            {"input_csn": "111", "input_admission_date": "2026-01-01", "input_note_text": "A"},
            {"input_csn": "111", "input_admission_date": "2026-01-01", "input_note_text": "B"},
        ])
        result = group_rows(rows, ["input_csn", "input_admission_date"])
        fields = result[0]["input_fields"]
        self.assertIn("input_csn", fields)
        self.assertIn("input_admission_date", fields)
        for note in fields["input_notes"]:
            self.assertNotIn("input_csn", note)
            self.assertNotIn("input_admission_date", note)

    def test_missing_sort_column_falls_back_gracefully(self):
        rows = self._flat_rows([
            {"input_csn": "111", "input_note_date": "", "input_note_text": "A"},
            {"input_csn": "111", "input_note_date": "2026-01-01", "input_note_text": "B"},
        ])
        result = group_rows(rows, ["input_csn"], sort_by_col="input_note_date")
        self.assertEqual(len(result[0]["input_fields"]["input_notes"]), 2)

    def test_expected_output_taken_from_first_row(self):
        rows = self._flat_rows_with_output([
            {"input": {"input_csn": "111", "input_note_text": "A"}, "output": {"output_summary": "gold"}},
            {"input": {"input_csn": "111", "input_note_text": "B"}, "output": {"output_summary": "ignored"}},
        ])
        result = group_rows(rows, ["input_csn"])
        self.assertEqual(result[0]["expected_output_fields"], {"output_summary": "gold"})

    def test_insertion_order_preserved(self):
        rows = self._flat_rows([
            {"input_csn": "Z", "input_note_text": "z"},
            {"input_csn": "A", "input_note_text": "a"},
            {"input_csn": "M", "input_note_text": "m"},
        ])
        result = group_rows(rows, ["input_csn"])
        self.assertEqual([r["input_fields"]["input_csn"] for r in result], ["Z", "A", "M"])

    # parse_upload() integration tests for grouped mode

    def test_parse_upload_flat_mode_unchanged(self):
        content = b"input_csn,input_note_text,output_label\n111,Hello,pos\n"
        result = parse_upload(content, "test.csv")
        self.assertEqual(result["input_columns"], ["input_csn", "input_note_text"])
        self.assertEqual(result["row_count"], 1)
        self.assertEqual(result["rows"][0]["input_fields"], {"input_csn": "111", "input_note_text": "Hello"})

    def test_parse_upload_grouped_csv(self):
        content = (
            b"input_csn,input_admission_date,input_note_date,input_note_text\n"
            b"111,2026-01-01,2026-01-01,First\n"
            b"111,2026-01-01,2026-01-02,Second\n"
            b"222,2026-01-10,2026-01-10,Only\n"
        )
        result = parse_upload(content, "test.csv", group_by_columns=["input_csn", "input_admission_date"])
        self.assertEqual(result["row_count"], 2)
        self.assertIn("input_notes", result["input_columns"])
        self.assertEqual(result["rows"][0]["input_fields"]["input_csn"], "111")
        self.assertEqual(len(result["rows"][0]["input_fields"]["input_notes"]), 2)

    def test_parse_upload_grouped_xlsx(self):
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(["input_csn", "input_note_text"])
        ws.append(["111", "A"])
        ws.append(["111", "B"])
        ws.append(["222", "C"])
        buf = BytesIO()
        wb.save(buf)
        result = parse_upload(buf.getvalue(), "test.xlsx", group_by_columns=["input_csn"])
        self.assertEqual(result["row_count"], 2)
        self.assertEqual(len(result["rows"][0]["input_fields"]["input_notes"]), 2)

    def test_parse_upload_grouped_with_sort(self):
        content = (
            b"input_csn,input_note_date,input_note_text\n"
            b"111,2026-01-03,Third\n"
            b"111,2026-01-01,First\n"
            b"111,2026-01-02,Second\n"
        )
        result = parse_upload(
            content, "test.csv",
            group_by_columns=["input_csn"],
            sort_by_column="input_note_date",
        )
        notes = result["rows"][0]["input_fields"]["input_notes"]
        self.assertEqual([n["input_note_date"] for n in notes], ["2026-01-01", "2026-01-02", "2026-01-03"])

    def test_parse_upload_grouped_column_names_reflect_grouped_schema(self):
        content = b"input_csn,input_note_text,output_summary\n111,A,gold\n"
        result = parse_upload(content, "test.csv", group_by_columns=["input_csn"])
        self.assertIn("input_notes", result["input_columns"])
        self.assertIn("input_notes", result["column_names"])
        self.assertIn("output_summary", result["column_names"])
        self.assertNotIn("input_note_text", result["input_columns"])


# --- Prompt builder tests ---


class BuildPromptTests(DjangoTestCase):
    def test_replaces_placeholders(self):
        template = "Extract from: {input_text}"
        fields = {"input_text": "hello world"}
        self.assertEqual(build_prompt(template, fields), "Extract from: hello world")

    def test_multiple_placeholders(self):
        template = "{input_a} and {input_b}"
        fields = {"input_a": "A", "input_b": "B"}
        self.assertEqual(build_prompt(template, fields), "A and B")

    def test_list_value_serialised_as_json(self):
        template = "Notes: {input_notes}"
        notes = [{"note_date": "2026-01-01", "note_text": "Stable"}]
        result = build_prompt(template, {"input_notes": notes})
        import json
        self.assertEqual(result, f"Notes: {json.dumps(notes)}")

    def test_dict_value_serialised_as_json(self):
        template = "Data: {input_data}"
        data = {"key": "value"}
        result = build_prompt(template, {"input_data": data})
        import json
        self.assertEqual(result, f"Data: {json.dumps(data)}")

    def test_brace_characters_in_note_text_do_not_crash(self):
        template = "Notes: {input_notes}"
        notes = [{"note_text": "BP {systolic}/{diastolic} mmHg — review {plan}"}]
        result = build_prompt(template, {"input_notes": notes})
        self.assertIn("systolic", result)

    def test_plain_string_fields_unchanged(self):
        template = "{input_question}"
        fields = {"input_question": "What is the diagnosis?"}
        self.assertEqual(build_prompt(template, fields), "What is the diagnosis?")


class ValidateTemplateTests(DjangoTestCase):
    def test_valid_when_all_placeholders_in_columns(self):
        valid, missing = validate_template("Hello {input_x}", ["input_x"])
        self.assertTrue(valid)
        self.assertEqual(missing, [])

    def test_invalid_when_missing_column(self):
        valid, missing = validate_template("Hello {input_x} {input_y}", ["input_x"])
        self.assertFalse(valid)
        self.assertIn("input_y", missing)


class GetPlaceholderNamesTests(DjangoTestCase):
    def test_extracts_names(self):
        names = get_placeholder_names("A {x} B {y} C")
        self.assertEqual(names, {"x", "y"})


# --- Model tests ---


class TestCaseModelTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="testuser", password="testpass123")

    def test_create_test_case(self):
        tc = TestCase.objects.create(name="ED Extraction", description="Test", created_by=self.user)
        self.assertEqual(tc.name, "ED Extraction")
        self.assertIsNotNone(tc.id)

    def test_create_version_with_rows(self):
        tc = TestCase.objects.create(name="TC1", created_by=self.user)
        v = TestCaseVersion.objects.create(
            test_case=tc,
            version_number=1,
            original_filename="data.csv",
            column_names=["input_text", "output_label"],
            input_columns=["input_text"],
            output_columns=["output_label"],
            row_count=2,
            uploaded_by=self.user,
        )
        TestCaseRow.objects.create(
            version=v,
            row_number=1,
            input_fields={"input_text": "hello"},
            expected_output_fields={"output_label": "pos"},
        )
        self.assertEqual(v.rows.count(), 1)


class ModelConfigTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="testuser", password="testpass123")

    def test_create_model_config(self):
        mc = ModelConfig.objects.create(
            name="GPT-4",
            provider=Provider.OPENAI,
            model_name="gpt-4",
            api_key="sk-test",
            created_by=self.user,
        )
        self.assertEqual(mc.provider, Provider.OPENAI)
        self.assertEqual(mc.auth_type, AuthType.API_KEY)
        self.assertTrue(mc.is_active)

    def test_create_azure_app_registration_config(self):
        mc = ModelConfig.objects.create(
            name="Azure GPT",
            provider=Provider.AZURE_OPENAI,
            auth_type=AuthType.AZURE_CLIENT_SECRET,
            api_endpoint="https://example.openai.azure.com/openai/deployments/gpt-4",
            model_name="gpt-4",
            azure_tenant_id="72f988bf-86f1-41af-91ab-2d7cd011db47",
            azure_client_id="11111111-2222-3333-4444-555555555555",
            azure_client_secret="super-secret",
            created_by=self.user,
        )

        mc.refresh_from_db()
        self.assertEqual(mc.auth_type, AuthType.AZURE_CLIENT_SECRET)
        self.assertEqual(mc.azure_client_secret, "super-secret")


class TestRunModelTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="testuser", password="testpass123")
        self.tc = TestCase.objects.create(name="TC", created_by=self.user)
        self.v = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="x.csv",
            column_names=[],
            input_columns=[],
            output_columns=[],
            row_count=0,
            uploaded_by=self.user,
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="P1",
            template_text="{input_x}",
            response_format=ResponseFormat.FREE_TEXT,
            created_by=self.user,
        )
        self.mc = ModelConfig.objects.create(
            name="M1",
            provider=Provider.LOCAL,
            model_name="llama",
            created_by=self.user,
        )

    def test_create_test_run(self):
        run = TestRun.objects.create(
            test_case_version=self.v,
            prompt_template=self.pt,
            model_config=self.mc,
            prompt_snapshot=self.pt.template_text,
            created_by=self.user,
        )
        self.assertEqual(run.status, RunStatus.PENDING)
        self.assertIsNotNone(run.id)


# --- View tests ---


class DashboardViewTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="testuser", password="testpass123")

    def test_redirects_to_login_when_anonymous(self):
        response = self.client.get(reverse("core:dashboard"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.url)

    def test_shows_dashboard_when_authenticated(self):
        self.client.login(username="testuser", password="testpass123")
        response = self.client.get(reverse("core:dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Cicada")


class HomeViewTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="testuser", password="testpass123")

    def test_public_landing_when_anonymous(self):
        response = self.client.get(reverse("core:home"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Cicada")
        self.assertContains(response, "Clinical Informatics Centre AI-Driven Analysis")
        self.assertContains(response, "What it does")
        self.assertContains(response, "Sign in")
        self.assertNotContains(response, 'href="/test-cases/"')

    def test_landing_shows_dashboard_cta_when_authenticated(self):
        self.client.login(username="testuser", password="testpass123")
        response = self.client.get(reverse("core:home"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Go to dashboard")

    def test_login_redirects_to_dashboard(self):
        response = self.client.post(reverse("login"), {
            "username": "testuser",
            "password": "testpass123",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("core:dashboard"))


class RegisterViewTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="existing", password="testpass123")
        self.superuser = User.objects.create_superuser(
            username="admin",
            password="adminpass123",
            email="admin@example.com",
        )
        self.url = reverse("core:register")

    def test_redirects_to_login_when_anonymous(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.url)

    def test_shows_form_when_superuser(self):
        self.client.login(username="admin", password="adminpass123")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Create Account")

    def test_rejects_regular_authenticated_user(self):
        self.client.login(username="existing", password="testpass123")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 403)

    def test_creates_user_without_switching_superuser_session(self):
        self.client.login(username="admin", password="adminpass123")
        response = self.client.post(self.url, {
            "username": "newuser",
            "password1": "strongpass99",
            "password2": "strongpass99",
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(User.objects.filter(username="newuser").exists())
        self.assertEqual(
            int(self.client.session["_auth_user_id"]),
            self.superuser.pk,
        )

    def test_creates_temporary_password_user_without_logging_in_as_them(self):
        self.client.login(username="admin", password="adminpass123")
        response = self.client.post(self.url, {
            "username": "reviewer",
            "password1": "TempPass123!",
            "password2": "TempPass123!",
            "must_change_password": "on",
        })
        self.assertEqual(response.status_code, 302)
        reviewer = User.objects.get(username="reviewer")
        self.assertTrue(reviewer.profile.must_change_password)
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.superuser.pk)

    def test_rejects_duplicate_username(self):
        self.client.login(username="admin", password="adminpass123")
        response = self.client.post(self.url, {
            "username": "existing",
            "password1": "strongpass99",
            "password2": "strongpass99",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already taken")

    def test_rejects_mismatched_passwords(self):
        self.client.login(username="admin", password="adminpass123")
        response = self.client.post(self.url, {
            "username": "brandnew",
            "password1": "strongpass99",
            "password2": "different99",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "do not match")


class ForcedPasswordChangeTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="reviewer", password="TempPass123!")
        UserProfile.objects.update_or_create(
            user=self.user,
            defaults={"must_change_password": True},
        )

    def test_login_redirects_flagged_user_to_password_change_with_next(self):
        next_url = reverse("core:dashboard")
        response = self.client.post(reverse("login"), {
            "username": "reviewer",
            "password": "TempPass123!",
            "next": next_url,
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse("password_change")))
        self.assertIn("next=%2Fdashboard%2F", response.url)

    def test_flagged_user_is_blocked_from_app_until_password_changed(self):
        self.client.login(username="reviewer", password="TempPass123!")
        response = self.client.get(reverse("core:dashboard"))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse("password_change")))

    def test_password_change_clears_flag_and_redirects_to_shared_page(self):
        shared_url = "/evaluations/00000000-0000-0000-0000-000000000000/review/?row=3"
        self.client.login(username="reviewer", password="TempPass123!")
        response = self.client.post(reverse("password_change"), {
            "old_password": "TempPass123!",
            "new_password1": "NewStrongPass123!",
            "new_password2": "NewStrongPass123!",
            "next": shared_url,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, shared_url)
        self.user.profile.refresh_from_db()
        self.assertFalse(self.user.profile.must_change_password)


class TestCaseListViewTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="testuser", password="testpass123")

    def test_requires_login(self):
        response = self.client.get(reverse("core:testcase_list"))
        self.assertEqual(response.status_code, 302)

    def test_shows_list_when_authenticated(self):
        self.client.login(username="testuser", password="testpass123")
        response = self.client.get(reverse("core:testcase_list"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Projects")


class PromptTemplateFormViewTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="testuser", password="testpass123")
        self.tc = TestCase.objects.create(name="My TC", created_by=self.user)
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="data.csv",
            column_names=["input_question", "input_context", "output_answer"],
            input_columns=["input_question", "input_context"],
            output_columns=["output_answer"],
            row_count=2,
            uploaded_by=self.user,
        )
        self.client.login(username="testuser", password="testpass123")

    def test_create_view_shows_input_columns(self):
        url = reverse("core:prompttemplate_create", kwargs={"test_case_id": self.tc.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("input_columns", response.context)
        self.assertEqual(response.context["input_columns"], ["input_question", "input_context"])
        self.assertContains(response, "{input_question}")
        self.assertContains(response, "{input_context}")

    def test_create_view_no_columns_when_no_version(self):
        tc2 = TestCase.objects.create(name="Empty TC", created_by=self.user)
        url = reverse("core:prompttemplate_create", kwargs={"test_case_id": tc2.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["input_columns"], [])

    def test_edit_view_shows_input_columns(self):
        pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="My Prompt",
            template_text="{input_question}",
            response_format=ResponseFormat.FREE_TEXT,
            created_by=self.user,
        )
        url = reverse("core:prompttemplate_edit", kwargs={"pk": pt.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("input_columns", response.context)
        self.assertEqual(response.context["input_columns"], ["input_question", "input_context"])
        self.assertContains(response, "{input_question}")
        self.assertContains(response, "{input_context}")


# --- LLM client URL / auth header tests ---


class LLMClientURLTests(DjangoTestCase):
    """Unit tests for _build_openai_compatible_url — no network calls needed."""

    # --- OpenAI ---

    def test_openai_no_base(self):
        url = _build_openai_compatible_url(Provider.OPENAI, "")
        self.assertEqual(url, "https://api.openai.com/v1/chat/completions")

    def test_openai_base_without_v1(self):
        url = _build_openai_compatible_url(Provider.OPENAI, "https://api.openai.com")
        self.assertEqual(url, "https://api.openai.com/v1/chat/completions")

    def test_openai_base_with_v1(self):
        url = _build_openai_compatible_url(Provider.OPENAI, "https://api.openai.com/v1")
        self.assertEqual(url, "https://api.openai.com/v1/chat/completions")

    def test_openai_base_already_full(self):
        url = _build_openai_compatible_url(Provider.OPENAI, "https://api.openai.com/v1/chat/completions")
        self.assertEqual(url, "https://api.openai.com/v1/chat/completions")

    def test_openai_trailing_slash_stripped(self):
        url = _build_openai_compatible_url(Provider.OPENAI, "https://api.openai.com/v1/")
        self.assertEqual(url, "https://api.openai.com/v1/chat/completions")

    # --- Azure OpenAI (classic deployment) ---

    def test_azure_openai_deployment_url(self):
        base = "https://myresource.openai.azure.com/openai/deployments/my-gpt4"
        url = _build_openai_compatible_url(Provider.AZURE_OPENAI, base)
        self.assertEqual(url, f"{base}/chat/completions")

    def test_azure_openai_already_full(self):
        full = "https://myresource.openai.azure.com/openai/deployments/my-gpt4/chat/completions"
        url = _build_openai_compatible_url(Provider.AZURE_OPENAI, full)
        self.assertEqual(url, full)

    def test_azure_openai_trailing_slash_stripped(self):
        base = "https://myresource.openai.azure.com/openai/deployments/my-gpt4/"
        url = _build_openai_compatible_url(Provider.AZURE_OPENAI, base)
        self.assertEqual(url, "https://myresource.openai.azure.com/openai/deployments/my-gpt4/chat/completions")

    # --- Azure AI Foundry ---

    def test_azure_foundry_resource_root(self):
        base = "https://myresource.openai.azure.com"
        url = _build_openai_compatible_url(Provider.AZURE_AI_FOUNDRY, base)
        self.assertEqual(url, "https://myresource.openai.azure.com/openai/v1/chat/completions")

    def test_azure_foundry_cognitive_services_root(self):
        base = "https://westus.api.cognitive.microsoft.com"
        url = _build_openai_compatible_url(Provider.AZURE_AI_FOUNDRY, base)
        self.assertEqual(url, "https://westus.api.cognitive.microsoft.com/openai/v1/chat/completions")

    def test_azure_foundry_with_openai_v1_suffix(self):
        base = "https://myresource.openai.azure.com/openai/v1"
        url = _build_openai_compatible_url(Provider.AZURE_AI_FOUNDRY, base)
        self.assertEqual(url, "https://myresource.openai.azure.com/openai/v1/chat/completions")

    def test_azure_foundry_with_openai_suffix(self):
        base = "https://myresource.openai.azure.com/openai"
        url = _build_openai_compatible_url(Provider.AZURE_AI_FOUNDRY, base)
        self.assertEqual(url, "https://myresource.openai.azure.com/openai/v1/chat/completions")

    def test_azure_foundry_already_full(self):
        full = "https://myresource.openai.azure.com/openai/v1/chat/completions"
        url = _build_openai_compatible_url(Provider.AZURE_AI_FOUNDRY, full)
        self.assertEqual(url, full)

    # --- vLLM ---

    def test_vllm_host_only(self):
        url = _build_openai_compatible_url(Provider.VLLM, "http://localhost:8000")
        self.assertEqual(url, "http://localhost:8000/v1/chat/completions")

    def test_vllm_with_v1_base(self):
        url = _build_openai_compatible_url(Provider.VLLM, "http://localhost:8000/v1")
        self.assertEqual(url, "http://localhost:8000/v1/chat/completions")

    def test_vllm_remote_host(self):
        url = _build_openai_compatible_url(Provider.VLLM, "https://vllm.internal:8080")
        self.assertEqual(url, "https://vllm.internal:8080/v1/chat/completions")

    def test_vllm_trailing_slash(self):
        url = _build_openai_compatible_url(Provider.VLLM, "http://localhost:8000/")
        self.assertEqual(url, "http://localhost:8000/v1/chat/completions")

    # --- Local / Custom ---

    def test_local_ollama_style(self):
        url = _build_openai_compatible_url(Provider.LOCAL, "http://localhost:11434")
        self.assertEqual(url, "http://localhost:11434/v1/chat/completions")

    def test_custom_with_v1(self):
        url = _build_openai_compatible_url(Provider.CUSTOM, "http://myserver/v1")
        self.assertEqual(url, "http://myserver/v1/chat/completions")


class LLMClientAuthHeaderTests(DjangoTestCase):
    """Unit tests for _build_auth_headers."""

    def test_openai_uses_bearer(self):
        headers = _build_auth_headers(Provider.OPENAI, "sk-abc")
        self.assertEqual(headers["Authorization"], "Bearer sk-abc")
        self.assertNotIn("api-key", headers)

    def test_azure_openai_uses_api_key_header(self):
        headers = _build_auth_headers(Provider.AZURE_OPENAI, "my-azure-key")
        self.assertEqual(headers["api-key"], "my-azure-key")
        self.assertNotIn("Authorization", headers)

    def test_azure_foundry_uses_api_key_header(self):
        headers = _build_auth_headers(Provider.AZURE_AI_FOUNDRY, "my-foundry-key")
        self.assertEqual(headers["api-key"], "my-foundry-key")
        self.assertNotIn("Authorization", headers)

    def test_vllm_uses_bearer(self):
        headers = _build_auth_headers(Provider.VLLM, "token-123")
        self.assertEqual(headers["Authorization"], "Bearer token-123")
        self.assertNotIn("api-key", headers)

    def test_local_uses_bearer(self):
        headers = _build_auth_headers(Provider.LOCAL, "ollama-key")
        self.assertEqual(headers["Authorization"], "Bearer ollama-key")

    def test_no_key_omits_auth(self):
        headers = _build_auth_headers(Provider.OPENAI, "")
        self.assertNotIn("Authorization", headers)
        self.assertNotIn("api-key", headers)

    def test_content_type_always_set(self):
        for provider in Provider.values:
            with self.subTest(provider=provider):
                headers = _build_auth_headers(provider, "key")
                self.assertEqual(headers["Content-Type"], "application/json")


class LLMClientRequestPayloadTests(SimpleTestCase):
    """Request payloads include provider-specific extensions only where supported."""

    def _post_payload(self, provider):
        from unittest.mock import MagicMock

        from core.services.llm_client import _call_openai_compatible

        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {},
        }
        client = MagicMock()
        client.post.return_value = response

        _call_openai_compatible(
            client=client,
            provider=provider,
            url="https://example.test/openai/v1",
            api_key="key",
            model_name="test-model",
            prompt="hello",
            temperature=0.0,
            max_tokens=100,
        )
        return client.post.call_args.kwargs["json"]

    def test_azure_foundry_omits_vllm_template_options(self):
        payload = self._post_payload(Provider.AZURE_AI_FOUNDRY)

        self.assertNotIn("chat_template_kwargs", payload)

    def test_vllm_includes_template_options(self):
        payload = self._post_payload(Provider.VLLM)

        self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": False})


class LLMClientNetworkErrorTests(DjangoTestCase):
    """Network failures should be recorded as model-call errors."""

    def test_azure_connect_error_returns_error_result(self):
        from unittest.mock import patch

        import httpx

        from core.services.llm_client import call_llm

        user = User.objects.create_user(username="network", password="testpass123")
        mc = ModelConfig.objects.create(
            name="Azure Network",
            provider=Provider.AZURE_OPENAI,
            auth_type=AuthType.API_KEY,
            api_endpoint="https://example.openai.azure.com/openai/deployments/gpt-4",
            api_key="azure-api-key",
            model_name="gpt-4",
            created_by=user,
        )

        with patch("httpx.Client") as mock_client_cls:
            client = mock_client_cls.return_value.__enter__.return_value
            client.post.side_effect = httpx.ConnectError("[Errno 113] No route to host")

            result = call_llm(mc, prompt="hi")

        self.assertEqual(result["text"], "")
        self.assertEqual(result["input_tokens"], 0)
        self.assertEqual(result["output_tokens"], 0)
        self.assertIn("Connection error calling", result["error"])
        self.assertIn("[Errno 113] No route to host", result["error"])


class LLMClientAzureClientSecretAuthTests(DjangoTestCase):
    """Azure app registration auth exchanges credentials for a bearer token."""

    def setUp(self):
        self.user = User.objects.create_user(username="azureclient", password="testpass123")
        self.mc = ModelConfig.objects.create(
            name="Azure App Registration",
            provider=Provider.AZURE_OPENAI,
            auth_type=AuthType.AZURE_CLIENT_SECRET,
            api_endpoint="https://example.openai.azure.com/openai/deployments/gpt-4",
            model_name="gpt-4",
            azure_tenant_id="72f988bf-86f1-41af-91ab-2d7cd011db47",
            azure_client_id="11111111-2222-3333-4444-555555555555",
            azure_client_secret="client-secret",
            created_by=self.user,
        )

    def test_call_llm_uses_bearer_token_for_azure_app_registration(self):
        from unittest.mock import MagicMock, patch
        from core.services.llm_client import _AZURE_TOKEN_CACHE, call_llm

        _AZURE_TOKEN_CACHE.clear()
        token_response = MagicMock()
        token_response.status_code = 200
        token_response.json.return_value = {
            "access_token": "entra-token",
            "expires_in": 3600,
        }
        token_response.text = ""

        chat_response = MagicMock()
        chat_response.status_code = 200
        chat_response.json.return_value = {
            "choices": [{"message": {"content": "hello"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2},
        }
        chat_response.headers = {}

        with patch("httpx.Client") as mock_client_cls:
            client = MagicMock()
            client.post.side_effect = [token_response, chat_response]
            mock_client_cls.return_value.__enter__.return_value = client

            result = call_llm(self.mc, prompt="hi")

        self.assertIsNone(result.get("error"))
        self.assertEqual(result["text"], "hello")
        self.assertEqual(client.post.call_count, 2)

        token_call = client.post.call_args_list[0]
        self.assertEqual(
            token_call.args[0],
            "https://login.microsoftonline.com/72f988bf-86f1-41af-91ab-2d7cd011db47/oauth2/v2.0/token",
        )
        self.assertEqual(token_call.kwargs["data"]["grant_type"], "client_credentials")
        self.assertEqual(token_call.kwargs["data"]["client_id"], self.mc.azure_client_id)
        self.assertEqual(token_call.kwargs["data"]["client_secret"], "client-secret")

        chat_call = client.post.call_args_list[1]
        self.assertEqual(chat_call.kwargs["headers"]["Authorization"], "Bearer entra-token")
        self.assertNotIn("api-key", chat_call.kwargs["headers"])

    def test_token_failure_returns_error(self):
        from unittest.mock import MagicMock, patch
        from core.services.llm_client import _AZURE_TOKEN_CACHE, call_llm

        _AZURE_TOKEN_CACHE.clear()
        token_response = MagicMock()
        token_response.status_code = 401
        token_response.text = "bad credentials"

        with patch("httpx.Client") as mock_client_cls:
            client = MagicMock()
            client.post.return_value = token_response
            mock_client_cls.return_value.__enter__.return_value = client

            result = call_llm(self.mc, prompt="hi")

        self.assertIn("Azure token request failed 401", result["error"])
        self.assertEqual(client.post.call_count, 1)


# --- Export view tests ---


class _ExportFixtureMixin:
    """Shared setup for export view tests."""

    def _make_fixtures(self):
        self.user = User.objects.create_user(username="exportuser", password="testpass123")
        self.tc = TestCase.objects.create(name="Export TC", created_by=self.user)
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="data.csv",
            column_names=["input_text", "output_label"],
            input_columns=["input_text"],
            output_columns=["output_label"],
            row_count=2,
            uploaded_by=self.user,
        )
        self.row1 = TestCaseRow.objects.create(
            version=self.version,
            row_number=1,
            input_fields={"input_text": "hello"},
            expected_output_fields={"output_label": "pos"},
        )
        self.row2 = TestCaseRow.objects.create(
            version=self.version,
            row_number=2,
            input_fields={"input_text": "goodbye"},
            expected_output_fields={"output_label": "neg"},
        )
        self.mc = ModelConfig.objects.create(
            name="M1", provider=Provider.LOCAL, model_name="llama", created_by=self.user
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="P1",
            template_text="{input_text}",
            response_format=ResponseFormat.FREE_TEXT,
            created_by=self.user,
        )
        self.run = TestRun.objects.create(
            test_case_version=self.version,
            prompt_template=self.pt,
            model_config=self.mc,
            prompt_snapshot=self.pt.template_text,
            rows_total=2,
            created_by=self.user,
        )
        self.result1 = TestRunResult.objects.create(
            test_run=self.run,
            test_case_row=self.row1,
            prompt_sent="hello",
            raw_response="positive",
            status="success",
            latency_ms=100,
            input_tokens=5,
            output_tokens=3,
        )
        self.result2 = TestRunResult.objects.create(
            test_run=self.run,
            test_case_row=self.row2,
            prompt_sent="goodbye",
            raw_response="negative",
            status="success",
            latency_ms=120,
            input_tokens=5,
            output_tokens=3,
        )


class ExportTestRunViewTests(_ExportFixtureMixin, DjangoTestCase):
    def setUp(self):
        self._make_fixtures()
        self.client.login(username="exportuser", password="testpass123")

    def _load_wb(self, response):
        from openpyxl import load_workbook

        return load_workbook(io.BytesIO(response.content), data_only=False)

    def _info_map(self, wb):
        ws = wb["Export Info"]
        rows = list(ws.iter_rows(values_only=True))
        return {row[0]: row[1] for row in rows[1:] if row and row[0]}

    def test_requires_login(self):
        self.client.logout()
        url = reverse("core:testrun_export", kwargs={"pk": self.run.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.url)

    def test_returns_xlsx_attachment(self):
        url = reverse("core:testrun_export", kwargs={"pk": self.run.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn(".xlsx", response["Content-Disposition"])
        wb = self._load_wb(response)
        self.assertEqual(wb.sheetnames, ["Results", "Export Info"])

    def test_xlsx_header_contains_required_columns(self):
        url = reverse("core:testrun_export", kwargs={"pk": self.run.pk})
        response = self.client.get(url)
        wb = self._load_wb(response)
        header = list(next(wb["Results"].iter_rows(values_only=True)))
        self.assertIn("row_number", header)
        self.assertIn("test_run_id", header)
        self.assertIn("model", header)
        self.assertIn("prompt_template", header)
        self.assertIn("input_text", header)
        self.assertIn("output_label", header)
        self.assertNotIn("input_input_text", header)
        self.assertNotIn("expected_output_label", header)
        self.assertIn("prompt_sent", header)
        self.assertIn("raw_response", header)
        self.assertIn("status", header)

    def test_xlsx_row_count_and_data_values(self):
        url = reverse("core:testrun_export", kwargs={"pk": self.run.pk})
        response = self.client.get(url)
        wb = self._load_wb(response)
        rows = list(wb["Results"].iter_rows(values_only=True))
        # 1 header + 2 data rows
        self.assertEqual(len(rows), 3)
        flat = " ".join(str(cell) for row in rows[1:] for cell in row)
        self.assertIn("hello", flat)
        self.assertIn("positive", flat)
        self.assertIn("M1", flat)

    def test_multiline_formula_control_chars_and_truncation_safety(self):
        self.row1.input_fields = {"input_text": "Line 1\r\nLine 2, \"quoted\"\x00\x0b"}
        self.row1.save(update_fields=["input_fields"])
        self.result1.raw_response = "=SUM(A1:A5)\nsecond line"
        self.result1.save(update_fields=["raw_response"])
        self.result2.raw_response = "X" * 33000
        self.result2.save(update_fields=["raw_response"])

        url = reverse("core:testrun_export", kwargs={"pk": self.run.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        wb = self._load_wb(response)
        rows = list(wb["Results"].iter_rows(values_only=True))
        header = list(rows[0])
        # Multi-line text stays in 1 row (total 3 rows including header)
        self.assertEqual(len(rows), 3)
        input_idx = header.index("input_text")
        raw_idx = header.index("raw_response")
        self.assertEqual(rows[1][input_idx], 'Line 1\nLine 2, "quoted"')
        self.assertTrue(str(rows[1][raw_idx]).startswith("'=SUM(A1:A5)"))
        self.assertLessEqual(len(rows[2][raw_idx]), 32767)
        self.assertIn("truncated at Excel 32,767-char limit", rows[2][raw_idx])
        info = self._info_map(wb)
        self.assertEqual(info["Truncated cells (>32,767 chars)"], 1)

    def test_expand_json_uniform_adds_columns_and_keeps_raw_response(self):
        self.result1.raw_response = '```json\n{"diagnosis": "diabetes", "confidence": 0.95}\n```'
        self.result1.response_parsed = None
        self.result1.save(update_fields=["raw_response", "response_parsed"])
        self.result2.raw_response = '{"diagnosis": "asthma", "confidence": 0.8}'
        self.result2.response_parsed = {"diagnosis": "asthma", "confidence": 0.8}
        self.result2.save(update_fields=["raw_response", "response_parsed"])

        url = reverse("core:testrun_export", kwargs={"pk": self.run.pk}) + "?expand_json=1"
        response = self.client.get(url)
        wb = self._load_wb(response)
        rows = list(wb["Results"].iter_rows(values_only=True))
        header = list(rows[0])
        self.assertIn("raw_response", header)
        self.assertIn("response_diagnosis", header)
        self.assertIn("response_confidence", header)
        dx_idx = header.index("response_diagnosis")
        conf_idx = header.index("response_confidence")
        self.assertEqual(rows[1][dx_idx], "diabetes")
        self.assertEqual(rows[1][conf_idx], 0.95)
        self.assertEqual(rows[2][dx_idx], "asthma")
        info = self._info_map(wb)
        self.assertEqual(info["JSON expansion requested"], "Yes")
        self.assertEqual(info["JSON expansion applied"], "Yes")

    def test_expand_json_non_uniform_falls_back_to_raw_with_info_note(self):
        self.result1.raw_response = '{"diagnosis": "diabetes", "confidence": 0.95}'
        self.result1.response_parsed = {"diagnosis": "diabetes", "confidence": 0.95}
        self.result1.save(update_fields=["raw_response", "response_parsed"])
        self.result2.raw_response = '{"diagnosis": "asthma"}'
        self.result2.response_parsed = {"diagnosis": "asthma"}
        self.result2.save(update_fields=["raw_response", "response_parsed"])

        url = reverse("core:testrun_export", kwargs={"pk": self.run.pk}) + "?expand_json=1"
        response = self.client.get(url)
        wb = self._load_wb(response)
        header = list(next(wb["Results"].iter_rows(values_only=True)))
        self.assertIn("raw_response", header)
        self.assertNotIn("response_diagnosis", header)
        info = self._info_map(wb)
        self.assertEqual(info["JSON expansion requested"], "Yes")
        self.assertEqual(info["JSON expansion applied"], "No")
        self.assertIn("Row 2", info["JSON expansion note"])

    def test_expand_json_non_json_row_falls_back_with_reason(self):
        self.result1.raw_response = '{"diagnosis": "diabetes"}'
        self.result1.save(update_fields=["raw_response"])
        self.result2.raw_response = "Not JSON at all"
        self.result2.save(update_fields=["raw_response"])

        url = reverse("core:testrun_export", kwargs={"pk": self.run.pk}) + "?expand_json=1"
        response = self.client.get(url)
        wb = self._load_wb(response)
        header = list(next(wb["Results"].iter_rows(values_only=True)))
        self.assertNotIn("response_diagnosis", header)
        info = self._info_map(wb)
        self.assertEqual(info["JSON expansion applied"], "No")
        self.assertIn("Row 2", info["JSON expansion note"])

    def test_access_control_blocks_other_user(self):
        self.tc.visibility = Visibility.PRIVATE
        self.tc.save(update_fields=["visibility"])
        other = User.objects.create_user(username="other_exporter", password="pw")
        self.client.force_login(other)
        url = reverse("core:testrun_export", kwargs={"pk": self.run.pk})
        self.assertEqual(self.client.get(url).status_code, 404)


class ExportEvaluationRunViewTests(_ExportFixtureMixin, DjangoTestCase):
    def setUp(self):
        self._make_fixtures()
        self.client.login(username="exportuser", password="testpass123")
        self.eval_config = EvaluationConfig.objects.create(
            test_case=self.tc,
            name="KW Check",
            eval_type=EvalType.KEYWORD_MATCH,
            scoring_criteria={
                "checks": [{"name": "has_pos", "type": "contains_phrase", "phrase": "pos"}]
            },
            created_by=self.user,
        )
        self.eval_run = EvaluationRun.objects.create(
            evaluation_config=self.eval_config,
            test_run=self.run,
            created_by=self.user,
        )
        EvaluationResult.objects.create(
            evaluation_run=self.eval_run,
            test_run_result=self.result1,
            assessor_type=AssessorType.AI,
            assessor_id="keyword_match",
            assessment={"has_pos": True},
        )
        EvaluationResult.objects.create(
            evaluation_run=self.eval_run,
            test_run_result=self.result2,
            assessor_type=AssessorType.AI,
            assessor_id="keyword_match",
            assessment={"has_pos": False},
        )

    def _load_wb(self, response):
        from openpyxl import load_workbook

        return load_workbook(io.BytesIO(response.content), data_only=False)

    def test_requires_login(self):
        self.client.logout()
        url = reverse("core:evaluationrun_export", kwargs={"pk": self.eval_run.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.url)

    def test_returns_xlsx_attachment(self):
        url = reverse("core:evaluationrun_export", kwargs={"pk": self.eval_run.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn(".xlsx", response["Content-Disposition"])

    def test_xlsx_header_contains_eval_columns(self):
        url = reverse("core:evaluationrun_export", kwargs={"pk": self.eval_run.pk})
        response = self.client.get(url)
        wb = self._load_wb(response)
        header = list(next(wb["Results"].iter_rows(values_only=True)))
        self.assertIn("eval_config", header)
        self.assertIn("eval_config_version", header)
        self.assertIn("eval_type", header)
        self.assertIn("input_text", header)
        self.assertIn("output_label", header)
        self.assertNotIn("input_input_text", header)
        self.assertNotIn("expected_output_label", header)
        self.assertIn("eval_has_pos", header)
        self.assertIn("eval_notes", header)
        self.assertIn("judge_prompt_sent", header)
        self.assertIn("raw_judge_response", header)

    def test_xlsx_row_count_and_assessment_values(self):
        url = reverse("core:evaluationrun_export", kwargs={"pk": self.eval_run.pk})
        response = self.client.get(url)
        wb = self._load_wb(response)
        rows = list(wb["Results"].iter_rows(values_only=True))
        self.assertEqual(len(rows), 3)
        header = list(rows[0])
        pos_idx = header.index("eval_has_pos")
        cfg_idx = header.index("eval_config")
        self.assertIs(rows[1][pos_idx], True)
        self.assertIs(rows[2][pos_idx], False)
        self.assertEqual(rows[1][cfg_idx], "KW Check")

    def test_eval_export_expand_json_uniform(self):
        self.result1.raw_response = '{"label": "pos", "score": 1}'
        self.result1.save(update_fields=["raw_response"])
        self.result2.raw_response = '{"label": "neg", "score": 0}'
        self.result2.save(update_fields=["raw_response"])

        url = reverse("core:evaluationrun_export", kwargs={"pk": self.eval_run.pk}) + "?expand_json=1"
        response = self.client.get(url)
        wb = self._load_wb(response)
        rows = list(wb["Results"].iter_rows(values_only=True))
        header = list(rows[0])
        self.assertIn("raw_response", header)
        self.assertIn("response_label", header)
        self.assertIn("response_score", header)
        self.assertEqual(rows[1][header.index("response_label")], "pos")
        self.assertEqual(rows[2][header.index("response_score")], 0)

    def test_eval_export_access_control(self):
        self.tc.visibility = Visibility.PRIVATE
        self.tc.save(update_fields=["visibility"])
        other = User.objects.create_user(username="other_eval_exporter", password="pw")
        self.client.force_login(other)
        url = reverse("core:evaluationrun_export", kwargs={"pk": self.eval_run.pk})
        self.assertEqual(self.client.get(url).status_code, 404)


# --- Sensitivity / Specificity tests ---


class GroundTruthPositiveTests(DjangoTestCase):
    """Unit tests for the _ground_truth_positive helper."""

    def test_bool_true(self):
        self.assertTrue(_ground_truth_positive(True))

    def test_bool_false(self):
        self.assertFalse(_ground_truth_positive(False))

    def test_int_one(self):
        self.assertTrue(_ground_truth_positive(1))

    def test_int_zero(self):
        self.assertFalse(_ground_truth_positive(0))

    def test_string_true(self):
        self.assertTrue(_ground_truth_positive("true"))
        self.assertTrue(_ground_truth_positive("True"))
        self.assertTrue(_ground_truth_positive("yes"))
        self.assertTrue(_ground_truth_positive("positive"))
        self.assertTrue(_ground_truth_positive("present"))

    def test_string_false(self):
        self.assertFalse(_ground_truth_positive("false"))
        self.assertFalse(_ground_truth_positive("no"))
        self.assertFalse(_ground_truth_positive("0"))
        self.assertFalse(_ground_truth_positive("negative"))
        self.assertFalse(_ground_truth_positive("absent"))
        self.assertFalse(_ground_truth_positive(""))

    def test_none_is_false(self):
        self.assertFalse(_ground_truth_positive(None))

    def test_nonempty_string_is_positive(self):
        self.assertTrue(_ground_truth_positive("diabetes"))
        self.assertTrue(_ground_truth_positive("E11.9"))

    def test_nonzero_numbers_are_positive(self):
        self.assertTrue(_ground_truth_positive(2))
        self.assertTrue(_ground_truth_positive(3))
        self.assertTrue(_ground_truth_positive(0.5))
        self.assertFalse(_ground_truth_positive(0))
        self.assertFalse(_ground_truth_positive(0.0))

    def test_numeric_strings_are_positive(self):
        self.assertTrue(_ground_truth_positive("2"))
        self.assertTrue(_ground_truth_positive("3"))


class ComputeSensSpecTests(DjangoTestCase):
    """Tests for compute_sens_spec()."""

    def setUp(self):
        self.user = User.objects.create_user(username="ssuser", password="testpass123")
        self.tc = TestCase.objects.create(name="SS TC", created_by=self.user)
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="data.csv",
            column_names=["input_text", "output_has_condition"],
            input_columns=["input_text"],
            output_columns=["output_has_condition"],
            row_count=4,
            uploaded_by=self.user,
        )
        # 4 rows: TP, FP, TN, FN
        self.row_tp = TestCaseRow.objects.create(
            version=self.version, row_number=1,
            input_fields={"input_text": "patient has diabetes"},
            expected_output_fields={"output_has_condition": "true"},
        )
        self.row_fp = TestCaseRow.objects.create(
            version=self.version, row_number=2,
            input_fields={"input_text": "patient is healthy"},
            expected_output_fields={"output_has_condition": "false"},
        )
        self.row_tn = TestCaseRow.objects.create(
            version=self.version, row_number=3,
            input_fields={"input_text": "no conditions"},
            expected_output_fields={"output_has_condition": "false"},
        )
        self.row_fn = TestCaseRow.objects.create(
            version=self.version, row_number=4,
            input_fields={"input_text": "patient has hypertension"},
            expected_output_fields={"output_has_condition": "true"},
        )
        self.mc = ModelConfig.objects.create(
            name="M1", provider=Provider.LOCAL, model_name="llama", created_by=self.user
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc, name="P1", template_text="{input_text}",
            response_format=ResponseFormat.FREE_TEXT, created_by=self.user,
        )
        self.run = TestRun.objects.create(
            test_case_version=self.version, prompt_template=self.pt,
            model_config=self.mc, prompt_snapshot=self.pt.template_text,
            rows_total=4, created_by=self.user,
        )
        self.result_tp = TestRunResult.objects.create(
            test_run=self.run, test_case_row=self.row_tp,
            prompt_sent="p", raw_response="yes", status="success",
        )
        self.result_fp = TestRunResult.objects.create(
            test_run=self.run, test_case_row=self.row_fp,
            prompt_sent="p", raw_response="yes", status="success",
        )
        self.result_tn = TestRunResult.objects.create(
            test_run=self.run, test_case_row=self.row_tn,
            prompt_sent="p", raw_response="no", status="success",
        )
        self.result_fn = TestRunResult.objects.create(
            test_run=self.run, test_case_row=self.row_fn,
            prompt_sent="p", raw_response="no", status="success",
        )

        self.eval_config = EvaluationConfig.objects.create(
            test_case=self.tc,
            name="Condition Check",
            eval_type=EvalType.KEYWORD_MATCH,
            scoring_criteria={
                "checks": [{
                    "name": "has_condition",
                    "type": "contains_phrase",
                    "phrase": "yes",
                    "sens_spec": True,
                    "expected_output_column": "output_has_condition",
                }]
            },
            created_by=self.user,
        )
        self.eval_run = EvaluationRun.objects.create(
            evaluation_config=self.eval_config,
            test_run=self.run,
            created_by=self.user,
        )
        # TP: ground_truth=positive, eval passed=True (LLM correctly identified positive)
        EvaluationResult.objects.create(
            evaluation_run=self.eval_run, test_run_result=self.result_tp,
            assessor_type=AssessorType.AI, assessor_id="keyword_match",
            assessment={"has_condition": True},
        )
        # FP: ground_truth=negative, eval passed=True
        EvaluationResult.objects.create(
            evaluation_run=self.eval_run, test_run_result=self.result_fp,
            assessor_type=AssessorType.AI, assessor_id="keyword_match",
            assessment={"has_condition": True},
        )
        # TN: ground_truth=negative, eval passed=False
        EvaluationResult.objects.create(
            evaluation_run=self.eval_run, test_run_result=self.result_tn,
            assessor_type=AssessorType.AI, assessor_id="keyword_match",
            assessment={"has_condition": False},
        )
        # FN: ground_truth=positive, eval passed=False (LLM missed the positive)
        EvaluationResult.objects.create(
            evaluation_run=self.eval_run, test_run_result=self.result_fn,
            assessor_type=AssessorType.AI, assessor_id="keyword_match",
            assessment={"has_condition": False},
        )

    def test_returns_list_with_one_entry(self):
        result = compute_sens_spec(self.eval_run)
        self.assertIsNotNone(result)
        self.assertEqual(len(result), 1)

    def test_check_name_and_column(self):
        result = compute_sens_spec(self.eval_run)
        entry = result[0]
        self.assertEqual(entry["name"], "has_condition")
        self.assertEqual(entry["expected_output_column"], "output_has_condition")

    def test_confusion_matrix_counts(self):
        result = compute_sens_spec(self.eval_run)
        entry = result[0]
        # result_tp: ground=positive, eval=True  → TP
        # result_fp: ground=negative, eval=True  → FP
        # result_tn: ground=negative, eval=False → TN
        # result_fn: ground=positive, eval=False → FN
        self.assertEqual(entry["tp"], 1)
        self.assertEqual(entry["fp"], 1)
        self.assertEqual(entry["tn"], 1)
        self.assertEqual(entry["fn"], 1)
        self.assertEqual(entry["total"], 4)

    def test_negative_predictions_use_standard_confusion_matrix_cells(self):
        eval_run = EvaluationRun.objects.create(
            evaluation_config=self.eval_config, test_run=self.run, created_by=self.user
        )
        EvaluationResult.objects.create(
            evaluation_run=eval_run, test_run_result=self.result_fp,
            assessor_type=AssessorType.AI, assessor_id="keyword_match",
            assessment={"has_condition": True},
        )
        EvaluationResult.objects.create(
            evaluation_run=eval_run, test_run_result=self.result_tn,
            assessor_type=AssessorType.AI, assessor_id="keyword_match",
            assessment={"has_condition": False},
        )

        entry = compute_sens_spec(eval_run)[0]
        self.assertEqual(entry["fp"], 1)
        self.assertEqual(entry["tn"], 1)
        self.assertEqual(entry["tp"], 0)
        self.assertEqual(entry["fn"], 0)

    def test_sensitivity(self):
        # TP=1, FN=1 → sensitivity = 0.5
        result = compute_sens_spec(self.eval_run)
        self.assertEqual(result[0]["sensitivity"], 0.5)

    def test_specificity(self):
        # TN=1, FP=1 → specificity = 0.5
        result = compute_sens_spec(self.eval_run)
        self.assertEqual(result[0]["specificity"], 0.5)

    def test_ppv(self):
        # TP=1, FP=1 → PPV = 0.5
        result = compute_sens_spec(self.eval_run)
        self.assertEqual(result[0]["ppv"], 0.5)

    def test_npv(self):
        # TN=1, FN=1 → NPV = 0.5
        result = compute_sens_spec(self.eval_run)
        self.assertEqual(result[0]["npv"], 0.5)

    def test_returns_none_when_no_flagged_checks(self):
        config_no_flag = EvaluationConfig.objects.create(
            test_case=self.tc,
            name="No Flag",
            eval_type=EvalType.KEYWORD_MATCH,
            scoring_criteria={"checks": [{"name": "x", "type": "contains_phrase", "phrase": "y"}]},
            created_by=self.user,
        )
        run_no_flag = EvaluationRun.objects.create(
            evaluation_config=config_no_flag, test_run=self.run, created_by=self.user
        )
        EvaluationResult.objects.create(
            evaluation_run=run_no_flag, test_run_result=self.result_tp,
            assessor_type=AssessorType.AI, assessor_id="keyword_match",
            assessment={"x": True},
        )
        self.assertIsNone(compute_sens_spec(run_no_flag))

    def test_perfect_sensitivity(self):
        """All positive cases are correctly identified → sensitivity = 1.0."""
        config = EvaluationConfig.objects.create(
            test_case=self.tc,
            name="Perfect Sens",
            eval_type=EvalType.KEYWORD_MATCH,
            scoring_criteria={"checks": [{
                "name": "c", "type": "contains_phrase", "phrase": "yes",
                "sens_spec": True, "expected_output_column": "output_has_condition",
            }]},
            created_by=self.user,
        )
        eval_run = EvaluationRun.objects.create(
            evaluation_config=config, test_run=self.run, created_by=self.user
        )
        # Both positives pass, both negatives fail
        EvaluationResult.objects.create(
            evaluation_run=eval_run, test_run_result=self.result_tp,
            assessor_type=AssessorType.AI, assessor_id="kw",
            assessment={"c": True},
        )
        # result_fp: ground=negative, eval=True → FP
        EvaluationResult.objects.create(
            evaluation_run=eval_run, test_run_result=self.result_fp,
            assessor_type=AssessorType.AI, assessor_id="kw",
            assessment={"c": True},
        )
        # result_tn: ground=negative, eval=True → FP
        EvaluationResult.objects.create(
            evaluation_run=eval_run, test_run_result=self.result_tn,
            assessor_type=AssessorType.AI, assessor_id="kw",
            assessment={"c": True},
        )
        # result_fn: ground=positive, eval=True → TP (correctly identified positive)
        EvaluationResult.objects.create(
            evaluation_run=eval_run, test_run_result=self.result_fn,
            assessor_type=AssessorType.AI, assessor_id="kw",
            assessment={"c": True},
        )
        result = compute_sens_spec(eval_run)
        self.assertEqual(result[0]["sensitivity"], 1.0)
        self.assertEqual(result[0]["specificity"], 0.0)
class StripThinkTagsTests(DjangoTestCase):
    """Unit tests for _strip_think_tags (thinking model output)."""

    def test_passthrough_when_no_think_tags(self):
        text = "Here is my answer."
        self.assertEqual(_strip_think_tags(text), "Here is my answer.")

    def test_strips_single_think_block(self):
        text = "<think>Let me reason step by step...</think>\n\nHere is my answer."
        self.assertEqual(_strip_think_tags(text), "Here is my answer.")

    def test_strips_think_block_at_start(self):
        text = "<think>thinking content</think>\n\nActual response."
        self.assertEqual(_strip_think_tags(text), "Actual response.")

    def test_strips_think_block_at_end(self):
        text = "Actual response.\n\n<think>more thinking</think>"
        self.assertEqual(_strip_think_tags(text), "Actual response.")

    def test_strips_multiline_think_block(self):
        text = "<think>line1\nline2\nline3</think>\n\nAnswer"
        self.assertEqual(_strip_think_tags(text), "Answer")

    def test_strips_multiple_think_blocks(self):
        text = "<think>first</think>\n\nMiddle\n\n<think>second</think>\n\nEnd"
        result = _strip_think_tags(text)
        self.assertIn("Middle", result)
        self.assertIn("End", result)
        self.assertNotIn("<think>", result)

    def test_empty_after_strip_returns_empty(self):
        text = "<think>only thinking</think>"
        self.assertEqual(_strip_think_tags(text), "")

    def test_empty_input_unchanged(self):
        self.assertEqual(_strip_think_tags(""), "")


# --- Prompt template versioning tests ---


class PromptTemplateVersioningTests(DjangoTestCase):
    """Tests for PromptTemplate version history and the create-new-version view."""

    def setUp(self):
        self.user = User.objects.create_user(username="ptuser", password="testpass123")
        self.tc = TestCase.objects.create(name="Version TC", created_by=self.user)
        self.client.login(username="ptuser", password="testpass123")

    def _make_pt(self, name="My Prompt", version=1, parent=None):
        return PromptTemplate.objects.create(
            test_case=self.tc,
            name=name,
            version_number=version,
            parent_template=parent,
            template_text=f"v{version} template",
            response_format=ResponseFormat.FREE_TEXT,
            created_by=self.user,
        )

    # --- model property ---

    def test_is_latest_single_version(self):
        pt = self._make_pt(version=1)
        self.assertTrue(pt.is_latest)

    def test_is_latest_highest_version(self):
        v1 = self._make_pt(version=1)
        v2 = self._make_pt(version=2, parent=v1)
        self.assertFalse(v1.is_latest)
        self.assertTrue(v2.is_latest)

    def test_str_includes_version(self):
        pt = self._make_pt(version=3)
        self.assertIn("v3", str(pt))

    # --- edit view creates new version ---

    def test_edit_view_get_returns_200(self):
        pt = self._make_pt(version=1)
        url = reverse("core:prompttemplate_edit", kwargs={"pk": pt.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_edit_post_creates_new_version(self):
        pt = self._make_pt(version=1)
        url = reverse("core:prompttemplate_edit", kwargs={"pk": pt.pk})
        response = self.client.post(url, {
            "name": "My Prompt",
            "template_text": "updated template text",
            "response_format": ResponseFormat.FREE_TEXT,
        })
        self.assertEqual(response.status_code, 302)
        versions = PromptTemplate.objects.filter(test_case=self.tc, name="My Prompt").order_by("version_number")
        self.assertEqual(versions.count(), 2)
        self.assertEqual(versions.last().version_number, 2)
        self.assertEqual(versions.last().template_text, "updated template text")

    def test_edit_post_preserves_original(self):
        pt = self._make_pt(version=1)
        url = reverse("core:prompttemplate_edit", kwargs={"pk": pt.pk})
        self.client.post(url, {
            "name": "My Prompt",
            "template_text": "updated",
            "response_format": ResponseFormat.FREE_TEXT,
        })
        pt.refresh_from_db()
        self.assertEqual(pt.template_text, "v1 template")

    def test_edit_post_sets_parent_template(self):
        pt = self._make_pt(version=1)
        url = reverse("core:prompttemplate_edit", kwargs={"pk": pt.pk})
        self.client.post(url, {
            "name": "My Prompt",
            "template_text": "v2 text",
            "response_format": ResponseFormat.FREE_TEXT,
        })
        v2 = PromptTemplate.objects.get(test_case=self.tc, name="My Prompt", version_number=2)
        self.assertEqual(v2.parent_template, pt)

    def test_edit_post_increments_version_on_repeated_edits(self):
        pt = self._make_pt(version=1)
        edit_url = reverse("core:prompttemplate_edit", kwargs={"pk": pt.pk})
        self.client.post(edit_url, {"name": "My Prompt", "template_text": "v2", "response_format": ResponseFormat.FREE_TEXT})
        v2 = PromptTemplate.objects.get(test_case=self.tc, name="My Prompt", version_number=2)
        edit_url2 = reverse("core:prompttemplate_edit", kwargs={"pk": v2.pk})
        self.client.post(edit_url2, {"name": "My Prompt", "template_text": "v3", "response_format": ResponseFormat.FREE_TEXT})
        self.assertEqual(PromptTemplate.objects.filter(test_case=self.tc, name="My Prompt").count(), 3)
        self.assertTrue(PromptTemplate.objects.filter(test_case=self.tc, name="My Prompt", version_number=3).exists())

    def test_delete_view_deactivates_version_without_removing_it(self):
        pt = self._make_pt(version=1)
        url = reverse("core:prompttemplate_delete", kwargs={"pk": pt.pk})
        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        pt.refresh_from_db()
        self.assertFalse(pt.is_active)

    def test_testcase_detail_hides_inactive_prompts_by_default(self):
        active = self._make_pt(name="Active")
        inactive = self._make_pt(name="Inactive")
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])

        response = self.client.get(reverse("core:testcase_detail", kwargs={"pk": self.tc.pk}))

        groups = response.context["prompt_template_groups"]
        self.assertEqual([group["latest"].pk for group in groups], [active.pk])

    def test_testcase_detail_hides_inactive_prompts_for_staff_by_default(self):
        pt = self._make_pt()
        pt.is_active = False
        pt.save(update_fields=["is_active"])
        staff = User.objects.create_superuser(
            username="staff", email="staff@example.com", password="testpass123"
        )
        self.client.force_login(staff)

        response = self.client.get(reverse("core:testcase_detail", kwargs={"pk": self.tc.pk}))

        self.assertEqual(response.context["prompt_template_groups"], [])

    def test_testcase_detail_can_show_inactive_prompts(self):
        inactive = self._make_pt(name="Inactive")
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])

        response = self.client.get(
            reverse("core:testcase_detail", kwargs={"pk": self.tc.pk}),
            {"show_inactive": "1"},
        )

        self.assertTrue(response.context["show_inactive_prompts"])
        self.assertEqual(response.context["prompt_template_groups"][0]["latest"], inactive)

    def test_inactive_prompt_cannot_be_selected_for_new_run(self):
        pt = self._make_pt()
        pt.is_active = False
        pt.save(update_fields=["is_active"])

        form = TestRunCreateForm(user=self.user)

        self.assertNotIn(
            pt.pk,
            form.fields["prompt_template"].queryset.values_list("pk", flat=True),
        )

    def test_activate_view_restores_inactive_version(self):
        pt = self._make_pt()
        pt.is_active = False
        pt.save(update_fields=["is_active"])

        response = self.client.post(
            reverse("core:prompttemplate_activate", kwargs={"pk": pt.pk})
        )

        self.assertEqual(response.status_code, 302)
        pt.refresh_from_db()
        self.assertTrue(pt.is_active)

    # --- testcase_detail shows grouped templates ---

    def test_testcase_detail_context_has_groups(self):
        self._make_pt(name="Prompt A", version=1)
        self._make_pt(name="Prompt A", version=2)
        self._make_pt(name="Prompt B", version=1)
        url = reverse("core:testcase_detail", kwargs={"pk": self.tc.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        groups = response.context["prompt_template_groups"]
        self.assertEqual(len(groups), 2)
        group_a = next(g for g in groups if g["latest"].name == "Prompt A")
        self.assertEqual(group_a["latest"].version_number, 2)
        self.assertEqual(len(group_a["older"]), 1)
        self.assertEqual(group_a["older"][0].version_number, 1)

    def test_testcase_detail_single_version_no_older(self):
        self._make_pt(name="Prompt A", version=1)
        url = reverse("core:testcase_detail", kwargs={"pk": self.tc.pk})
        response = self.client.get(url)
        groups = response.context["prompt_template_groups"]
        self.assertEqual(len(groups[0]["older"]), 0)


# --- Run list grouping tests ---


class TestRunCreatePromptFilteringTests(DjangoTestCase):
    """Tests for filtering prompt choices by selected test case version."""

    def setUp(self):
        self.user = User.objects.create_user(username="runcreate", password="testpass123")
        self.tc1 = TestCase.objects.create(name="TC One", created_by=self.user)
        self.tc2 = TestCase.objects.create(name="TC Two", created_by=self.user)
        self.v1 = TestCaseVersion.objects.create(
            test_case=self.tc1,
            version_number=1,
            original_filename="one.csv",
            column_names=[],
            input_columns=[],
            output_columns=[],
            row_count=0,
            uploaded_by=self.user,
        )
        self.v2 = TestCaseVersion.objects.create(
            test_case=self.tc2,
            version_number=1,
            original_filename="two.csv",
            column_names=[],
            input_columns=[],
            output_columns=[],
            row_count=0,
            uploaded_by=self.user,
        )
        self.prompt1 = PromptTemplate.objects.create(
            test_case=self.tc1,
            name="Prompt One",
            template_text="{input_x}",
            response_format=ResponseFormat.FREE_TEXT,
            created_by=self.user,
        )
        self.prompt2 = PromptTemplate.objects.create(
            test_case=self.tc2,
            name="Prompt Two",
            template_text="{input_x}",
            response_format=ResponseFormat.FREE_TEXT,
            created_by=self.user,
        )
        self.client.login(username="runcreate", password="testpass123")

    def test_form_filters_prompts_for_selected_test_case_version(self):
        form = TestRunCreateForm(data={"test_case_version": str(self.v1.pk)})

        prompt_ids = set(form.fields["prompt_template"].queryset.values_list("pk", flat=True))
        self.assertIn(self.prompt1.pk, prompt_ids)
        self.assertNotIn(self.prompt2.pk, prompt_ids)

    def test_prompt_options_endpoint_filters_by_test_case_version(self):
        url = reverse("core:testrun_prompt_template_options")
        response = self.client.get(url, {"test_case_version": str(self.v1.pk)})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Prompt One")
        self.assertNotContains(response, "Prompt Two")

    def test_create_page_marks_older_prompt_versions(self):
        PromptTemplate.objects.create(
            test_case=self.tc1,
            name="Prompt One",
            template_text="{input_x} v2",
            response_format=ResponseFormat.FREE_TEXT,
            version_number=2,
            created_by=self.user,
        )
        url = reverse("core:testrun_create")
        response = self.client.get(url, {"test_case_version": str(self.v1.pk)})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Show previous versions")
        self.assertContains(response, 'data-older')
        self.assertContains(response, "older versions")


class TestRunListGroupingTests(DjangoTestCase):
    """Tests for the run list view grouping logic."""

    def setUp(self):
        self.user = User.objects.create_user(username="runuser", password="testpass123")
        self.tc = TestCase.objects.create(name="Group TC", created_by=self.user)
        self.v1 = TestCaseVersion.objects.create(
            test_case=self.tc, version_number=1, original_filename="v1.csv",
            column_names=[], input_columns=[], output_columns=[], row_count=0,
            uploaded_by=self.user,
        )
        self.v2 = TestCaseVersion.objects.create(
            test_case=self.tc, version_number=2, original_filename="v2.csv",
            column_names=[], input_columns=[], output_columns=[], row_count=0,
            uploaded_by=self.user,
        )
        self.mc = ModelConfig.objects.create(
            name="M1", provider=Provider.LOCAL, model_name="llama", created_by=self.user
        )
        self.pt1 = PromptTemplate.objects.create(
            test_case=self.tc, name="Phrase 1", version_number=1,
            template_text="t", response_format=ResponseFormat.FREE_TEXT, created_by=self.user,
        )
        self.pt2 = PromptTemplate.objects.create(
            test_case=self.tc, name="Phrase 2", version_number=1,
            template_text="t", response_format=ResponseFormat.FREE_TEXT, created_by=self.user,
        )
        self.client.login(username="runuser", password="testpass123")

    def _make_run(self, version, prompt_template):
        return TestRun.objects.create(
            test_case_version=version,
            prompt_template=prompt_template,
            model_config=self.mc,
            prompt_snapshot="t",
            created_by=self.user,
        )

    def test_run_list_has_run_groups_context(self):
        self._make_run(self.v1, self.pt1)
        response = self.client.get(reverse("core:testrun_list"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("run_groups", response.context)

    def test_latest_version_in_latest_bucket(self):
        from core.views.runs import _group_test_runs
        run_v1 = self._make_run(self.v1, self.pt1)
        run_v2 = self._make_run(self.v2, self.pt1)
        runs = TestRun.objects.select_related(
            "prompt_template", "model_config", "test_case_version__test_case"
        ).order_by("-created_at")
        groups = _group_test_runs(runs)
        self.assertEqual(len(groups), 1)
        self.assertIn(run_v2, groups[0]["latest"])
        self.assertIn(run_v1, groups[0]["older"])

    def test_multiple_prompts_produce_separate_groups(self):
        from core.views.runs import _group_test_runs
        self._make_run(self.v2, self.pt1)
        self._make_run(self.v2, self.pt2)
        runs = TestRun.objects.select_related(
            "prompt_template", "model_config", "test_case_version__test_case"
        ).order_by("-created_at")
        groups = _group_test_runs(runs)
        self.assertEqual(len(groups), 2)

    def test_only_latest_version_no_older(self):
        from core.views.runs import _group_test_runs
        self._make_run(self.v2, self.pt1)
        runs = TestRun.objects.select_related(
            "prompt_template", "model_config", "test_case_version__test_case"
        ).order_by("-created_at")
        groups = _group_test_runs(runs)
        self.assertEqual(len(groups[0]["older"]), 0)

    def test_run_list_template_renders_group_header(self):
        self._make_run(self.v2, self.pt1)
        response = self.client.get(reverse("core:testrun_list"))
        self.assertContains(response, "Group TC")
        self.assertContains(response, "Phrase 1")

    def test_run_list_filters_by_project(self):
        other = TestCase.objects.create(name="Other TC", created_by=self.user)
        other_v = TestCaseVersion.objects.create(
            test_case=other, version_number=1, original_filename="o.csv",
            column_names=[], input_columns=[], output_columns=[], row_count=0,
            uploaded_by=self.user,
        )
        other_pt = PromptTemplate.objects.create(
            test_case=other, name="Other Prompt", version_number=1,
            template_text="t", response_format=ResponseFormat.FREE_TEXT, created_by=self.user,
        )
        keep = self._make_run(self.v2, self.pt1)
        drop = TestRun.objects.create(
            test_case_version=other_v,
            prompt_template=other_pt,
            model_config=self.mc,
            prompt_snapshot="t",
            created_by=self.user,
        )
        response = self.client.get(
            reverse("core:testrun_list"),
            {"project": str(self.tc.pk)},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["filter_project"], self.tc)
        run_ids = {r.pk for r in response.context["test_runs"]}
        self.assertIn(keep.pk, run_ids)
        self.assertNotIn(drop.pk, run_ids)
        self.assertContains(response, "Filtered to")
        self.assertContains(response, "Group TC")

    def test_run_list_invalid_project_filter_shows_all(self):
        self._make_run(self.v2, self.pt1)
        response = self.client.get(
            reverse("core:testrun_list"),
            {"project": "00000000-0000-0000-0000-000000000000"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["filter_project"])
        self.assertEqual(len(response.context["test_runs"]), 1)

    def test_run_list_pagination_links_preserve_project(self):
        for _ in range(21):
            self._make_run(self.v2, self.pt1)
        response = self.client.get(
            reverse("core:testrun_list"),
            {"project": str(self.tc.pk)},
        )
        self.assertTrue(response.context["is_paginated"])
        self.assertContains(response, f"project={self.tc.pk}")
        self.assertContains(response, "Next →")
        self.assertContains(response, "Page 1 of")


class ProjectDetailRecentRunsTests(DjangoTestCase):
    """Project detail shows recent runs and links to the filtered runs list."""

    def setUp(self):
        self.user = User.objects.create_user(username="projruns", password="testpass123")
        self.tc = TestCase.objects.create(name="Proj Runs TC", created_by=self.user)
        self.v1 = TestCaseVersion.objects.create(
            test_case=self.tc, version_number=1, original_filename="v1.csv",
            column_names=[], input_columns=[], output_columns=[], row_count=0,
            uploaded_by=self.user,
        )
        self.mc = ModelConfig.objects.create(
            name="M1", provider=Provider.LOCAL, model_name="llama", created_by=self.user
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc, name="Prompt", version_number=1,
            template_text="t", response_format=ResponseFormat.FREE_TEXT, created_by=self.user,
        )
        self.client.login(username="projruns", password="testpass123")

    def test_project_detail_includes_recent_runs(self):
        run = TestRun.objects.create(
            test_case_version=self.v1,
            prompt_template=self.pt,
            model_config=self.mc,
            prompt_snapshot="t",
            created_by=self.user,
        )
        response = self.client.get(reverse("core:testcase_detail", kwargs={"pk": self.tc.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["recent_runs_total"], 1)
        self.assertEqual(list(response.context["recent_runs"]), [run])
        self.assertContains(response, "Recent Runs")
        self.assertContains(response, f"?project={self.tc.pk}")
        self.assertContains(response, "View Runs")

    def test_project_detail_caps_recent_runs(self):
        from core.views.cases import RECENT_RUNS_ON_PROJECT

        for _ in range(RECENT_RUNS_ON_PROJECT + 3):
            TestRun.objects.create(
                test_case_version=self.v1,
                prompt_template=self.pt,
                model_config=self.mc,
                prompt_snapshot="t",
                created_by=self.user,
            )
        response = self.client.get(reverse("core:testcase_detail", kwargs={"pk": self.tc.pk}))
        self.assertEqual(response.context["recent_runs_total"], RECENT_RUNS_ON_PROJECT + 3)
        self.assertEqual(len(response.context["recent_runs"]), RECENT_RUNS_ON_PROJECT)
        self.assertContains(response, f"View all {RECENT_RUNS_ON_PROJECT + 3}")


# ---------------------------------------------------------------------------
# Python eval — tool_runner unit tests
# ---------------------------------------------------------------------------

from core.services.tool_runner import run_python_eval


class RunPythonEvalTests(DjangoTestCase):
    """Unit tests for the run_python_eval helper."""

    BASE_LOCALS = {
        "input_fields": {"input_text": "hello"},
        "expected_output_fields": {"output_label": "positive"},
        "raw_response": "positive",
        "response_parsed": None,
    }

    def test_simple_boolean_result(self):
        script = "result = {'correct': True}"
        outcome = run_python_eval(script, dict(self.BASE_LOCALS))
        self.assertEqual(outcome, {"correct": True})

    def test_uses_row_locals(self):
        script = (
            "expected = expected_output_fields.get('output_label', '')\n"
            "result = {'correct': raw_response.strip() == expected}"
        )
        outcome = run_python_eval(script, dict(self.BASE_LOCALS))
        self.assertEqual(outcome, {"correct": True})

    def test_json_module_available(self):
        script = "result = {'parsed': isinstance(json.loads('{\"k\": 1}'), dict)}"
        outcome = run_python_eval(script, dict(self.BASE_LOCALS))
        self.assertEqual(outcome, {"parsed": True})

    def test_math_module_available(self):
        script = "result = {'pi_floor': int(math.floor(math.pi))}"
        outcome = run_python_eval(script, dict(self.BASE_LOCALS))
        self.assertEqual(outcome, {"pi_floor": 3})

    def test_re_module_available(self):
        script = "result = {'has_digit': bool(re.search(r'\\d', raw_response))}"
        locals_ = {**self.BASE_LOCALS, "raw_response": "answer42"}
        outcome = run_python_eval(script, locals_)
        self.assertEqual(outcome, {"has_digit": True})

    def test_missing_result_variable_returns_error_string(self):
        script = "x = 1"
        outcome = run_python_eval(script, dict(self.BASE_LOCALS))
        self.assertIsInstance(outcome, str)
        self.assertIn("result", outcome)

    def test_result_not_dict_returns_error_string(self):
        script = "result = 'oops'"
        outcome = run_python_eval(script, dict(self.BASE_LOCALS))
        self.assertIsInstance(outcome, str)
        self.assertIn("dict", outcome)

    def test_exception_in_script_returns_error_string(self):
        script = "raise ValueError('something went wrong')"
        outcome = run_python_eval(script, dict(self.BASE_LOCALS))
        self.assertIsInstance(outcome, str)
        self.assertIn("something went wrong", outcome)

    def test_forbidden_import_raises_error(self):
        script = "import os; result = {'bad': True}"
        outcome = run_python_eval(script, dict(self.BASE_LOCALS))
        self.assertIsInstance(outcome, str)

    def test_response_parsed_passed_through(self):
        script = "result = {'got_parsed': response_parsed is not None and response_parsed.get('k') == 1}"
        locals_ = {**self.BASE_LOCALS, "response_parsed": {"k": 1}}
        outcome = run_python_eval(script, locals_)
        self.assertEqual(outcome, {"got_parsed": True})

    def test_mixed_value_types(self):
        script = "result = {'flag': True, 'score': 7, 'note': 'ok'}"
        outcome = run_python_eval(script, dict(self.BASE_LOCALS))
        self.assertEqual(outcome, {"flag": True, "score": 7, "note": "ok"})


# ---------------------------------------------------------------------------
# Python eval — compute_accuracy integration tests
# ---------------------------------------------------------------------------

from core.views.evaluations import compute_accuracy


class PythonEvalComputeAccuracyTests(DjangoTestCase):
    """compute_accuracy should work for python_eval runs."""

    def setUp(self):
        self.user = User.objects.create_user(username="pyaccuser", password="testpass123")
        self.tc = TestCase.objects.create(name="PyAcc TC", created_by=self.user)
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc, version_number=1, original_filename="d.csv",
            column_names=["input_text"], input_columns=["input_text"],
            output_columns=[], row_count=2, uploaded_by=self.user,
        )
        self.row1 = TestCaseRow.objects.create(
            version=self.version, row_number=1,
            input_fields={"input_text": "a"}, expected_output_fields={},
        )
        self.row2 = TestCaseRow.objects.create(
            version=self.version, row_number=2,
            input_fields={"input_text": "b"}, expected_output_fields={},
        )
        self.mc = ModelConfig.objects.create(
            name="m", provider=Provider.LOCAL, model_name="m", created_by=self.user,
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc, name="p", version_number=1,
            template_text="t", response_format=ResponseFormat.FREE_TEXT,
            created_by=self.user,
        )
        self.run = TestRun.objects.create(
            test_case_version=self.version, prompt_template=self.pt,
            model_config=self.mc, prompt_snapshot="t", created_by=self.user,
        )
        self.rr1 = TestRunResult.objects.create(
            test_run=self.run, test_case_row=self.row1,
            prompt_sent="p", raw_response="r",
        )
        self.rr2 = TestRunResult.objects.create(
            test_run=self.run, test_case_row=self.row2,
            prompt_sent="p", raw_response="r",
        )
        self.eval_config = EvaluationConfig.objects.create(
            test_case=self.tc, name="py cfg",
            eval_type=EvalType.PYTHON_EVAL,
            scoring_criteria={
                "script": "result = {'correct': True}",
                "output_fields": [{"name": "correct", "type": "boolean"}],
            },
            created_by=self.user,
        )
        self.eval_run = EvaluationRun.objects.create(
            evaluation_config=self.eval_config, test_run=self.run,
            created_by=self.user,
        )

    def _add_result(self, run_result, assessment):
        EvaluationResult.objects.create(
            evaluation_run=self.eval_run,
            test_run_result=run_result,
            assessor_type=AssessorType.AI,
            assessor_id="python_eval",
            assessment=assessment,
        )

    def test_all_correct(self):
        self._add_result(self.rr1, {"correct": True})
        self._add_result(self.rr2, {"correct": True})
        acc = compute_accuracy(self.eval_run)
        self.assertIsNotNone(acc)
        self.assertEqual(acc["correct"], 2)
        self.assertEqual(acc["total"], 2)
        self.assertEqual(acc["pct"], 100.0)

    def test_partial_correct(self):
        self._add_result(self.rr1, {"correct": True})
        self._add_result(self.rr2, {"correct": False})
        acc = compute_accuracy(self.eval_run)
        self.assertEqual(acc["correct"], 1)
        self.assertEqual(acc["total"], 2)

    def test_no_declared_fields_falls_back_to_inferred(self):
        self.eval_config.scoring_criteria = {"script": "result = {'ok': True}"}
        self.eval_config.save()
        self._add_result(self.rr1, {"ok": True})
        self._add_result(self.rr2, {"ok": False})
        acc = compute_accuracy(self.eval_run)
        self.assertIsNotNone(acc)
        self.assertEqual(acc["total"], 2)

    def test_field_match_accuracy_averages_partial_list_scores(self):
        self.eval_config.eval_type = EvalType.FIELD_MATCH
        self.eval_config.scoring_criteria = {
            "fields": [{"name": "output_codes", "match_type": "exact"}]
        }
        self.eval_config.save()
        self._add_result(self.rr1, {"output_codes": 0.667})
        self._add_result(self.rr2, {"output_codes": True})

        accuracy = compute_accuracy(self.eval_run)

        self.assertTrue(accuracy["is_partial_score"])
        self.assertEqual(accuracy["pct"], 83.4)
        self.assertEqual(accuracy["per_field"][0]["pct"], 83.4)

    def test_run_evaluation_page_shows_existing_config_before_full_width_builder(self):
        self.run.status = RunStatus.COMPLETED
        self.run.save(update_fields=["status"])
        self.client.force_login(self.user)

        response = self.client.get(
            reverse("core:evaluationrun_create", kwargs={"test_run_id": self.run.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="evaluation-flow"')
        self.assertContains(response, "Start evaluation")
        self.assertContains(response, "New evaluation config")
        self.assertContains(response, 'id="fm-column-picker"')
        self.assertContains(response, "Ignore leading and trailing punctuation and whitespace")


# ---------------------------------------------------------------------------
# Cancel test run view
# ---------------------------------------------------------------------------


class CancelTestRunViewTests(DjangoTestCase):
    """Tests for the cancel endpoint and task-level cancellation check."""

    def setUp(self):
        self.user = User.objects.create_user(username="canceluser", password="testpass123")
        self.tc = TestCase.objects.create(name="Cancel TC", created_by=self.user)
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="cancel.csv",
            column_names=["input_text"],
            input_columns=["input_text"],
            output_columns=[],
            row_count=1,
            uploaded_by=self.user,
        )
        self.mc = ModelConfig.objects.create(
            name="Cancel MC",
            provider=Provider.LOCAL,
            model_name="llama",
            created_by=self.user,
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="Cancel PT",
            version_number=1,
            template_text="{input_text}",
            response_format=ResponseFormat.FREE_TEXT,
            created_by=self.user,
        )
        self.client.login(username="canceluser", password="testpass123")

    def _make_run(self, status=RunStatus.RUNNING):
        return TestRun.objects.create(
            test_case_version=self.version,
            prompt_template=self.pt,
            model_config=self.mc,
            prompt_snapshot=self.pt.template_text,
            status=status,
            created_by=self.user,
        )

    def test_cancel_running_run_sets_status_cancelled(self):
        run = self._make_run(RunStatus.RUNNING)
        response = self.client.post(reverse("core:testrun_cancel", kwargs={"pk": run.pk}))
        self.assertRedirects(response, reverse("core:testrun_detail", kwargs={"pk": run.pk}))
        run.refresh_from_db()
        self.assertEqual(run.status, RunStatus.CANCELLED)

    def test_cancel_pending_run_sets_status_cancelled(self):
        run = self._make_run(RunStatus.PENDING)
        self.client.post(reverse("core:testrun_cancel", kwargs={"pk": run.pk}))
        run.refresh_from_db()
        self.assertEqual(run.status, RunStatus.CANCELLED)

    def test_cancel_already_completed_run_does_not_change_status(self):
        run = self._make_run(RunStatus.COMPLETED)
        self.client.post(reverse("core:testrun_cancel", kwargs={"pk": run.pk}))
        run.refresh_from_db()
        self.assertEqual(run.status, RunStatus.COMPLETED)

    def test_cancel_requires_login(self):
        self.client.logout()
        run = self._make_run(RunStatus.RUNNING)
        response = self.client.post(reverse("core:testrun_cancel", kwargs={"pk": run.pk}))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])
        run.refresh_from_db()
        self.assertEqual(run.status, RunStatus.RUNNING)

    def test_cancel_get_not_allowed(self):
        run = self._make_run(RunStatus.RUNNING)
        response = self.client.get(reverse("core:testrun_cancel", kwargs={"pk": run.pk}))
        self.assertEqual(response.status_code, 405)


# ---------------------------------------------------------------------------
# TestRunStatusView — JSON polling endpoint
# ---------------------------------------------------------------------------


class TestRunStatusViewTests(DjangoTestCase):
    """Tests for the /runs/<pk>/status/ JSON endpoint."""

    def setUp(self):
        self.user = User.objects.create_user(username="statususer", password="testpass123")
        self.tc = TestCase.objects.create(name="Status TC", created_by=self.user)
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="s.csv",
            column_names=["input_text"],
            input_columns=["input_text"],
            output_columns=[],
            row_count=3,
            uploaded_by=self.user,
        )
        self.mc = ModelConfig.objects.create(
            name="Status MC",
            provider=Provider.LOCAL,
            model_name="llama",
            created_by=self.user,
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="Status PT",
            version_number=1,
            template_text="{input_text}",
            response_format=ResponseFormat.FREE_TEXT,
            created_by=self.user,
        )
        self.client.login(username="statususer", password="testpass123")

    def _make_run(self, status=RunStatus.RUNNING, rows_completed=1, rows_total=3, rows_failed=0):
        return TestRun.objects.create(
            test_case_version=self.version,
            prompt_template=self.pt,
            model_config=self.mc,
            prompt_snapshot=self.pt.template_text,
            status=status,
            rows_completed=rows_completed,
            rows_total=rows_total,
            rows_failed=rows_failed,
            created_by=self.user,
        )

    def test_requires_login(self):
        self.client.logout()
        run = self._make_run()
        response = self.client.get(reverse("core:testrun_status", kwargs={"pk": run.pk}))
        self.assertEqual(response.status_code, 302)

    def test_returns_json(self):
        run = self._make_run()
        response = self.client.get(reverse("core:testrun_status", kwargs={"pk": run.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")

    def test_json_contains_expected_fields(self):
        run = self._make_run(status=RunStatus.RUNNING, rows_completed=2, rows_total=3)
        response = self.client.get(reverse("core:testrun_status", kwargs={"pk": run.pk}))
        data = response.json()
        self.assertIn("status", data)
        self.assertIn("status_display", data)
        self.assertIn("rows_completed", data)
        self.assertIn("rows_total", data)
        self.assertIn("rows_failed", data)
        self.assertIn("result_count", data)

    def test_json_reflects_current_status(self):
        run = self._make_run(status=RunStatus.RUNNING, rows_completed=2, rows_total=3)
        response = self.client.get(reverse("core:testrun_status", kwargs={"pk": run.pk}))
        data = response.json()
        self.assertEqual(data["status"], "running")
        self.assertEqual(data["rows_completed"], 2)
        self.assertEqual(data["rows_total"], 3)

    def test_result_count_reflects_results(self):
        run = self._make_run()
        row = TestCaseRow.objects.create(
            version=self.version,
            row_number=1,
            input_fields={"input_text": "hello"},
            expected_output_fields={},
        )
        TestRunResult.objects.create(
            test_run=run,
            test_case_row=row,
            prompt_sent="hello",
            raw_response="ok",
            status="success",
        )
        response = self.client.get(reverse("core:testrun_status", kwargs={"pk": run.pk}))
        data = response.json()
        self.assertEqual(data["result_count"], 1)

    def test_404_for_nonexistent_run(self):
        import uuid
        response = self.client.get(
            reverse("core:testrun_status", kwargs={"pk": uuid.uuid4()})
        )
        self.assertEqual(response.status_code, 404)


# ---------------------------------------------------------------------------
# TestRunResultsPartialView — HTML partial endpoint
# ---------------------------------------------------------------------------


class TestRunResultsPartialViewTests(DjangoTestCase):
    """Tests for the /runs/<pk>/results-partial/ HTML fragment endpoint."""

    def setUp(self):
        self.user = User.objects.create_user(username="partialuser", password="testpass123")
        self.tc = TestCase.objects.create(name="Partial TC", created_by=self.user)
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="p.csv",
            column_names=["input_text"],
            input_columns=["input_text"],
            output_columns=[],
            row_count=1,
            uploaded_by=self.user,
        )
        self.mc = ModelConfig.objects.create(
            name="Partial MC",
            provider=Provider.LOCAL,
            model_name="llama",
            created_by=self.user,
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="Partial PT",
            version_number=1,
            template_text="{input_text}",
            response_format=ResponseFormat.FREE_TEXT,
            created_by=self.user,
        )
        self.row = TestCaseRow.objects.create(
            version=self.version,
            row_number=1,
            input_fields={"input_text": "hello"},
            expected_output_fields={},
        )
        self.run = TestRun.objects.create(
            test_case_version=self.version,
            prompt_template=self.pt,
            model_config=self.mc,
            prompt_snapshot=self.pt.template_text,
            rows_total=1,
            created_by=self.user,
        )
        self.client.login(username="partialuser", password="testpass123")

    def test_requires_login(self):
        self.client.logout()
        response = self.client.get(
            reverse("core:testrun_results_partial", kwargs={"pk": self.run.pk})
        )
        self.assertEqual(response.status_code, 302)

    def test_returns_html_fragment(self):
        response = self.client.get(
            reverse("core:testrun_results_partial", kwargs={"pk": self.run.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response["Content-Type"])

    def test_empty_when_no_results(self):
        response = self.client.get(
            reverse("core:testrun_results_partial", kwargs={"pk": self.run.pk})
        )
        self.assertEqual(response.status_code, 200)
        # No <tr> elements when there are no results
        self.assertNotContains(response, "<tr")

    def test_contains_result_row_when_results_exist(self):
        TestRunResult.objects.create(
            test_run=self.run,
            test_case_row=self.row,
            prompt_sent="hello",
            raw_response="world",
            status="success",
        )
        response = self.client.get(
            reverse("core:testrun_results_partial", kwargs={"pk": self.run.pk})
        )
        self.assertContains(response, "<tr")
        self.assertContains(response, "world")

    def test_404_for_nonexistent_run(self):
        import uuid
        response = self.client.get(
            reverse("core:testrun_results_partial", kwargs={"pk": uuid.uuid4()})
        )
        self.assertEqual(response.status_code, 404)


# ---------------------------------------------------------------------------
# Task cancellation — execute_test_run respects CANCELLED status mid-loop
# ---------------------------------------------------------------------------


class ExecuteTestRunCancellationTests(TransactionTestCase):
    """Verify the task stops making LLM calls when status is set to CANCELLED.

    Uses TransactionTestCase so a CANCELLED write from a pool thread is visible
    to the main task thread's refresh_from_db (Django TestCase wraps each test
    in a transaction that hides cross-thread commits on SQLite).
    """

    def setUp(self):
        self.user = User.objects.create_user(username="taskcancel", password="testpass123")
        self.tc = TestCase.objects.create(name="Task Cancel TC", created_by=self.user)
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="tc.csv",
            column_names=["input_text"],
            input_columns=["input_text"],
            output_columns=[],
            row_count=3,
            uploaded_by=self.user,
        )
        for i in range(1, 4):
            TestCaseRow.objects.create(
                version=self.version,
                row_number=i,
                input_fields={"input_text": f"row{i}"},
                expected_output_fields={},
            )
        self.mc = ModelConfig.objects.create(
            name="Task MC",
            provider=Provider.LOCAL,
            model_name="llama",
            rate_limit_rpm=0,
            created_by=self.user,
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="Task PT",
            version_number=1,
            template_text="{input_text}",
            response_format=ResponseFormat.FREE_TEXT,
            created_by=self.user,
        )

    def test_task_stops_processing_after_cancel(self):
        """After the first row, set status to CANCELLED; only one LLM call should be made."""
        from unittest.mock import patch, call as mock_call

        run = TestRun.objects.create(
            test_case_version=self.version,
            prompt_template=self.pt,
            model_config=self.mc,
            prompt_snapshot=self.pt.template_text,
            status=RunStatus.PENDING,
            created_by=self.user,
        )

        call_count = {"n": 0}

        def fake_llm(model_config, prompt, **kwargs):
            call_count["n"] += 1
            # After the first call, cancel the run so the loop exits next iteration
            if call_count["n"] == 1:
                TestRun.objects.filter(pk=run.pk).update(status=RunStatus.CANCELLED)
            return {"text": "ok", "input_tokens": 1, "output_tokens": 1, "latency_ms": 10}

        with patch("core.tasks.call_llm", side_effect=fake_llm):
            with patch("core.tasks.get_limiter") as mock_limiter:
                mock_limiter.return_value.wait_if_needed = lambda: None
                from core.tasks import execute_test_run
                execute_test_run(str(run.pk))

        self.assertEqual(call_count["n"], 1, "Should have stopped after 1 LLM call")
        run.refresh_from_db()
        self.assertEqual(run.status, RunStatus.CANCELLED)

    def test_task_marks_completed_when_not_cancelled(self):
        """All rows processed → status should be COMPLETED."""
        from unittest.mock import patch

        run = TestRun.objects.create(
            test_case_version=self.version,
            prompt_template=self.pt,
            model_config=self.mc,
            prompt_snapshot=self.pt.template_text,
            status=RunStatus.PENDING,
            created_by=self.user,
        )

        def fake_llm(model_config, prompt, **kwargs):
            return {"text": "ok", "input_tokens": 1, "output_tokens": 1, "latency_ms": 10}

        with patch("core.tasks.call_llm", side_effect=fake_llm):
            with patch("core.tasks.get_limiter") as mock_limiter:
                mock_limiter.return_value.wait_if_needed = lambda: None
                from core.tasks import execute_test_run
                execute_test_run(str(run.pk))

        run.refresh_from_db()
        self.assertEqual(run.status, RunStatus.COMPLETED)


# ---------------------------------------------------------------------------
# Rate limiter tests
# ---------------------------------------------------------------------------


class RateLimiterTests(DjangoTestCase):
    """Unit tests for the RateLimiter concurrency semaphore and RPM throttle."""

    def test_context_manager_allows_up_to_max_concurrency(self):
        """Semaphore should allow exactly max_concurrency threads inside at once."""
        import threading
        import time
        from core.services.rate_limiter import RateLimiter

        limiter = RateLimiter(requests_per_minute=600, max_concurrency=2)
        inside = []
        blocked = threading.Event()
        both_entered = threading.Barrier(2)

        def worker():
            with limiter:
                inside.append(1)
                both_entered.wait(timeout=2)
                blocked.wait(timeout=2)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        # Give both threads time to acquire slots (includes small RPM sleep).
        deadline = time.monotonic() + 2
        while len(inside) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)

        self.assertEqual(len(inside), 2)
        blocked.set()
        t1.join(timeout=2)
        t2.join(timeout=2)

    def test_wait_if_needed_respects_rpm(self):
        """Sequential calls should be spaced by at least min_interval."""
        import time
        from core.services.rate_limiter import RateLimiter

        limiter = RateLimiter(requests_per_minute=120)  # 0.5s interval
        limiter.wait_if_needed()
        t0 = time.monotonic()
        limiter.wait_if_needed()
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 0.4)  # allow small timing jitter

    def test_get_limiter_returns_same_instance(self):
        """Same model config id should return the same limiter object."""
        from core.services.rate_limiter import get_limiter, _limiters
        _limiters.clear()
        l1 = get_limiter("model-abc", 60, 1)
        l2 = get_limiter("model-abc", 60, 1)
        self.assertIs(l1, l2)

    def test_get_limiter_recreates_on_setting_change(self):
        """If concurrency changes, a new limiter should be created."""
        from core.services.rate_limiter import get_limiter, _limiters
        _limiters.clear()
        l1 = get_limiter("model-xyz", 60, 1)
        l2 = get_limiter("model-xyz", 60, 3)
        self.assertIsNot(l1, l2)


# ---------------------------------------------------------------------------
# Concurrent execute_test_run tests
# ---------------------------------------------------------------------------


class ExecuteTestRunConcurrencyTests(DjangoTestCase):
    """Verify that max_concurrency > 1 dispatches rows in parallel."""

    def setUp(self):
        self.user = User.objects.create_user(username="concuser", password="testpass123")
        self.tc = TestCase.objects.create(name="Conc TC", created_by=self.user)
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="c.csv",
            column_names=["input_text"],
            input_columns=["input_text"],
            output_columns=[],
            row_count=4,
            uploaded_by=self.user,
        )
        for i in range(1, 5):
            TestCaseRow.objects.create(
                version=self.version,
                row_number=i,
                input_fields={"input_text": f"row{i}"},
                expected_output_fields={},
            )
        self.mc = ModelConfig.objects.create(
            name="Conc MC",
            provider=Provider.LOCAL,
            model_name="llama",
            rate_limit_rpm=600,
            max_concurrency=3,
            created_by=self.user,
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="Conc PT",
            version_number=1,
            template_text="{input_text}",
            response_format=ResponseFormat.FREE_TEXT,
            created_by=self.user,
        )

    def test_all_rows_processed_with_concurrency(self):
        """All rows should be saved even when max_concurrency > 1."""
        from unittest.mock import patch
        from core.tasks import execute_test_run

        run = TestRun.objects.create(
            test_case_version=self.version,
            prompt_template=self.pt,
            model_config=self.mc,
            prompt_snapshot=self.pt.template_text,
            status=RunStatus.PENDING,
            created_by=self.user,
        )

        def fake_llm(model_config, prompt, **kwargs):
            return {"text": "ok", "input_tokens": 1, "output_tokens": 1, "latency_ms": 5}

        with patch("core.tasks.call_llm", side_effect=fake_llm):
            with patch("core.tasks.get_limiter") as mock_limiter:
                mock_limiter.return_value.wait_if_needed = lambda: None
                execute_test_run(str(run.pk))

        run.refresh_from_db()
        self.assertEqual(run.status, RunStatus.COMPLETED)
        self.assertEqual(run.rows_completed, 4)
        self.assertEqual(TestRunResult.objects.filter(test_run=run).count(), 4)

    def test_model_config_default_max_concurrency_is_one(self):
        """New ModelConfig instances should default to sequential (max_concurrency=1)."""
        mc = ModelConfig.objects.create(
            name="Default Conc MC",
            provider=Provider.LOCAL,
            model_name="llama",
            created_by=self.user,
        )
        self.assertEqual(mc.max_concurrency, 1)


class EffectiveMaxConcurrencyTests(DjangoTestCase):
    """Hard cap protects the Postgres connection budget."""

    def test_effective_max_concurrency_clamps_to_settings(self):
        from django.test import override_settings

        from core.tasks import _effective_max_concurrency

        with override_settings(MAX_MODEL_CONCURRENCY=4):
            self.assertEqual(_effective_max_concurrency(1), 1)
            self.assertEqual(_effective_max_concurrency(4), 4)
            self.assertEqual(_effective_max_concurrency(99), 4)
            self.assertEqual(_effective_max_concurrency(None), 1)
            self.assertEqual(_effective_max_concurrency(0), 1)


class CallRowNoOrmTests(DjangoTestCase):
    """Pool workers must not open Django DB connections during LLM waits."""

    def test_call_row_skips_when_cancel_event_set(self):
        import threading
        from unittest.mock import MagicMock, patch

        from core.tasks import _call_row

        cancel_event = threading.Event()
        cancel_event.set()
        limiter = MagicMock()
        row = MagicMock()
        row.input_fields = {"input_text": "hi"}

        with patch("core.tasks.call_llm") as mock_llm:
            with patch("core.tasks.TestRun.objects") as mock_qs:
                result = _call_row(
                    cancel_event, limiter, MagicMock(), "{input_text}", 0.0, False, row
                )

        self.assertEqual(result[1], None)
        mock_llm.assert_not_called()
        mock_qs.assert_not_called()
        limiter.wait_if_needed.assert_not_called()

    def test_call_row_does_not_query_orm(self):
        import threading
        from unittest.mock import MagicMock, patch

        from core.tasks import _call_row

        cancel_event = threading.Event()
        limiter = MagicMock()
        row = MagicMock()
        row.input_fields = {"input_text": "hi"}
        model_config = MagicMock()

        with patch("core.tasks.call_llm", return_value={"text": "ok", "input_tokens": 1, "output_tokens": 1, "latency_ms": 1, "parsed": None}) as mock_llm:
            with patch("core.tasks.TestRun.objects") as mock_qs:
                row_out, result = _call_row(
                    cancel_event, limiter, model_config, "{input_text}", 0.0, False, row
                )

        self.assertIs(row_out, row)
        self.assertEqual(result["text"], "ok")
        mock_llm.assert_called_once()
        mock_qs.assert_not_called()


class KeywordEvalTaskTests(DjangoTestCase):
    """Keyword evaluation runs as a Celery task (not a web-process thread)."""

    def setUp(self):
        self.user = User.objects.create_user(username="keywordeval", password="testpass123")
        self.tc = TestCase.objects.create(name="KW TC", created_by=self.user)
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="kw.csv",
            column_names=["input_text", "output_answer"],
            input_columns=["input_text"],
            output_columns=["output_answer"],
            row_count=1,
            uploaded_by=self.user,
        )
        self.row = TestCaseRow.objects.create(
            version=self.version,
            row_number=1,
            input_fields={"input_text": "hello"},
            expected_output_fields={"output_answer": "world"},
        )
        self.mc = ModelConfig.objects.create(
            name="KW MC",
            provider=Provider.LOCAL,
            model_name="llama",
            created_by=self.user,
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="KW PT",
            version_number=1,
            template_text="{input_text}",
            response_format=ResponseFormat.FREE_TEXT,
            created_by=self.user,
        )
        self.test_run = TestRun.objects.create(
            test_case_version=self.version,
            prompt_template=self.pt,
            model_config=self.mc,
            prompt_snapshot=self.pt.template_text,
            status=RunStatus.COMPLETED,
            created_by=self.user,
        )
        TestRunResult.objects.create(
            test_run=self.test_run,
            test_case_row=self.row,
            prompt_sent="hello",
            raw_response="world",
            status=ResultStatus.SUCCESS,
        )
        self.config = EvaluationConfig.objects.create(
            test_case=self.tc,
            name="KW Config",
            eval_type=EvalType.KEYWORD_MATCH,
            scoring_criteria={
                "checks": [
                    {"name": "has_world", "type": "contains_phrase", "phrase": "world"}
                ]
            },
            created_by=self.user,
        )

    def test_execute_keyword_eval_completes(self):
        from core.tasks import execute_keyword_eval

        eval_run = EvaluationRun.objects.create(
            evaluation_config=self.config,
            test_run=self.test_run,
            created_by=self.user,
        )
        execute_keyword_eval(eval_run.pk)
        eval_run.refresh_from_db()
        self.assertEqual(eval_run.status, EvalRunStatus.COMPLETED)
        self.assertEqual(
            EvaluationResult.objects.filter(evaluation_run=eval_run).count(), 1
        )

    def test_create_view_dispatches_keyword_eval_task(self):
        from unittest.mock import patch

        self.client.login(username="keywordeval", password="testpass123")
        with patch("core.views.evaluations.dispatch_task") as mock_dispatch:
            response = self.client.post(
                reverse("core:evaluationrun_create", args=[self.test_run.pk]),
                {"evaluation_config": str(self.config.pk)},
            )
        self.assertEqual(response.status_code, 302)
        mock_dispatch.assert_called_once()
        from core.tasks import execute_keyword_eval

        self.assertIs(mock_dispatch.call_args.args[0], execute_keyword_eval)


# ---------------------------------------------------------------------------
# Phase A — ModelConfig agent fields
# ---------------------------------------------------------------------------


class ModelConfigAgentFieldsTests(DjangoTestCase):
    """is_agent + agent_alias fields on ModelConfig."""

    def setUp(self):
        self.user = User.objects.create_user(username="agentuser", password="testpass123")

    def test_is_agent_defaults_to_false(self):
        mc = ModelConfig.objects.create(
            name="Plain", provider=Provider.OPENAI, model_name="gpt-4",
            created_by=self.user,
        )
        self.assertFalse(mc.is_agent)
        self.assertIsNone(mc.agent_alias)

    def test_agent_config_roundtrip(self):
        mc = ModelConfig.objects.create(
            name="Agent Clinical",
            provider=Provider.CUSTOM,
            api_endpoint="http://agents:8080",
            model_name="clinical_note_analysis",
            is_agent=True,
            agent_alias="clinical-notes",
            created_by=self.user,
        )
        mc.refresh_from_db()
        self.assertTrue(mc.is_agent)
        self.assertEqual(mc.agent_alias, "clinical-notes")

    def test_agent_alias_unique(self):
        ModelConfig.objects.create(
            name="A", provider=Provider.CUSTOM, model_name="p1",
            is_agent=True, agent_alias="shared", created_by=self.user,
        )
        from django.db import IntegrityError, transaction
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ModelConfig.objects.create(
                    name="B", provider=Provider.CUSTOM, model_name="p2",
                    is_agent=True, agent_alias="shared", created_by=self.user,
                )

    def test_multiple_non_agent_configs_allowed_with_null_alias(self):
        # unique=True on a nullable field — multiple NULLs must still be allowed.
        ModelConfig.objects.create(
            name="One", provider=Provider.OPENAI, model_name="gpt-4", created_by=self.user
        )
        ModelConfig.objects.create(
            name="Two", provider=Provider.OPENAI, model_name="gpt-4", created_by=self.user
        )
        self.assertEqual(ModelConfig.objects.filter(agent_alias__isnull=True).count(), 2)


class ModelConfigFormAgentValidationTests(DjangoTestCase):
    """ModelConfigForm enforces agent_alias when is_agent=True."""

    def setUp(self):
        self.user = User.objects.create_user(username="formuser", password="testpass123")

    def _payload(self, **overrides):
        base = {
            "name": "Test",
            "provider": Provider.CUSTOM,
            "auth_type": AuthType.API_KEY,
            "api_endpoint": "http://agents.example.com:8080",
            "api_key": "",
            "azure_tenant_id": "",
            "azure_client_id": "",
            "azure_client_secret": "",
            "azure_token_scope": "https://cognitiveservices.azure.com/.default",
            "model_name": "clinical_note_analysis",
            "default_temperature": "0.0",
            "default_max_tokens": "4096",
            "default_timeout": "120.0",
            "rate_limit_rpm": "60",
            "max_concurrency": "1",
            "is_agent": "",
            "agent_alias": "",
            "is_active": "on",
        }
        base.update(overrides)
        return base

    def test_agent_without_alias_is_invalid(self):
        from core.forms import ModelConfigForm
        form = ModelConfigForm(data=self._payload(is_agent="on", agent_alias=""))
        self.assertFalse(form.is_valid())
        self.assertIn("agent_alias", form.errors)

    def test_agent_with_alias_is_valid(self):
        from core.forms import ModelConfigForm
        form = ModelConfigForm(data=self._payload(is_agent="on", agent_alias="clinical"))
        self.assertTrue(form.is_valid(), form.errors)

    def test_create_saves_new_uuid_instance_after_created_by_is_assigned(self):
        from core.forms import ModelConfigForm

        form = ModelConfigForm(data=self._payload(is_agent="on", agent_alias="clinical"))
        self.assertTrue(form.is_valid(), form.errors)

        form.instance.created_by = self.user
        saved = form.save()

        self.assertIsNotNone(saved.pk)
        self.assertTrue(ModelConfig.objects.filter(pk=saved.pk).exists())

    def test_alias_cleared_when_is_agent_false(self):
        from core.forms import ModelConfigForm
        form = ModelConfigForm(data=self._payload(is_agent="", agent_alias="stray"))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data["agent_alias"])


class ModelConfigFormAzureAuthTests(DjangoTestCase):
    """ModelConfigForm validates Azure app-registration credentials safely."""

    def setUp(self):
        self.user = User.objects.create_user(username="azureform", password="testpass123")

    def _payload(self, **overrides):
        base = {
            "name": "Azure Model",
            "provider": Provider.AZURE_OPENAI,
            "auth_type": AuthType.AZURE_CLIENT_SECRET,
            "api_endpoint": "https://example.openai.azure.com/openai/deployments/gpt-4",
            "api_key": "",
            "azure_tenant_id": "72f988bf-86f1-41af-91ab-2d7cd011db47",
            "azure_client_id": "11111111-2222-3333-4444-555555555555",
            "azure_client_secret": "new-secret",
            "azure_token_scope": "https://cognitiveservices.azure.com/.default",
            "model_name": "gpt-4",
            "default_temperature": "0.0",
            "default_max_tokens": "4096",
            "default_timeout": "120.0",
            "rate_limit_rpm": "60",
            "max_concurrency": "1",
            "is_agent": "",
            "agent_alias": "",
            "is_active": "on",
        }
        base.update(overrides)
        return base

    def test_azure_app_registration_requires_secret_on_create(self):
        from core.forms import ModelConfigForm

        form = ModelConfigForm(data=self._payload(azure_client_secret=""))

        self.assertFalse(form.is_valid())
        self.assertIn("azure_client_secret", form.errors)

    def test_azure_app_registration_validates_uuid_fields(self):
        from core.forms import ModelConfigForm

        form = ModelConfigForm(
            data=self._payload(
                azure_tenant_id="not-a-uuid",
                azure_client_id="also-not-a-uuid",
            )
        )

        self.assertFalse(form.is_valid())
        self.assertIn("azure_tenant_id", form.errors)
        self.assertIn("azure_client_id", form.errors)

    def test_azure_app_registration_is_limited_to_azure_providers(self):
        from core.forms import ModelConfigForm

        form = ModelConfigForm(data=self._payload(provider=Provider.OPENAI))

        self.assertFalse(form.is_valid())
        self.assertIn("auth_type", form.errors)

    def test_blank_secret_on_edit_preserves_existing_secret(self):
        from core.forms import ModelConfigForm

        mc = ModelConfig.objects.create(
            name="Azure Existing",
            provider=Provider.AZURE_OPENAI,
            auth_type=AuthType.AZURE_CLIENT_SECRET,
            api_endpoint="https://example.openai.azure.com/openai/deployments/gpt-4",
            model_name="gpt-4",
            azure_tenant_id="72f988bf-86f1-41af-91ab-2d7cd011db47",
            azure_client_id="11111111-2222-3333-4444-555555555555",
            azure_client_secret="existing-secret",
            created_by=self.user,
        )

        form = ModelConfigForm(
            data=self._payload(name="Azure Existing Updated", azure_client_secret=""),
            instance=mc,
        )

        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertEqual(saved.azure_client_secret, "existing-secret")

    def test_api_key_mode_clears_azure_credentials(self):
        from core.forms import ModelConfigForm

        mc = ModelConfig.objects.create(
            name="Azure Existing",
            provider=Provider.AZURE_OPENAI,
            auth_type=AuthType.AZURE_CLIENT_SECRET,
            api_endpoint="https://example.openai.azure.com/openai/deployments/gpt-4",
            model_name="gpt-4",
            azure_tenant_id="72f988bf-86f1-41af-91ab-2d7cd011db47",
            azure_client_id="11111111-2222-3333-4444-555555555555",
            azure_client_secret="existing-secret",
            created_by=self.user,
        )

        form = ModelConfigForm(
            data=self._payload(
                auth_type=AuthType.API_KEY,
                api_key="azure-api-key",
                azure_tenant_id="",
                azure_client_id="",
                azure_client_secret="",
            ),
            instance=mc,
        )

        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertEqual(saved.api_key, "azure-api-key")
        self.assertEqual(saved.azure_tenant_id, "")
        self.assertEqual(saved.azure_client_id, "")
        self.assertEqual(saved.azure_client_secret, "")


# ---------------------------------------------------------------------------
# Phase A — llm_client dispatches agent calls
# ---------------------------------------------------------------------------


class LLMClientAgentDispatchTests(DjangoTestCase):
    """When ModelConfig.is_agent is True, call_llm treats the response as a
    clinical_graphs agent output and surfaces the graph state."""

    def setUp(self):
        self.user = User.objects.create_user(username="dispatch", password="testpass123")
        self.mc = ModelConfig.objects.create(
            name="Agents",
            provider=Provider.CUSTOM,
            api_endpoint="http://agents:8080",
            model_name="clinical_note_analysis",
            is_agent=True,
            agent_alias="clinical",
            created_by=self.user,
        )

    def test_call_llm_surfaces_agent_state_as_parsed(self):
        """If the agents service returns message.parsed, call_llm exposes it
        as the top-level `parsed` field (no JSON-parsing of `content`)."""
        from unittest.mock import patch, MagicMock
        from core.services.llm_client import call_llm

        agent_state = {"summary": "s", "problems": ["p1", "p2"]}
        fake_response = MagicMock()
        fake_response.status_code = 200
        fake_response.json.return_value = {
            "id": "chatcmpl-x",
            "object": "chat.completion",
            "model": "clinical_note_analysis",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": '{"summary": "s", "problems": ["p1", "p2"]}',
                        "parsed": agent_state,
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
        }
        fake_response.headers = {"X-Query-Id": "q-123"}

        with patch("httpx.Client") as mock_client_cls:
            client = MagicMock()
            client.post.return_value = fake_response
            mock_client_cls.return_value.__enter__.return_value = client

            result = call_llm(self.mc, prompt="hello")

        self.assertIsNone(result.get("error"))
        self.assertEqual(result["parsed"], agent_state)
        self.assertEqual(result["agent_state"], agent_state)
        self.assertEqual(result["query_id"], "q-123")
        self.assertEqual(result["input_tokens"], 10)
        self.assertEqual(result["output_tokens"], 20)

        # Agent requests must NOT send temperature/max_tokens to the agents
        # service — those are no-ops there and some versions 422 on them.
        _, kwargs = client.post.call_args
        payload = kwargs["json"]
        self.assertEqual(payload["model"], "clinical_note_analysis")
        self.assertNotIn("temperature", payload)
        self.assertNotIn("max_tokens", payload)

    def test_call_llm_skips_think_tag_stripping_for_agents(self):
        """Agent responses are structured JSON, not chain-of-thought text."""
        from unittest.mock import patch, MagicMock
        from core.services.llm_client import call_llm

        fake_response = MagicMock()
        fake_response.status_code = 200
        fake_response.json.return_value = {
            "choices": [{"message": {"content": "<think>internal</think>{\"ok\": true}"}}],
            "usage": {},
        }
        fake_response.headers = {}
        with patch("httpx.Client") as mock_client_cls:
            client = MagicMock()
            client.post.return_value = fake_response
            mock_client_cls.return_value.__enter__.return_value = client
            result = call_llm(self.mc, prompt="x")

        self.assertIn("<think>", result["text"])


# ---------------------------------------------------------------------------
# Phase A — llm_providers.yaml generator
# ---------------------------------------------------------------------------


class LLMProvidersYAMLBuilderTests(DjangoTestCase):
    """Pure-function tests for build_providers_document / dump_yaml."""

    def setUp(self):
        self.user = User.objects.create_user(username="yaml", password="testpass123")

    def test_agent_configs_are_excluded(self):
        from core.services.llm_providers_yaml import build_providers_document
        ModelConfig.objects.create(
            name="Real", provider=Provider.OPENAI, model_name="gpt-4",
            created_by=self.user,
        )
        ModelConfig.objects.create(
            name="Agent", provider=Provider.CUSTOM, model_name="ptrn",
            is_agent=True, agent_alias="a", created_by=self.user,
        )
        doc = build_providers_document()
        self.assertEqual(len(doc["providers"]), 1)
        self.assertEqual(doc["providers"][0]["models"][0]["name"], "gpt-4")

    def test_inactive_configs_are_excluded(self):
        from core.services.llm_providers_yaml import build_providers_document
        ModelConfig.objects.create(
            name="Off", provider=Provider.OPENAI, model_name="x",
            is_active=False, created_by=self.user,
        )
        doc = build_providers_document()
        self.assertEqual(doc["providers"], [])

    def test_provider_type_mapping(self):
        from core.services.llm_providers_yaml import build_providers_document
        cases = [
            (Provider.ANTHROPIC, "anthropic"),
            (Provider.OPENAI, "openai"),
            (Provider.VLLM, "openai_compatible"),
            (Provider.AZURE_OPENAI, "openai_compatible"),
            (Provider.AZURE_AI_FOUNDRY, "openai_compatible"),
            (Provider.LOCAL, "openai_compatible"),
            (Provider.CUSTOM, "openai_compatible"),
        ]
        for prov, expected_type in cases:
            with self.subTest(prov=prov):
                ModelConfig.objects.all().delete()
                ModelConfig.objects.create(
                    name="X", provider=prov, model_name="m",
                    api_endpoint="http://host",
                    created_by=self.user,
                )
                doc = build_providers_document()
                self.assertEqual(doc["providers"][0]["type"], expected_type)

    def test_secrets_are_not_inlined(self):
        from core.services.llm_providers_yaml import build_providers_document, dump_yaml
        ModelConfig.objects.create(
            name="With Key", provider=Provider.OPENAI, model_name="gpt-4",
            api_key="sk-super-secret-abc123", created_by=self.user,
        )
        rendered = dump_yaml(build_providers_document())
        self.assertNotIn("sk-super-secret-abc123", rendered)
        self.assertIn("api_key_env", rendered)

    def test_endpoint_becomes_base_url_default(self):
        from core.services.llm_providers_yaml import build_providers_document
        ModelConfig.objects.create(
            name="vllm", provider=Provider.VLLM, model_name="qwen",
            api_endpoint="http://vllm:8000/v1", created_by=self.user,
        )
        doc = build_providers_document()
        self.assertEqual(doc["providers"][0]["base_url_default"], "http://vllm:8000/v1")
        self.assertIn("base_url_env", doc["providers"][0])

    def test_anthropic_without_endpoint_omits_base_url(self):
        from core.services.llm_providers_yaml import build_providers_document
        ModelConfig.objects.create(
            name="claude", provider=Provider.ANTHROPIC, model_name="claude-sonnet-4-5",
            created_by=self.user,
        )
        doc = build_providers_document()
        entry = doc["providers"][0]
        self.assertNotIn("base_url_env", entry)
        self.assertNotIn("base_url_default", entry)


class GenerateLLMProvidersYAMLCommandTests(DjangoTestCase):
    """The management command writes a valid YAML document to disk."""

    def setUp(self):
        self.user = User.objects.create_user(username="cmd", password="testpass123")

    def test_writes_file_at_given_path(self):
        import tempfile
        from io import StringIO
        from pathlib import Path
        from django.core.management import call_command

        ModelConfig.objects.create(
            name="M", provider=Provider.OPENAI, model_name="gpt-4", created_by=self.user,
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "llm_providers.yaml"
            call_command("generate_llm_providers_yaml", output=out, stdout=StringIO())
            self.assertTrue(out.exists())
            content = out.read_text()
            self.assertIn("AUTO-GENERATED", content)
            self.assertIn("providers", content)
            self.assertIn("gpt-4", content)

    def test_dry_run_writes_nothing(self):
        import tempfile
        from io import StringIO
        from pathlib import Path
        from django.core.management import call_command

        ModelConfig.objects.create(
            name="M", provider=Provider.OPENAI, model_name="gpt-4", created_by=self.user,
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "llm_providers.yaml"
            call_command("generate_llm_providers_yaml", output=out, dry_run=True, stdout=StringIO())
            self.assertFalse(out.exists())

    def test_print_flag_emits_yaml_to_stdout(self):
        from io import StringIO
        from django.core.management import call_command

        ModelConfig.objects.create(
            name="M", provider=Provider.OPENAI, model_name="gpt-4", created_by=self.user,
        )
        buf = StringIO()
        call_command("generate_llm_providers_yaml", "--print", stdout=buf)
        output = buf.getvalue()
        self.assertIn("providers", output)
        self.assertIn("gpt-4", output)


class AutoGenerateYAMLSignalTests(DjangoTestCase):
    """Post-save signal regenerates the YAML only when the setting is enabled."""

    def setUp(self):
        self.user = User.objects.create_user(username="sig", password="testpass123")

    def test_signal_noop_when_setting_disabled(self):
        from unittest.mock import patch
        with patch("core.signals._regenerate_yaml") as mock_regen:
            ModelConfig.objects.create(
                name="X", provider=Provider.OPENAI, model_name="gpt-4",
                created_by=self.user,
            )
            mock_regen.assert_not_called()

    def test_signal_runs_when_setting_enabled(self):
        from unittest.mock import patch
        from django.test import override_settings
        with override_settings(AUTO_GENERATE_LLM_PROVIDERS_YAML=True):
            with patch("core.signals._regenerate_yaml") as mock_regen:
                ModelConfig.objects.create(
                    name="Y", provider=Provider.OPENAI, model_name="gpt-4",
                    created_by=self.user,
                )
                mock_regen.assert_called()

    def test_signal_swallows_errors(self):
        """Failures in YAML regeneration must never block a ModelConfig save."""
        from unittest.mock import patch
        from django.test import override_settings
        with override_settings(AUTO_GENERATE_LLM_PROVIDERS_YAML=True):
            with patch(
                "core.signals._regenerate_yaml",
                side_effect=RuntimeError("disk full"),
            ):
                mc = ModelConfig.objects.create(
                    name="Z", provider=Provider.OPENAI, model_name="gpt-4",
                    created_by=self.user,
                )
                # Save succeeded despite regeneration exception
                self.assertIsNotNone(mc.pk)


# ---------------------------------------------------------------------------
# Pagination tests
# ---------------------------------------------------------------------------

class TestRunDetailPaginationTests(DjangoTestCase):
    """Pagination on the test-run detail page."""

    def setUp(self):
        self.user = User.objects.create_user("pag_user", password="pw")
        self.client.force_login(self.user)
        model_config = ModelConfig.objects.create(
            name="pag_model", model_name="gpt-4o", provider=Provider.OPENAI,
            created_by=self.user,
        )
        test_case = TestCase.objects.create(name="TC Pag", created_by=self.user)
        version = TestCaseVersion.objects.create(
            test_case=test_case,
            version_number=1,
            original_filename="pag.csv",
            uploaded_by=self.user,
        )
        prompt = PromptTemplate.objects.create(
            test_case=test_case, name="P Pag", template_text="x", created_by=self.user,
        )
        self.run = TestRun.objects.create(
            test_case_version=version,
            prompt_template=prompt,
            model_config=model_config,
            status=RunStatus.COMPLETED,
            rows_total=120,
            rows_completed=120,
            created_by=self.user,
        )
        for i in range(1, 121):
            row = TestCaseRow.objects.create(
                version=version, row_number=i, input_fields={"q": f"q{i}"},
            )
            TestRunResult.objects.create(
                test_run=self.run,
                test_case_row=row,
                status=ResultStatus.SUCCESS,
                raw_response="ok",
            )

    def _url(self, **params):
        url = reverse("core:testrun_detail", kwargs={"pk": self.run.pk})
        if params:
            url += "?" + "&".join(f"{k}={v}" for k, v in params.items())
        return url

    def test_default_page_size_is_50(self):
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["is_paginated"])
        self.assertEqual(len(response.context["page_results"]), 50)
        self.assertEqual(response.context["page_size"], 50)

    def test_page_2_returns_correct_rows(self):
        response = self.client.get(self._url(page=2))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["page_results"]), 50)
        self.assertEqual(response.context["page_obj"].number, 2)

    def test_page_3_returns_final_20_rows(self):
        response = self.client.get(self._url(page=3))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["page_results"]), 20)

    def test_page_size_100(self):
        response = self.client.get(self._url(page_size=100))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["page_results"]), 100)
        self.assertEqual(response.context["page_size"], 100)

    def test_page_size_clamped_above_100(self):
        response = self.client.get(self._url(page_size=9999))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_size"], 100)

    def test_is_tail_page_false_for_completed_run(self):
        response = self.client.get(self._url())
        self.assertFalse(response.context["is_tail_page"])

    def test_is_tail_page_true_on_last_page_of_active_run(self):
        self.run.status = RunStatus.RUNNING
        self.run.save(update_fields=["status"])
        # 120 rows / 50 per page = 3 pages; page 3 is the tail
        response = self.client.get(self._url(page=3))
        self.assertTrue(response.context["is_tail_page"])

    def test_is_tail_page_false_on_sealed_page_of_active_run(self):
        self.run.status = RunStatus.RUNNING
        self.run.save(update_fields=["status"])
        response = self.client.get(self._url(page=1))
        self.assertFalse(response.context["is_tail_page"])


class TestRunResultsPartialPaginationTests(DjangoTestCase):
    """Paginated HTMX partial view."""

    def setUp(self):
        self.user = User.objects.create_user("partial_pag_user", password="pw")
        self.client.force_login(self.user)
        model_config = ModelConfig.objects.create(
            name="partial_model", model_name="gpt-4o", provider=Provider.OPENAI,
            created_by=self.user,
        )
        test_case = TestCase.objects.create(name="TC Partial", created_by=self.user)
        version = TestCaseVersion.objects.create(
            test_case=test_case,
            version_number=1,
            original_filename="partial.csv",
            uploaded_by=self.user,
        )
        prompt = PromptTemplate.objects.create(
            test_case=test_case, name="P Partial", template_text="z", created_by=self.user,
        )
        self.run = TestRun.objects.create(
            test_case_version=version,
            prompt_template=prompt,
            model_config=model_config,
            status=RunStatus.RUNNING,
            rows_total=60,
            rows_completed=60,
            created_by=self.user,
        )
        for i in range(1, 61):
            row = TestCaseRow.objects.create(
                version=version, row_number=i, input_fields={"q": f"q{i}"},
            )
            TestRunResult.objects.create(
                test_run=self.run,
                test_case_row=row,
                status=ResultStatus.SUCCESS,
                raw_response="ok",
            )

    def _url(self, **params):
        url = reverse("core:testrun_results_partial", kwargs={"pk": self.run.pk})
        if params:
            url += "?" + "&".join(f"{k}={v}" for k, v in params.items())
        return url

    def test_partial_returns_page_1_default(self):
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["page_results"]), 50)
        self.assertEqual(response.context["page_obj"].number, 1)

    def test_partial_page_2_returns_remainder(self):
        response = self.client.get(self._url(page=2))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["page_results"]), 10)

    def test_is_tail_page_true_on_last_page(self):
        response = self.client.get(self._url(page=2))
        self.assertTrue(response.context["is_tail_page"])

    def test_is_tail_page_false_on_sealed_page(self):
        response = self.client.get(self._url(page=1))
        self.assertFalse(response.context["is_tail_page"])


class EvaluationRunDetailPaginationTests(DjangoTestCase):
    """Pagination on the evaluation-run detail page."""

    def setUp(self):
        self.user = User.objects.create_user("eval_pag_user", password="pw")
        self.client.force_login(self.user)
        model_config = ModelConfig.objects.create(
            name="eval_pag_model", model_name="gpt-4o", provider=Provider.OPENAI,
            created_by=self.user,
        )
        test_case = TestCase.objects.create(name="TC EvalPag", created_by=self.user)
        version = TestCaseVersion.objects.create(
            test_case=test_case,
            version_number=1,
            original_filename="evalpag.csv",
            uploaded_by=self.user,
        )
        prompt = PromptTemplate.objects.create(
            test_case=test_case, name="P EvalPag", template_text="e", created_by=self.user,
        )
        test_run = TestRun.objects.create(
            test_case_version=version,
            prompt_template=prompt,
            model_config=model_config,
            status=RunStatus.COMPLETED,
            rows_total=75,
            rows_completed=75,
            created_by=self.user,
        )
        eval_config = EvaluationConfig.objects.create(
            test_case=test_case,
            name="EC Pag",
            eval_type=EvalType.KEYWORD_MATCH,
            scoring_criteria={},
            created_by=self.user,
        )
        self.eval_run = EvaluationRun.objects.create(
            evaluation_config=eval_config,
            test_run=test_run,
            status=EvalRunStatus.COMPLETED,
            created_by=self.user,
        )
        for i in range(1, 76):
            row = TestCaseRow.objects.create(
                version=version, row_number=i, input_fields={"q": f"q{i}"},
            )
            trr = TestRunResult.objects.create(
                test_run=test_run,
                test_case_row=row,
                status=ResultStatus.SUCCESS,
                raw_response="ok",
            )
            EvaluationResult.objects.create(
                evaluation_run=self.eval_run,
                test_run_result=trr,
                assessor_type=AssessorType.AI,
                assessor_id="keyword_match",
                assessment={},
            )

    def _url(self, **params):
        url = reverse("core:evaluationrun_detail", kwargs={"pk": self.eval_run.pk})
        if params:
            url += "?" + "&".join(f"{k}={v}" for k, v in params.items())
        return url

    def test_default_page_size_is_50(self):
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["is_paginated"])
        self.assertEqual(len(response.context["page_results"]), 50)

    def test_page_2_returns_remaining_rows(self):
        response = self.client.get(self._url(page=2))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["page_results"]), 25)

    def test_page_size_100_fits_all_on_one_page(self):
        response = self.client.get(self._url(page_size=100))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["is_paginated"])
        self.assertEqual(len(response.context["page_results"]), 75)


# ---------------------------------------------------------------------------
# File bundle upload tests
# ---------------------------------------------------------------------------

class FileBundleParserTests(DjangoTestCase):
    def _bundle(self, entries):
        import zipfile

        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for path, content in entries.items():
                archive.writestr(path, content)
        return buffer.getvalue()

    def test_parses_referenced_pdf_and_ignores_unreferenced_file(self):
        from core.services.bundle_parser import parse_attachment_bundle

        content = self._bundle(
            {
                "reports/a.pdf": b"%PDF-1.7\nexample",
                "unused/document.docx": b"not supported",
            },
        )
        parsed = parse_upload(
            b"input_question,file_report,output_answer\nSummarise,reports/a.pdf,ok\n",
            "cases.csv",
        )

        attachments = parse_attachment_bundle(content, parsed)

        self.assertEqual(parsed["file_columns"], ["file_report"])
        self.assertEqual(
            parsed["rows"][0]["file_fields"], {"file_report": "reports/a.pdf"}
        )
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0].relative_path, "reports/a.pdf")
        self.assertEqual(attachments[0].mime_type, "application/pdf")

    def test_referenced_unsupported_file_rejects_bundle(self):
        from core.services.bundle_parser import BundleValidationError, parse_attachment_bundle

        content = self._bundle(
            {"source.docx": b"not supported"},
        )
        parsed = parse_upload(
            b"input_question,file_source\nRead,source.docx\n",
            "cases.csv",
        )

        with self.assertRaises(BundleValidationError) as exc:
            parse_attachment_bundle(content, parsed)
        self.assertIn("source.docx", str(exc.exception))

    def test_rejects_path_traversal_reference(self):
        from core.services.bundle_parser import BundleValidationError, parse_attachment_bundle

        content = self._bundle(
            {"source.pdf": b"%PDF-1.7\nexample"},
        )
        parsed = parse_upload(
            b"input_question,file_source\nRead,../source.pdf\n",
            "cases.csv",
        )

        with self.assertRaises(BundleValidationError) as exc:
            parse_attachment_bundle(content, parsed)
        self.assertIn("Row 1", str(exc.exception))


class FileBundleUploadTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="bundle-user", password="testpass123")
        self.client.force_login(self.user)

    def test_upload_persists_one_attachment_and_row_reference(self):
        import zipfile
        from django.core.files.uploadedfile import SimpleUploadedFile

        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("reports/a.pdf", b"%PDF-1.7\nexample")

        response = self.client.post(
            reverse("core:testcase_upload"),
            {
                "file": SimpleUploadedFile(
                    "cases.csv",
                    b"input_question,file_report\nSummarise,reports/a.pdf\n",
                    "text/csv",
                ),
                "bundle": SimpleUploadedFile(
                    "attachments.zip", buffer.getvalue(), "application/zip"
                ),
            },
        )

        self.assertEqual(response.status_code, 302)
        version = TestCaseVersion.objects.get()
        self.assertEqual(version.file_columns, ["file_report"])
        self.assertEqual(version.attachments.count(), 1)
        self.assertEqual(
            version.rows.get().file_fields, {"file_report": "reports/a.pdf"}
        )

    def test_manifest_file_reference_requires_separate_zip(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        response = self.client.post(
            reverse("core:testcase_upload"),
            {
                "file": SimpleUploadedFile(
                    "cases.csv",
                    b"input_question,file_report\nSummarise,reports/a.pdf\n",
                    "text/csv",
                ),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Upload an attachment ZIP")
        self.assertEqual(TestCaseVersion.objects.count(), 0)


class AttachmentCapabilityTests(DjangoTestCase):
    def test_openai_chat_rejects_pdf_even_when_model_enables_it(self):
        from core.services.llm_client import validate_attachments

        model = ModelConfig(
            name="OpenAI chat",
            provider=Provider.OPENAI,
            model_name="gpt-test",
            attachment_types=["application/pdf"],
        )
        errors = validate_attachments(
            model,
            [{"name": "report.pdf", "mime_type": "application/pdf"}],
        )
        self.assertTrue(errors)
        self.assertIn("Anthropic document adapter", errors[0])

    def test_anthropic_accepts_configured_pdf(self):
        from core.services.llm_client import validate_attachments

        model = ModelConfig(
            name="Claude",
            provider=Provider.ANTHROPIC,
            model_name="claude-test",
            attachment_types=["application/pdf"],
        )
        self.assertEqual(
            validate_attachments(
                model,
                [{"name": "report.pdf", "mime_type": "application/pdf"}],
            ),
            [],
        )

    def test_vllm_accepts_pdf_when_jpeg_is_enabled(self):
        from core.services.llm_client import validate_attachments

        model = ModelConfig(
            name="Qwen vision",
            provider=Provider.VLLM,
            model_name="qwen3.5-9b",
            attachment_types=["image/jpeg"],
        )

        self.assertEqual(
            validate_attachments(
                model,
                [{"name": "report.pdf", "mime_type": "application/pdf"}],
            ),
            [],
        )

    def test_vllm_rasterizes_pdf_into_ordered_jpeg_parts(self):
        from unittest.mock import MagicMock, patch

        from core.services.llm_client import call_llm
        from core.services.pdf_renderer import RenderedPDFPage

        model = ModelConfig(
            name="Qwen vision",
            provider=Provider.VLLM,
            model_name="qwen3.5-9b",
            api_endpoint="http://vllm.test",
            attachment_types=["image/jpeg"],
        )
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "choices": [{"message": {"content": "done"}}],
            "usage": {},
        }
        response.headers = {}
        from core.services.pdf_renderer import PDFRenderResult

        pages = PDFRenderResult(
            pages=[
                RenderedPDFPage(b"jpeg-page-one", 1, 2, 2.0),
                RenderedPDFPage(b"jpeg-page-two", 2, 2, 2.0),
            ]
        )

        with patch("core.services.llm_client.render_pdf_pages", return_value=pages):
            with patch("httpx.Client") as mock_client_cls:
                client = MagicMock()
                client.post.return_value = response
                mock_client_cls.return_value.__enter__.return_value = client

                result = call_llm(
                    model,
                    "Read this report",
                    attachments=[{
                        "name": "reports/a.pdf",
                        "mime_type": "application/pdf",
                        "content": b"%PDF-1.7",
                        "sha256": "a" * 64,
                    }],
                )

        content = client.post.call_args.kwargs["json"]["messages"][0]["content"]
        self.assertEqual(content[0], {"type": "text", "text": "Read this report"})
        self.assertEqual(len(content), 3)
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertTrue(content[2]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(result["attachment_metadata"][0]["delivery_strategy"], "rasterized_pdf_pages")
        self.assertEqual(result["attachment_metadata"][0]["source_name"], "reports/a.pdf")
        self.assertEqual(result["attachment_metadata"][1]["page_number"], 2)

    def test_vllm_skips_llm_when_pdf_render_fails(self):
        from unittest.mock import MagicMock, patch

        from core.services.llm_client import call_llm
        from core.services.pdf_renderer import PDFRenderError

        model = ModelConfig(
            name="Qwen vision",
            provider=Provider.VLLM,
            model_name="qwen3.5-9b",
            api_endpoint="http://vllm.test",
            attachment_types=["image/jpeg"],
        )

        with patch(
            "core.services.llm_client.render_pdf_pages",
            side_effect=PDFRenderError("PDF could not be opened or is encrypted."),
        ):
            with patch("httpx.Client") as mock_client_cls:
                result = call_llm(
                    model,
                    "Read this report",
                    attachments=[{
                        "name": "reports/a.pdf",
                        "mime_type": "application/pdf",
                        "content": b"%PDF-1.7",
                        "sha256": "a" * 64,
                    }],
                )

        mock_client_cls.assert_not_called()
        self.assertIn("Cannot render PDF attachment", result["error"])
        self.assertEqual(result["text"], "")

    def test_vllm_truncates_pdf_pages_with_warning(self):
        from unittest.mock import MagicMock, patch

        from core.services.llm_client import call_llm
        from core.services.pdf_renderer import PDFRenderResult, RenderedPDFPage

        model = ModelConfig(
            name="Qwen vision",
            provider=Provider.VLLM,
            model_name="qwen3.5-9b",
            api_endpoint="http://vllm.test",
            attachment_types=["image/jpeg"],
        )
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "choices": [{"message": {"content": "done"}}],
            "usage": {},
        }
        response.headers = {}
        rendered = PDFRenderResult(
            pages=[RenderedPDFPage(b"jpeg-page-one", 1, 21, 2.0)],
            warnings=(
                "PDF has 21 pages; only the first 20 were sent (model/page limit).",
            ),
        )

        with patch("core.services.llm_client.render_pdf_pages", return_value=rendered):
            with patch("httpx.Client") as mock_client_cls:
                client = MagicMock()
                client.post.return_value = response
                mock_client_cls.return_value.__enter__.return_value = client

                result = call_llm(
                    model,
                    "Read this report",
                    attachments=[{
                        "name": "reports/a.pdf",
                        "mime_type": "application/pdf",
                        "content": b"%PDF-1.7",
                        "sha256": "a" * 64,
                    }],
                )

        self.assertIsNone(result.get("error"))
        self.assertEqual(
            result["warnings"],
            [
                "reports/a.pdf: PDF has 21 pages; only the first 20 were sent "
                "(model/page limit)."
            ],
        )
        content = client.post.call_args.kwargs["json"]["messages"][0]["content"]
        self.assertEqual(len(content), 2)


class PDFRendererTests(DjangoTestCase):
    @staticmethod
    def _minimal_pdf(page_count: int = 1) -> bytes:
        page_refs = " ".join(f"{3 + index} 0 R" for index in range(page_count))
        objects = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            f"<< /Type /Pages /Kids [{page_refs}] /Count {page_count} >>".encode(),
        ]
        for index in range(page_count):
            content_obj = 3 + page_count + index
            objects.append(
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] "
                f"/Resources << >> /Contents {content_obj} 0 R >>".encode()
            )
        for _ in range(page_count):
            objects.append(b"<< /Length 0 >>\nstream\n\nendstream")
        output = bytearray(b"%PDF-1.4\n")
        offsets = [0]
        for index, body in enumerate(objects, start=1):
            offsets.append(len(output))
            output.extend(f"{index} 0 obj\n".encode())
            output.extend(body)
            output.extend(b"\nendobj\n")
        xref_offset = len(output)
        output.extend(f"xref\n0 {len(objects) + 1}\n".encode())
        output.extend(b"0000000000 65535 f \n")
        output.extend(b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets[1:]))
        output.extend(
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n".encode()
        )
        return bytes(output)

    def test_renders_pdf_page_to_jpeg(self):
        from core.services.pdf_renderer import render_pdf_pages

        result = render_pdf_pages(self._minimal_pdf())

        self.assertEqual(len(result.pages), 1)
        self.assertEqual(result.pages[0].page_number, 1)
        self.assertEqual(result.pages[0].page_count, 1)
        self.assertEqual(result.warnings, ())
        self.assertTrue(result.pages[0].content.startswith(b"\xff\xd8\xff"))

    def test_truncates_pages_over_limit_with_warning(self):
        from django.test import override_settings

        from core.services.pdf_renderer import render_pdf_pages

        with override_settings(PDF_MAX_PAGES=1):
            result = render_pdf_pages(self._minimal_pdf(page_count=3))

        self.assertEqual(len(result.pages), 1)
        self.assertEqual(result.pages[0].page_number, 1)
        self.assertEqual(result.pages[0].page_count, 3)
        self.assertEqual(
            result.warnings,
            (
                "PDF has 3 pages; only the first 1 were sent (model/page limit).",
            ),
        )

    def test_rejects_non_positive_rendering_limit(self):
        from django.test import override_settings

        from core.services.pdf_renderer import PDFRenderError, render_pdf_pages

        with override_settings(PDF_MAX_PAGES=0):
            with self.assertRaises(PDFRenderError):
                render_pdf_pages(self._minimal_pdf())

    def test_logs_pdfium_open_failure(self):
        from unittest.mock import patch

        from core.services.pdf_renderer import PDFRenderError, render_pdf_pages

        with patch(
            "core.services.pdf_renderer.pdfium.PdfDocument",
            side_effect=RuntimeError("bad xref"),
        ):
            with patch("core.services.pdf_renderer.logger") as logger:
                with self.assertRaises(PDFRenderError):
                    render_pdf_pages(b"%PDF-1.7\nbroken")
        logger.exception.assert_called_once_with(
            "PDFium could not open an uploaded PDF for rendering."
        )

    def test_pdfium_calls_are_serialised_across_threads(self):
        import threading
        import time
        from unittest.mock import MagicMock, patch

        from core.services.pdf_renderer import PDFRenderError, render_pdf_pages

        active = 0
        max_active = 0
        counter_lock = threading.Lock()

        def fake_document(_content):
            nonlocal active, max_active
            with counter_lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with counter_lock:
                active -= 1
            document = MagicMock()
            document.__len__.return_value = 0
            return document

        with patch(
            "core.services.pdf_renderer.pdfium.PdfDocument",
            side_effect=fake_document,
        ):
            errors = []

            def worker():
                try:
                    render_pdf_pages(self._minimal_pdf())
                except PDFRenderError:
                    pass
                except Exception as exc:  # noqa: BLE001 - unexpected failures
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=2)

        self.assertEqual(errors, [])
        self.assertEqual(max_active, 1)


class ResourceAccessScopingTests(DjangoTestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner", password="pw")
        self.viewer = User.objects.create_user(username="viewer", password="pw")
        self.other = User.objects.create_user(username="other", password="pw")
        self.staff = User.objects.create_user(
            username="staff", password="pw", is_staff=True
        )
        self.project = TestCase.objects.create(
            name="Private project",
            created_by=self.owner,
            visibility=Visibility.PRIVATE,
        )
        self.private_model = ModelConfig.objects.create(
            name="Private model",
            provider=Provider.LOCAL,
            model_name="local",
            created_by=self.owner,
            visibility=Visibility.PRIVATE,
        )

    def test_private_resources_are_hidden_from_unrelated_users(self):
        from core.access import visible_model_configs, visible_projects

        self.assertFalse(visible_projects(self.other).filter(pk=self.project.pk).exists())
        self.assertFalse(
            visible_model_configs(self.other).filter(pk=self.private_model.pk).exists()
        )

    def test_shared_resources_are_visible_to_granted_user(self):
        from core.access import editable_projects, visible_model_configs, visible_projects
        from core.models import ModelConfigShare

        self.project.visibility = Visibility.SHARED
        self.project.save(update_fields=["visibility"])
        ProjectShare.objects.create(
            project=self.project,
            user=self.viewer,
            role=ShareRole.EDITOR,
        )
        self.private_model.visibility = Visibility.SHARED
        self.private_model.save(update_fields=["visibility"])
        ModelConfigShare.objects.create(
            model_config=self.private_model,
            user=self.viewer,
            role=ShareRole.VIEWER,
        )

        self.assertTrue(visible_projects(self.viewer).filter(pk=self.project.pk).exists())
        self.assertTrue(editable_projects(self.viewer).filter(pk=self.project.pk).exists())
        self.assertTrue(
            visible_model_configs(self.viewer).filter(pk=self.private_model.pk).exists()
        )

    def test_private_project_detail_returns_not_found(self):
        self.client.force_login(self.other)
        response = self.client.get(
            reverse("core:testcase_detail", kwargs={"pk": self.project.pk})
        )
        self.assertEqual(response.status_code, 404)

    def test_staff_can_access_private_resources(self):
        from core.access import visible_model_configs, visible_projects

        self.assertTrue(visible_projects(self.staff).filter(pk=self.project.pk).exists())
        self.assertTrue(
            visible_model_configs(self.staff).filter(pk=self.private_model.pk).exists()
        )

    def test_owner_can_share_a_project_with_multiple_users(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("core:testcase_share", kwargs={"pk": self.project.pk}),
            {
                "users": [str(self.viewer.pk), str(self.other.pk)],
                "role": ShareRole.VIEWER,
            },
        )

        self.assertRedirects(
            response,
            reverse("core:testcase_detail", kwargs={"pk": self.project.pk}),
        )
        self.project.refresh_from_db()
        self.assertEqual(self.project.visibility, Visibility.SHARED)
        self.assertEqual(self.project.shares.count(), 2)


class FieldMatchBuilderTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="fieldmatch", password="testpass123")
        self.test_case = TestCase.objects.create(
            name="Structured output",
            created_by=self.user,
        )
        TestCaseVersion.objects.create(
            test_case=self.test_case,
            version_number=1,
            original_filename="expected-values.xlsx",
            column_names=["input_note", "output_code", "output_summary"],
            input_columns=["input_note"],
            output_columns=["output_code", "output_summary"],
            row_count=1,
            uploaded_by=self.user,
        )

    def test_create_config_shows_output_column_multi_select_for_field_match(self):
        self.client.force_login(self.user)

        response = self.client.get(
            reverse(
                "core:evaluationconfig_create",
                kwargs={"test_case_id": self.test_case.pk},
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="fm-column-picker"')
        self.assertContains(response, 'id="fm-select-all-columns"')
        self.assertContains(response, "Add selected fields")
        self.assertContains(response, "output_code")
        self.assertContains(response, "output_summary")

    def test_create_form_error_preserves_field_match_builder_data(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse(
                "core:evaluationconfig_create",
                kwargs={"test_case_id": self.test_case.pk},
            ),
            {
                "name": "",
                "eval_type": EvalType.FIELD_MATCH,
                "scoring_criteria": (
                    '{"fields": [{"name": "output_code", "match_type": "exact"}]}'
                ),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Name is required.")
        self.assertEqual(
            response.context["form_data"]["scoring_criteria_json"],
            '{"fields": [{"name": "output_code", "match_type": "exact"}]}',
        )

    def test_edit_form_error_preserves_unsaved_field_match_builder_data(self):
        config = EvaluationConfig.objects.create(
            test_case=self.test_case,
            name="Existing config",
            eval_type=EvalType.FIELD_MATCH,
            scoring_criteria={"fields": [{"name": "output_summary"}]},
            created_by=self.user,
        )
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("core:evaluationconfig_edit", kwargs={"pk": config.pk}),
            {
                "name": "",
                "eval_type": EvalType.FIELD_MATCH,
                "scoring_criteria": (
                    '{"fields": [{"name": "output_code", "match_type": "llm_judge"}]}'
                ),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Name is required.")
        self.assertEqual(
            response.context["form_data"]["scoring_criteria_json"],
            '{"fields": [{"name": "output_code", "match_type": "llm_judge"}]}',
        )


class FieldMatchScorerTests(DjangoTestCase):
    def test_strip_edge_punctuation_option_normalizes_exact_values(self):
        from types import SimpleNamespace

        from core.services.scorer import score_field_match

        result = SimpleNamespace(
            response_parsed={"output_code": '  "A12!"  '},
            raw_response="",
        )
        fields = [{"name": "output_code", "match_type": "exact"}]

        self.assertEqual(
            score_field_match(
                result,
                {"output_code": "A12"},
                fields,
                case_sensitive=True,
            ),
            {"output_code": False},
        )
        self.assertEqual(
            score_field_match(
                result,
                {"output_code": "A12"},
                fields,
                case_sensitive=True,
                strip_edge_punctuation=True,
            ),
            {"output_code": True},
        )

    def test_json_list_uses_semicolon_expected_values_and_jaccard_score(self):
        from types import SimpleNamespace

        from core.services.scorer import score_field_match

        fields = [{"name": "output_codes", "match_type": "llm_judge"}]
        result = SimpleNamespace(
            response_parsed={"output_codes": ["B", "A", "unexpected"]},
            raw_response="",
        )

        self.assertEqual(
            score_field_match(
                result,
                {"output_codes": "A; B; C"},
                fields,
            ),
            {"output_codes": 0.5},
        )


class EvaluationRevisionAndEligibilityTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="evalrevision", password="testpass123")
        self.test_case = TestCase.objects.create(name="Evaluation revisions", created_by=self.user)
        self.version = TestCaseVersion.objects.create(
            test_case=self.test_case,
            version_number=1,
            original_filename="cases.csv",
            column_names=["input_text", "output_label"],
            input_columns=["input_text"],
            output_columns=["output_label"],
            row_count=1,
            uploaded_by=self.user,
        )
        self.prompt = PromptTemplate.objects.create(
            test_case=self.test_case,
            name="Prompt",
            template_text="{input_text}",
            created_by=self.user,
        )
        self.model = ModelConfig.objects.create(
            name="Model",
            provider=Provider.LOCAL,
            model_name="local",
            created_by=self.user,
        )
        self.run = TestRun.objects.create(
            test_case_version=self.version,
            prompt_template=self.prompt,
            model_config=self.model,
            prompt_snapshot="{input_text}",
            status=RunStatus.RUNNING,
            created_by=self.user,
        )
        self.config = EvaluationConfig.objects.create(
            test_case=self.test_case,
            name="Keyword config",
            eval_type=EvalType.KEYWORD_MATCH,
            scoring_criteria={"checks": [{"name": "contains_ok", "type": "contains_phrase", "phrase": "ok"}]},
            created_by=self.user,
        )
        self.client.force_login(self.user)

    def test_running_run_cannot_start_evaluation(self):
        url = reverse("core:evaluationrun_create", args=[self.run.pk])

        response = self.client.post(url, {"evaluation_config": str(self.config.pk)})

        self.assertRedirects(response, reverse("core:testrun_detail", args=[self.run.pk]))
        self.assertFalse(EvaluationRun.objects.exists())

    def test_completed_run_can_start_evaluation(self):
        from unittest.mock import patch

        self.run.status = RunStatus.COMPLETED
        self.run.save(update_fields=["status"])
        url = reverse("core:evaluationrun_create", args=[self.run.pk])

        with patch("core.views.evaluations.dispatch_task") as dispatch:
            response = self.client.post(url, {"evaluation_config": str(self.config.pk)})

        self.assertEqual(response.status_code, 302)
        self.assertTrue(EvaluationRun.objects.filter(
            evaluation_config=self.config, test_run=self.run
        ).exists())
        dispatch.assert_called_once()

    def test_edit_creates_an_immutable_new_revision(self):
        response = self.client.post(
            reverse("core:evaluationconfig_edit", args=[self.config.pk]),
            {
                "name": "Keyword config revised",
                "eval_type": EvalType.KEYWORD_MATCH,
                "scoring_criteria": '{"checks": [{"name": "contains_yes", "type": "contains_phrase", "phrase": "yes"}]}',
            },
        )

        self.assertEqual(response.status_code, 302)
        self.config.refresh_from_db()
        revision = EvaluationConfig.objects.get(
            config_group=self.config.config_group, version_number=2
        )
        self.assertFalse(self.config.is_current)
        self.assertEqual(self.config.name, "Keyword config")
        self.assertEqual(self.config.scoring_criteria["checks"][0]["phrase"], "ok")
        self.assertTrue(revision.is_current)
        self.assertEqual(revision.name, "Keyword config revised")
        self.assertEqual(revision.scoring_criteria["checks"][0]["phrase"], "yes")

    def test_archived_revision_is_available_when_starting_evaluation(self):
        from unittest.mock import patch

        self.run.status = RunStatus.COMPLETED
        self.run.save(update_fields=["status"])
        self.client.post(
            reverse("core:evaluationconfig_edit", args=[self.config.pk]),
            {
                "name": "Keyword config revised",
                "eval_type": EvalType.KEYWORD_MATCH,
                "scoring_criteria": '{"checks": [{"name": "contains_yes", "type": "contains_phrase", "phrase": "yes"}]}',
            },
        )

        response = self.client.get(
            reverse("core:evaluationrun_create", args=[self.run.pk])
        )

        self.assertContains(response, 'optgroup label="Archived versions"', html=False)
        self.assertContains(response, f'value="{self.config.pk}"', html=False)

        with patch("core.views.evaluations.dispatch_task"):
            response = self.client.post(
                reverse("core:evaluationrun_create", args=[self.run.pk]),
                {"evaluation_config": str(self.config.pk)},
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(EvaluationRun.objects.filter(
            evaluation_config=self.config,
            test_run=self.run,
        ).exists())

    def test_deleting_current_unused_revision_promotes_previous_revision(self):
        self.client.post(
            reverse("core:evaluationconfig_edit", args=[self.config.pk]),
            {
                "name": "Keyword config revised",
                "eval_type": EvalType.KEYWORD_MATCH,
                "scoring_criteria": '{"checks": [{"name": "contains_yes", "type": "contains_phrase", "phrase": "yes"}]}',
            },
        )
        revision = EvaluationConfig.objects.get(
            config_group=self.config.config_group,
            version_number=2,
        )

        response = self.client.post(
            reverse("core:evaluationconfig_delete", args=[revision.pk])
        )

        self.assertEqual(response.status_code, 302)
        self.config.refresh_from_db()
        self.assertTrue(self.config.is_current)
        self.assertFalse(EvaluationConfig.objects.filter(pk=revision.pk).exists())

    def test_llm_judge_field_match_requires_a_judge_model(self):
        response = self.client.post(
            reverse("core:evaluationconfig_create", args=[self.test_case.pk]),
            {
                "name": "Incomplete field match",
                "eval_type": EvalType.FIELD_MATCH,
                "scoring_criteria": '{"fields": [{"name": "output_label", "match_type": "llm_judge"}]}',
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Select a judge model")
        self.assertFalse(EvaluationConfig.objects.filter(name="Incomplete field match").exists())

    def test_legacy_invalid_field_match_evaluation_fails_explicitly(self):
        from core.tasks import execute_field_match_eval

        config = EvaluationConfig.objects.create(
            test_case=self.test_case,
            name="Legacy incomplete field match",
            eval_type=EvalType.FIELD_MATCH,
            scoring_criteria={"fields": [{"name": "output_label", "match_type": "llm_judge"}]},
            created_by=self.user,
        )
        eval_run = EvaluationRun.objects.create(
            evaluation_config=config,
            test_run=self.run,
            created_by=self.user,
        )

        execute_field_match_eval(eval_run.pk)

        eval_run.refresh_from_db()
        self.assertEqual(eval_run.status, EvalRunStatus.FAILED)


# --- PHI sensitivity and model pricing ---


from decimal import Decimal
from unittest.mock import patch

from core.services.costing import estimate_cost_aud, format_aud, rough_token_estimate


class PhiApprovalHelpersTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="phiuser", password="testpass123")

    def _model(self, **kwargs):
        defaults = dict(
            name="Model",
            provider=Provider.OPENAI,
            model_name="gpt-4",
            api_key="sk-test",
            created_by=self.user,
        )
        defaults.update(kwargs)
        return ModelConfig.objects.create(**defaults)

    def test_is_phi_approved_requires_all_four_flags(self):
        mc = self._model(
            phi_hosted_in_australia=True,
            phi_no_training_on_data=True,
            phi_secure_storage_di_approved=True,
            phi_individual_ethics_approval=False,
        )
        self.assertFalse(mc.is_phi_approved)
        mc.phi_individual_ethics_approval = True
        mc.save()
        self.assertTrue(mc.is_phi_approved)

    def test_estimate_cost_aud_math(self):
        cost = estimate_cost_aud(
            Decimal("10"),
            Decimal("30"),
            1_000_000,
            500_000,
        )
        self.assertEqual(cost, Decimal("25.0000"))

    def test_estimate_cost_aud_none_when_rates_missing(self):
        self.assertIsNone(estimate_cost_aud(None, Decimal("1"), 100, 100))
        self.assertIsNone(estimate_cost_aud(Decimal("1"), None, 100, 100))

    def test_model_estimate_cost_aud_uses_rates(self):
        mc = self._model(
            cost_per_1m_input_tokens=Decimal("5"),
            cost_per_1m_output_tokens=Decimal("15"),
        )
        self.assertEqual(mc.estimate_cost_aud(2_000_000, 1_000_000), Decimal("25.0000"))

    def test_format_aud_and_rough_tokens(self):
        self.assertEqual(format_aud(None), "—")
        self.assertTrue(format_aud(Decimal("1.5")).startswith("A$"))
        inp, out = rough_token_estimate(
            prompt_chars=400, row_count=10, default_max_tokens=4096
        )
        self.assertEqual(inp, 1000)
        self.assertEqual(out, 1000)


class PhiRunGateFormTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="phiform", password="testpass123")
        self.tc = TestCase.objects.create(
            name="PHI TC", created_by=self.user, contains_phi=True
        )
        self.v = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="x.csv",
            column_names=["input_x"],
            input_columns=["input_x"],
            output_columns=[],
            row_count=1,
            uploaded_by=self.user,
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="P",
            template_text="{input_x}",
            version_number=1,
            created_by=self.user,
        )
        self.unapproved = ModelConfig.objects.create(
            name="Unapproved",
            provider=Provider.OPENAI,
            model_name="gpt-4",
            api_key="sk-test",
            created_by=self.user,
            visibility=Visibility.PUBLIC,
        )
        self.approved = ModelConfig.objects.create(
            name="Approved",
            provider=Provider.OPENAI,
            model_name="gpt-4",
            api_key="sk-test",
            created_by=self.user,
            visibility=Visibility.PUBLIC,
            phi_hosted_in_australia=True,
            phi_no_training_on_data=True,
            phi_secure_storage_di_approved=True,
            phi_individual_ethics_approval=True,
        )

    def test_form_rejects_non_phi_model_for_phi_case(self):
        form = TestRunCreateForm(
            data={
                "test_case_version": str(self.v.pk),
                "prompt_template": str(self.pt.pk),
                "model_config": str(self.unapproved.pk),
            },
            user=self.user,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("model_config", form.errors)
        self.assertIn("PHI", form.errors["model_config"][0])

    def test_form_accepts_phi_approved_model(self):
        form = TestRunCreateForm(
            data={
                "test_case_version": str(self.v.pk),
                "prompt_template": str(self.pt.pk),
                "model_config": str(self.approved.pk),
            },
            user=self.user,
        )
        self.assertTrue(form.is_valid(), form.errors)


class PhiRunGateTaskTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="phitask", password="testpass123")
        self.tc = TestCase.objects.create(
            name="PHI Task TC", created_by=self.user, contains_phi=True
        )
        self.v = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="x.csv",
            column_names=["input_x"],
            input_columns=["input_x"],
            output_columns=[],
            row_count=1,
            uploaded_by=self.user,
        )
        TestCaseRow.objects.create(
            version=self.v,
            row_number=1,
            input_fields={"input_x": "hi"},
            expected_output_fields={},
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="P",
            template_text="{input_x}",
            version_number=1,
            created_by=self.user,
        )
        self.mc = ModelConfig.objects.create(
            name="Not Approved",
            provider=Provider.OPENAI,
            model_name="gpt-4",
            api_key="sk-test",
            created_by=self.user,
            visibility=Visibility.PUBLIC,
        )

    def test_task_fails_when_phi_case_and_model_not_approved(self):
        from core.tasks import execute_test_run

        run = TestRun.objects.create(
            test_case_version=self.v,
            prompt_template=self.pt,
            model_config=self.mc,
            prompt_snapshot=self.pt.template_text,
            rows_total=1,
            created_by=self.user,
        )
        with patch("core.tasks.call_llm") as mock_llm:
            execute_test_run(str(run.pk))
        run.refresh_from_db()
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertIn("PHI", run.error_message)
        mock_llm.assert_not_called()


class CostCompareAndSpendTests(DjangoTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="costuser", password="testpass123")
        self.client.force_login(self.user)
        self.tc = TestCase.objects.create(name="Cost TC", created_by=self.user)
        self.v = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="x.csv",
            column_names=[],
            input_columns=[],
            output_columns=[],
            row_count=0,
            uploaded_by=self.user,
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="P",
            template_text="hello",
            version_number=1,
            created_by=self.user,
        )
        self.mc = ModelConfig.objects.create(
            name="Priced",
            provider=Provider.OPENAI,
            model_name="gpt-4",
            api_key="sk-test",
            created_by=self.user,
            visibility=Visibility.PUBLIC,
            cost_per_1m_input_tokens=Decimal("10"),
            cost_per_1m_output_tokens=Decimal("20"),
        )
        self.other = ModelConfig.objects.create(
            name="Other Priced",
            provider=Provider.OPENAI,
            model_name="gpt-4o",
            api_key="sk-test",
            created_by=self.user,
            visibility=Visibility.PUBLIC,
            cost_per_1m_input_tokens=Decimal("5"),
            cost_per_1m_output_tokens=Decimal("15"),
        )
        self.private_other = ModelConfig.objects.create(
            name="Private Other",
            provider=Provider.OPENAI,
            model_name="hidden",
            api_key="sk-test",
            created_by=User.objects.create_user(username="otherowner", password="x"),
            visibility=Visibility.PRIVATE,
            cost_per_1m_input_tokens=Decimal("1"),
            cost_per_1m_output_tokens=Decimal("1"),
        )
        self.run = TestRun.objects.create(
            test_case_version=self.v,
            prompt_template=self.pt,
            model_config=self.mc,
            prompt_snapshot="hello",
            rows_total=0,
            status=RunStatus.COMPLETED,
            total_input_tokens=1_000_000,
            total_output_tokens=500_000,
            created_by=self.user,
        )

    def test_run_detail_includes_cost_and_visible_compare_models(self):
        response = self.client.get(
            reverse("core:testrun_detail", kwargs={"pk": self.run.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["run_cost_aud"], Decimal("20.0000"))
        compare_ids = {row["model"].pk for row in response.context["cost_compare_models"]}
        self.assertIn(self.mc.pk, compare_ids)
        self.assertIn(self.other.pk, compare_ids)
        self.assertNotIn(self.private_other.pk, compare_ids)

    def test_phi_compare_only_includes_approved_models(self):
        self.tc.contains_phi = True
        self.tc.save(update_fields=["contains_phi"])
        self.mc.phi_hosted_in_australia = True
        self.mc.phi_no_training_on_data = True
        self.mc.phi_secure_storage_di_approved = True
        self.mc.phi_individual_ethics_approval = True
        self.mc.save()
        response = self.client.get(
            reverse("core:testrun_detail", kwargs={"pk": self.run.pk})
        )
        compare_ids = {row["model"].pk for row in response.context["cost_compare_models"]}
        self.assertIn(self.mc.pk, compare_ids)
        self.assertNotIn(self.other.pk, compare_ids)

    def test_model_edit_shows_aggregated_spend(self):
        response = self.client.get(
            reverse("core:modelconfig_edit", kwargs={"pk": self.mc.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["estimated_spend_aud"], Decimal("20.0000"))
        self.assertEqual(response.context["priced_run_count"], 1)


class WorkspaceUIAndInspectorTests(DjangoTestCase):
    """Tests for prompt editor upgrades, row display IDs, and side-by-side inspector."""

    def setUp(self):
        self.owner = User.objects.create_user(username="ui_owner", password="pw")
        self.viewer = User.objects.create_user(username="ui_viewer", password="pw")
        self.outsider = User.objects.create_user(username="ui_outsider", password="pw")
        self.tc = TestCase.objects.create(
            name="Clinical Notes",
            created_by=self.owner,
            visibility=Visibility.SHARED,
        )
        ProjectShare.objects.create(
            project=self.tc,
            user=self.viewer,
            role=ShareRole.VIEWER,
        )
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="notes.csv",
            column_names=["input_csn", "input_note", "output_dx"],
            input_columns=["input_csn", "input_note"],
            output_columns=["output_dx"],
            id_column="input_csn",
            row_count=2,
            uploaded_by=self.owner,
        )
        self.row1 = TestCaseRow.objects.create(
            version=self.version,
            row_number=1,
            input_fields={"input_csn": "CSN-1001", "input_note": "Patient presents with chest pain."},
            expected_output_fields={"output_dx": "angina"},
        )
        self.row2 = TestCaseRow.objects.create(
            version=self.version,
            row_number=2,
            input_fields={"input_csn": "CSN-1002", "input_note": "Patient has type 2 diabetes."},
            expected_output_fields={"output_dx": "diabetes"},
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="Extract DX",
            template_text="Extract diagnosis from: {input_note}",
            response_format=ResponseFormat.JSON,
            created_by=self.owner,
        )
        self.mc = ModelConfig.objects.create(
            name="Local Model",
            provider=Provider.LOCAL,
            model_name="llama",
            created_by=self.owner,
            visibility=Visibility.PUBLIC,
        )
        self.run = TestRun.objects.create(
            test_case_version=self.version,
            prompt_template=self.pt,
            model_config=self.mc,
            prompt_snapshot=self.pt.template_text,
            status=RunStatus.COMPLETED,
            rows_total=2,
            rows_completed=2,
            created_by=self.owner,
        )
        self.res1 = TestRunResult.objects.create(
            test_run=self.run,
            test_case_row=self.row1,
            prompt_sent="Extract diagnosis from: Patient presents with chest pain.",
            raw_response='{"output_dx": "angina"}',
            status=ResultStatus.SUCCESS,
        )
        self.res2 = TestRunResult.objects.create(
            test_run=self.run,
            test_case_row=self.row2,
            prompt_sent="Extract diagnosis from: Patient has type 2 diabetes.",
            raw_response='{"output_dx": "diabetes"}',
            status=ResultStatus.SUCCESS,
        )
        self.eval_cfg = EvaluationConfig.objects.create(
            test_case=self.tc,
            name="Human Eval",
            eval_type=EvalType.HUMAN,
            scoring_criteria={"review_fields": [{"name": "correct", "type": "boolean", "label": "Correct?"}]},
            created_by=self.owner,
        )
        self.eval_run = EvaluationRun.objects.create(
            evaluation_config=self.eval_cfg,
            test_run=self.run,
            status=EvalRunStatus.IN_PROGRESS,
            created_by=self.owner,
        )
        self.er1 = EvaluationResult.objects.create(
            evaluation_run=self.eval_run,
            test_run_result=self.res1,
            assessor_type=AssessorType.HUMAN,
            assessor_id="ui_owner",
            assessment={"correct": True},
            notes="Spot on",
        )
        self.er2 = EvaluationResult.objects.create(
            evaluation_run=self.eval_run,
            test_run_result=self.res2,
            assessor_type=AssessorType.HUMAN,
            assessor_id="ui_owner",
            assessment={"correct": False},
            notes="Missed subtype",
        )
        self.client.force_login(self.owner)

    def test_prompt_editor_has_large_textarea_and_copy_button(self):
        url = reverse("core:prompttemplate_edit", kwargs={"pk": self.pt.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "prompt-editor-textarea")
        self.assertContains(response, "Copy prompt")
        self.assertContains(response, "insertPromptPlaceholder")

    def test_upload_with_valid_and_invalid_id_column(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        csv_bytes = b"input_case_id,input_text,output_label\nC-1,Hello,yes\nC-2,World,no\n"
        # Invalid id_column rejected
        bad_resp = self.client.post(
            reverse("core:testcase_upload"),
            {
                "test_case": str(self.tc.pk),
                "file": SimpleUploadedFile("bad.csv", csv_bytes, content_type="text/csv"),
                "id_column": "input_nonexistent",
            },
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.assertContains(bad_resp, "not found")
        self.assertEqual(self.tc.versions.count(), 1)

        # Valid id_column stored on version and project default
        ok_resp = self.client.post(
            reverse("core:testcase_upload"),
            {
                "test_case": str(self.tc.pk),
                "file": SimpleUploadedFile("good.csv", csv_bytes, content_type="text/csv"),
                "id_column": "input_case_id",
            },
        )
        self.assertEqual(ok_resp.status_code, 302)
        v2 = self.tc.versions.get(version_number=2)
        self.assertEqual(v2.id_column, "input_case_id")
        self.tc.refresh_from_db()
        self.assertEqual(self.tc.default_id_column, "input_case_id")

        # Subsequent upload with blank id_column auto-inherits default_id_column
        inherit_resp = self.client.post(
            reverse("core:testcase_upload"),
            {
                "test_case": str(self.tc.pk),
                "file": SimpleUploadedFile("v3.csv", csv_bytes, content_type="text/csv"),
                "id_column": "",
            },
        )
        self.assertEqual(inherit_resp.status_code, 302)
        v3 = self.tc.versions.get(version_number=3)
        self.assertEqual(v3.id_column, "input_case_id")

    def test_version_id_column_endpoint_permissions_and_updates(self):
        url = reverse("core:testcaseversion_id_column", kwargs={"pk": self.version.pk})

        # Viewer cannot update
        self.client.force_login(self.viewer)
        resp = self.client.post(url, {"id_column": "output_dx"})
        self.assertEqual(resp.status_code, 404)

        # Owner can update and clear
        self.client.force_login(self.owner)
        resp = self.client.post(url, {"id_column": "output_dx"})
        self.assertEqual(resp.status_code, 302)
        self.version.refresh_from_db()
        self.assertEqual(self.version.id_column, "output_dx")

        resp_clear = self.client.post(url, {"id_column": ""})
        self.assertEqual(resp_clear.status_code, 302)
        self.version.refresh_from_db()
        self.assertEqual(self.version.id_column, "")

    def test_display_id_shown_across_run_eval_and_human_review(self):
        run_resp = self.client.get(reverse("core:testrun_detail", kwargs={"pk": self.run.pk}))
        self.assertEqual(run_resp.status_code, 200)
        self.assertContains(run_resp, "CSN-1001")
        self.assertContains(run_resp, "table-layout: fixed")
        self.assertContains(run_resp, "Copy prompt")

        partial_resp = self.client.get(
            reverse("core:testrun_results_partial", kwargs={"pk": self.run.pk})
        )
        self.assertEqual(partial_resp.status_code, 200)
        self.assertContains(partial_resp, "CSN-1001")
        self.assertContains(partial_resp, "CSN-1002")

        eval_resp = self.client.get(
            reverse("core:evaluationrun_detail", kwargs={"pk": self.eval_run.pk})
        )
        self.assertEqual(eval_resp.status_code, 200)
        self.assertContains(eval_resp, "CSN-1001")

        review_resp = self.client.get(
            reverse("core:human_review", kwargs={"eval_run_id": self.eval_run.pk})
        )
        self.assertEqual(review_resp.status_code, 200)
        self.assertContains(review_resp, "CSN-1001")

    def test_testrun_result_inspector_side_by_side_and_access(self):
        url1 = reverse(
            "core:testrun_result_inspect",
            kwargs={"run_pk": self.run.pk, "result_pk": self.res1.pk},
        )
        url2 = reverse(
            "core:testrun_result_inspect",
            kwargs={"run_pk": self.run.pk, "result_pk": self.res2.pk},
        )
        resp = self.client.get(url1)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "CSN-1001")
        self.assertContains(resp, "Patient presents with chest pain.")
        self.assertContains(resp, "angina")
        self.assertIsNone(resp.context["prev_url"])
        self.assertEqual(str(resp.context["next_url"]), url2)

        # Viewer has read access
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(url1).status_code, 200)

        # Outsider is blocked
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url1).status_code, 404)

    def test_evaluation_result_inspector_includes_assessment_and_nav(self):
        url1 = reverse(
            "core:evaluationrun_result_inspect",
            kwargs={"eval_pk": self.eval_run.pk, "eval_result_pk": self.er1.pk},
        )
        url2 = reverse(
            "core:evaluationrun_result_inspect",
            kwargs={"eval_pk": self.eval_run.pk, "eval_result_pk": self.er2.pk},
        )
        resp = self.client.get(url2)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "CSN-1002")
        self.assertContains(resp, "Missed subtype")
        self.assertContains(resp, "Patient has type 2 diabetes.")
        self.assertEqual(resp.context["prev_url"], url1)
        self.assertIsNone(resp.context["next_url"])

        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url2).status_code, 404)


class DiagnosticMetricsRedesignTests(DjangoTestCase):
    """Tests for redesigned sensitivity/specificity diagnostic metrics."""

    def setUp(self):
        self.user = User.objects.create_user(username="diag_user", password="testpass123")
        self.tc = TestCase.objects.create(name="Sepsis Detection", created_by=self.user)
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="sepsis.csv",
            column_names=["input_note", "output_has_sepsis"],
            input_columns=["input_note"],
            output_columns=["output_has_sepsis"],
            row_count=4,
            uploaded_by=self.user,
        )
        self.mc = ModelConfig.objects.create(
            name="DiagModel", provider=Provider.LOCAL, model_name="llama", created_by=self.user
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc, name="DiagPrompt", template_text="{input_note}",
            response_format=ResponseFormat.JSON, created_by=self.user,
        )

    def _make_run_with_rows(self, rows_spec):
        """rows_spec: list of (gt_value, model_parsed_or_none, status, assessment_dict)."""
        import json

        run = TestRun.objects.create(
            test_case_version=self.version, prompt_template=self.pt,
            model_config=self.mc, prompt_snapshot=self.pt.template_text,
            rows_total=len(rows_spec), status=RunStatus.COMPLETED, created_by=self.user,
        )
        created = []
        for idx, (gt, parsed, status, assessment) in enumerate(rows_spec, start=1):
            row = TestCaseRow.objects.create(
                version=self.version,
                row_number=100 + idx + run.pk.int % 10000,
                input_fields={"input_note": f"note {idx}"},
                expected_output_fields={"output_has_sepsis": gt},
            )
            trr = TestRunResult.objects.create(
                test_run=run,
                test_case_row=row,
                prompt_sent="p",
                raw_response=json.dumps(parsed) if isinstance(parsed, dict) else str(parsed or ""),
                response_parsed=parsed,
                status=status,
            )
            created.append((trr, assessment))
        return run, created

    def test_classify_binary_value_strict_rules(self):
        from core.services.diagnostic_metrics import classify_binary_value

        self.assertIs(classify_binary_value(True), True)
        self.assertIs(classify_binary_value(False), False)
        self.assertIs(classify_binary_value("YES"), True)
        self.assertIs(classify_binary_value("Y"), True)
        self.assertIs(classify_binary_value("y"), True)
        self.assertIs(classify_binary_value("no"), False)
        self.assertIs(classify_binary_value("N"), False)
        self.assertIs(classify_binary_value("n"), False)
        self.assertIs(classify_binary_value(1), True)
        self.assertIs(classify_binary_value(0.0), False)
        # Unrecognised strings are NEVER silently coerced to Positive
        self.assertIsNone(classify_binary_value("N/A"))
        self.assertIsNone(classify_binary_value("unknown"))
        self.assertIsNone(classify_binary_value("borderline"))
        # Blank policy
        self.assertIsNone(classify_binary_value("", blank_policy="exclude"))
        self.assertIsNone(classify_binary_value(None, blank_policy="exclude"))
        self.assertIs(classify_binary_value("", blank_policy="negative"), False)
        self.assertIs(classify_binary_value(None, blank_policy="negative"), False)

    def test_field_match_assumes_ground_truth_column_from_field_name(self):
        from core.services.diagnostic_metrics import compute_sens_spec, validate_sens_spec_criteria

        criteria = {
            "fields": [{
                "name": "output_has_sepsis",
                "match_type": "exact",
                "sens_spec": True,
                # expected_output_column intentionally omitted for Field Match
            }],
        }
        self.assertEqual(validate_sens_spec_criteria(EvalType.FIELD_MATCH, criteria), [])

        run, _ = self._make_run_with_rows([
            ("Y", {"output_has_sepsis": "Y"}, ResultStatus.SUCCESS, {"output_has_sepsis": True}),
            ("N", {"output_has_sepsis": "N"}, ResultStatus.SUCCESS, {"output_has_sepsis": True}),
        ])
        cfg = EvaluationConfig.objects.create(
            test_case=self.tc,
            name="FM Assumed GT",
            eval_type=EvalType.FIELD_MATCH,
            scoring_criteria=criteria,
            created_by=self.user,
        )
        eval_run = EvaluationRun.objects.create(
            test_run=run, evaluation_config=cfg, status=RunStatus.COMPLETED, created_by=self.user
        )
        for trr in run.results.all():
            EvaluationResult.objects.create(
                evaluation_run=eval_run, test_run_result=trr, assessment={"output_has_sepsis": True}
            )
        metrics = compute_sens_spec(eval_run)
        self.assertEqual(len(metrics), 1)
        self.assertEqual(metrics[0]["expected_output_column"], "output_has_sepsis")
        self.assertEqual(metrics[0]["sensitivity"], 1.0)
        self.assertEqual(metrics[0]["specificity"], 1.0)

        # Edit view renders cleanly and exposes project output columns across versions
        self.client.force_login(self.user)
        edit_resp = self.client.get(reverse("core:evaluationconfig_edit", kwargs={"pk": cfg.pk}))
        self.assertEqual(edit_resp.status_code, 200)
        self.assertIn("output_has_sepsis", edit_resp.context["output_columns"])

        # Sensitivity/specificity Excel export contains Summary, Row Analysis, Export Info
        from io import BytesIO
        from openpyxl import load_workbook

        export_resp = self.client.get(
            reverse("core:evaluationrun_export_sens_spec", kwargs={"pk": eval_run.pk})
        )
        self.assertEqual(export_resp.status_code, 200)
        wb = load_workbook(BytesIO(export_resp.content))
        self.assertEqual(wb.sheetnames, ["Summary", "Row Analysis", "Export Info"])
        summary_rows = list(wb["Summary"].iter_rows(values_only=True))
        self.assertEqual(summary_rows[1][0], "output_has_sepsis")
        self.assertEqual(summary_rows[1][3], 1)   # TP
        self.assertEqual(summary_rows[1][5], 1)   # TN
        self.assertEqual(summary_rows[1][11], 100.0)  # Sensitivity (%)
        self.assertEqual(summary_rows[1][12], 100.0)  # Specificity (%)
        analysis_rows = list(wb["Row Analysis"].iter_rows(values_only=True))
        self.assertEqual(len(analysis_rows), 3)  # header + 2 rows
        self.assertEqual(analysis_rows[1][-1], "TP")
        self.assertEqual(analysis_rows[2][-1], "TN")

        # Clicking a confusion matrix bucket (TP vs TN vs FN) returns only matching rows
        tp_resp = self.client.get(
            f"{reverse('core:evaluationrun_sens_spec_bucket', kwargs={'pk': eval_run.pk})}?field=output_has_sepsis&bucket=TP"
        )
        self.assertEqual(tp_resp.status_code, 200)
        self.assertContains(tp_resp, "note 1")
        self.assertNotContains(tp_resp, "note 2")

        tn_resp = self.client.get(
            f"{reverse('core:evaluationrun_sens_spec_bucket', kwargs={'pk': eval_run.pk})}?field=output_has_sepsis&bucket=TN"
        )
        self.assertEqual(tn_resp.status_code, 200)
        self.assertContains(tn_resp, "note 2")
        self.assertNotContains(tn_resp, "note 1")

        fn_resp = self.client.get(
            f"{reverse('core:evaluationrun_sens_spec_bucket', kwargs={'pk': eval_run.pk})}?field=output_has_sepsis&bucket=FN"
        )
        self.assertEqual(fn_resp.status_code, 200)
        self.assertContains(fn_resp, "No rows in")

    def test_field_match_perfect_classifier_gets_100_sens_and_100_spec(self):
        """Regression test: correct negatives must be TN, never FP."""
        run, rows = self._make_run_with_rows([
            ("yes", {"output_has_sepsis": "yes"}, ResultStatus.SUCCESS, {"output_has_sepsis": True}),
            ("yes", {"output_has_sepsis": "yes"}, ResultStatus.SUCCESS, {"output_has_sepsis": True}),
            ("no", {"output_has_sepsis": "no"}, ResultStatus.SUCCESS, {"output_has_sepsis": True}),
            ("no", {"output_has_sepsis": "no"}, ResultStatus.SUCCESS, {"output_has_sepsis": True}),
        ])
        cfg = EvaluationConfig.objects.create(
            test_case=self.tc,
            name="FM Perfect",
            eval_type=EvalType.FIELD_MATCH,
            scoring_criteria={
                "fields": [{
                    "name": "output_has_sepsis",
                    "match_type": "exact",
                    "sens_spec": True,
                    "expected_output_column": "output_has_sepsis",
                    "sens_spec_config": {
                        "prediction_source": "model_field_value",
                        "positive_values": ["true", "yes", "1", "positive", "present"],
                        "negative_values": ["false", "no", "0", "negative", "absent"],
                        "blank_policy": "exclude",
                        "case_sensitive": False,
                    },
                }]
            },
            created_by=self.user,
        )
        eval_run = EvaluationRun.objects.create(
            evaluation_config=cfg, test_run=run, status=EvalRunStatus.COMPLETED, created_by=self.user
        )
        for trr, assessment in rows:
            EvaluationResult.objects.create(
                evaluation_run=eval_run, test_run_result=trr,
                assessor_type=AssessorType.AI, assessor_id="field_match",
                assessment=assessment,
            )

        res = compute_sens_spec(eval_run)[0]
        self.assertEqual((res["tp"], res["fp"], res["tn"], res["fn"]), (2, 0, 2, 0))
        self.assertEqual(res["sensitivity"], 1.0)
        self.assertEqual(res["specificity"], 1.0)
        self.assertEqual(res["sensitivity_pct"], 100.0)
        self.assertEqual(res["specificity_pct"], 100.0)

    def test_field_match_mixed_predictions(self):
        run, rows = self._make_run_with_rows([
            ("yes", {"output_has_sepsis": "yes"}, ResultStatus.SUCCESS, {"output_has_sepsis": True}),
            ("yes", {"output_has_sepsis": "no"}, ResultStatus.SUCCESS, {"output_has_sepsis": False}),
            ("no", {"output_has_sepsis": "no"}, ResultStatus.SUCCESS, {"output_has_sepsis": True}),
            ("no", {"output_has_sepsis": "yes"}, ResultStatus.SUCCESS, {"output_has_sepsis": False}),
        ])
        cfg = EvaluationConfig.objects.create(
            test_case=self.tc,
            name="FM Mixed",
            eval_type=EvalType.FIELD_MATCH,
            scoring_criteria={
                "fields": [{
                    "name": "output_has_sepsis",
                    "match_type": "exact",
                    "sens_spec": True,
                    "expected_output_column": "output_has_sepsis",
                    "sens_spec_config": {"prediction_source": "model_field_value", "blank_policy": "exclude"},
                }]
            },
            created_by=self.user,
        )
        eval_run = EvaluationRun.objects.create(
            evaluation_config=cfg, test_run=run, status=EvalRunStatus.COMPLETED, created_by=self.user
        )
        for trr, assessment in rows:
            EvaluationResult.objects.create(
                evaluation_run=eval_run, test_run_result=trr,
                assessor_type=AssessorType.AI, assessor_id="field_match",
                assessment=assessment,
            )
        res = compute_sens_spec(eval_run)[0]
        self.assertEqual((res["tp"], res["fp"], res["tn"], res["fn"]), (1, 1, 1, 1))
        self.assertEqual(res["sensitivity"], 0.5)
        self.assertEqual(res["specificity"], 0.5)

    def test_custom_vocab_and_excluded_counts(self):
        run, rows = self._make_run_with_rows([
            ("malignant", {"output_has_sepsis": "malignant"}, ResultStatus.SUCCESS, {"output_has_sepsis": True}),
            ("benign", {"output_has_sepsis": "benign"}, ResultStatus.SUCCESS, {"output_has_sepsis": True}),
            ("indeterminate", {"output_has_sepsis": "malignant"}, ResultStatus.SUCCESS, {"output_has_sepsis": False}),
            ("malignant", None, ResultStatus.ERROR, {"output_has_sepsis": False}),
            ("", {"output_has_sepsis": "benign"}, ResultStatus.SUCCESS, {"output_has_sepsis": False}),
        ])
        cfg = EvaluationConfig.objects.create(
            test_case=self.tc,
            name="Custom Vocab",
            eval_type=EvalType.FIELD_MATCH,
            scoring_criteria={
                "fields": [{
                    "name": "output_has_sepsis",
                    "match_type": "exact",
                    "sens_spec": True,
                    "expected_output_column": "output_has_sepsis",
                    "sens_spec_config": {
                        "prediction_source": "model_field_value",
                        "positive_values": ["malignant"],
                        "negative_values": ["benign"],
                        "blank_policy": "exclude",
                    },
                }]
            },
            created_by=self.user,
        )
        eval_run = EvaluationRun.objects.create(
            evaluation_config=cfg, test_run=run, status=EvalRunStatus.COMPLETED, created_by=self.user
        )
        for trr, assessment in rows:
            EvaluationResult.objects.create(
                evaluation_run=eval_run, test_run_result=trr,
                assessor_type=AssessorType.AI, assessor_id="field_match",
                assessment=assessment,
            )
        res = compute_sens_spec(eval_run)[0]
        self.assertEqual((res["tp"], res["fp"], res["tn"], res["fn"]), (1, 0, 1, 0))
        self.assertEqual(res["classified_total"], 2)
        self.assertEqual(res["excluded_ground_truth"], 2)  # "indeterminate" + ""
        self.assertEqual(res["excluded_prediction"], 1)    # ResultStatus.ERROR
        self.assertEqual(res["excluded_total"], 3)

    def test_zero_denominator_and_detail_view_shows_accuracy_and_matrix(self):
        run, rows = self._make_run_with_rows([
            ("yes", {"output_has_sepsis": "yes"}, ResultStatus.SUCCESS, {"output_has_sepsis": True}),
            ("yes", {"output_has_sepsis": "no"}, ResultStatus.SUCCESS, {"output_has_sepsis": False}),
            ("N/A", {"output_has_sepsis": "yes"}, ResultStatus.SUCCESS, {"output_has_sepsis": False}),
        ])
        cfg = EvaluationConfig.objects.create(
            test_case=self.tc,
            name="All Positive",
            eval_type=EvalType.FIELD_MATCH,
            scoring_criteria={
                "fields": [{
                    "name": "output_has_sepsis",
                    "match_type": "exact",
                    "sens_spec": True,
                    "expected_output_column": "output_has_sepsis",
                    "sens_spec_config": {
                        "prediction_source": "model_field_value",
                        "blank_policy": "exclude",
                    },
                }]
            },
            created_by=self.user,
        )
        eval_run = EvaluationRun.objects.create(
            evaluation_config=cfg, test_run=run, status=EvalRunStatus.COMPLETED, created_by=self.user
        )
        for trr, assessment in rows:
            EvaluationResult.objects.create(
                evaluation_run=eval_run, test_run_result=trr,
                assessor_type=AssessorType.AI, assessor_id="field_match",
                assessment=assessment,
            )

        res = compute_sens_spec(eval_run)[0]
        self.assertEqual(res["sensitivity"], 0.5)
        self.assertIsNone(res["specificity"])

        self.client.force_login(self.user)
        resp = self.client.get(reverse("core:evaluationrun_detail", kwargs={"pk": eval_run.pk}))
        self.assertEqual(resp.status_code, 200)
        # Both Overall score/accuracy AND Diagnostic Accuracy render together
        self.assertContains(resp, "Overall score")
        self.assertContains(resp, "Diagnostic Accuracy")
        self.assertContains(resp, "Model Predicted +")
        self.assertContains(resp, "TP: 1")
        self.assertContains(resp, "1 excluded")

    def test_validation_rejects_non_boolean_and_overlapping_vocab(self):
        from core.services.diagnostic_metrics import validate_sens_spec_criteria

        errs = validate_sens_spec_criteria(EvalType.AI_JUDGE, {
            "output_fields": [{
                "name": "score",
                "type": "integer",
                "sens_spec": True,
                "expected_output_column": "output_has_sepsis",
            }]
        })
        self.assertTrue(any("only supported for boolean" in e for e in errs))

        errs2 = validate_sens_spec_criteria(EvalType.FIELD_MATCH, {
            "fields": [{
                "name": "output_has_sepsis",
                "match_type": "exact",
                "sens_spec": True,
                "expected_output_column": "output_has_sepsis",
                "sens_spec_config": {
                    "prediction_source": "model_field_value",
                    "positive_values": ["yes", "maybe"],
                    "negative_values": ["no", "MAYBE"],
                    "case_sensitive": False,
                },
            }]
        })
        self.assertTrue(any("overlap" in e for e in errs2))

    def test_help_guide_is_discoverable(self):
        from core.services.guides import get_guide

        guide = get_guide("sensitivity-and-specificity")
        self.assertIsNotNone(guide)
        self.assertIn("Sensitivity", guide.title)


class RowSelectorAndRunExpansionTests(DjangoTestCase):
    """Tests for row selection parsing, custom-row runs, and in-place run expansion."""

    def setUp(self):
        self.owner = User.objects.create_user(username="exp_owner", password="testpass123")
        self.viewer = User.objects.create_user(username="exp_viewer", password="testpass123")
        self.tc = TestCase.objects.create(
            name="Expansion TC", created_by=self.owner, visibility=Visibility.SHARED
        )
        ProjectShare.objects.create(
            project=self.tc, user=self.viewer, role=ShareRole.VIEWER
        )
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="cases.csv",
            column_names=["input_text", "output_label"],
            input_columns=["input_text"],
            output_columns=["output_label"],
            row_count=15,
            uploaded_by=self.owner,
        )
        self.rows = [
            TestCaseRow.objects.create(
                version=self.version,
                row_number=i,
                input_fields={"input_text": f"case {i}"},
                expected_output_fields={"output_label": "yes"},
            )
            for i in range(1, 16)
        ]
        self.mc = ModelConfig.objects.create(
            name="ExpModel",
            provider=Provider.LOCAL,
            model_name="llama",
            max_concurrency=1,
            rate_limit_rpm=6000,
            created_by=self.owner,
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="ExpPrompt",
            template_text="Classify: {input_text}",
            response_format=ResponseFormat.FREE_TEXT,
            created_by=self.owner,
        )

    def test_parse_row_spec_valid_and_merges(self):
        from core.services.row_selector import parse_row_spec

        s1 = parse_row_spec("5", 20)
        self.assertEqual(s1.ranges, [(5, 5)])
        self.assertEqual(s1.row_count, 1)
        self.assertEqual(s1.canonical_spec, "5")

        s2 = parse_row_spec("1, 2, 3-7, 8, 9", 20)
        self.assertEqual(s2.ranges, [(1, 9)])
        self.assertEqual(s2.row_count, 9)
        self.assertEqual(s2.canonical_spec, "1-9")

        s3 = parse_row_spec("10-15, 12-20, 3", 25)
        self.assertEqual(s3.ranges, [(3, 3), (10, 20)])
        self.assertEqual(s3.row_count, 12)
        self.assertEqual(s3.canonical_spec, "3, 10-20")

    def test_parse_row_spec_invalid_inputs(self):
        from core.services.row_selector import RowSelectionError, parse_row_spec

        for bad in ["", "   ", "0", "-1", "7-3", "abc", "1-", "1,,2", "16", "1-16"]:
            with self.assertRaises(RowSelectionError, msg=f"Should reject {bad!r}"):
                parse_row_spec(bad, 15)

    @patch("core.views.runs.dispatch_task")
    @patch("core.tasks.call_llm")
    def test_create_run_with_custom_rows_executes_only_selected(self, mock_llm, mock_dispatch):
        from core.tasks import execute_test_run

        mock_llm.side_effect = lambda model, prompt, **kw: {
            "text": f"ok:{prompt}",
            "parsed": None,
            "latency_ms": 10,
            "input_tokens": 5,
            "output_tokens": 3,
        }
        mock_dispatch.side_effect = lambda fn, *args: fn(*args)

        self.client.force_login(self.owner)
        resp = self.client.post(reverse("core:testrun_create"), {
            "test_case_version": str(self.version.pk),
            "prompt_template": str(self.pt.pk),
            "model_config": str(self.mc.pk),
            "selection_mode": "custom",
            "row_selection": "1, 3-5, 8",
        })
        self.assertEqual(resp.status_code, 302)
        run = TestRun.objects.get()
        self.assertEqual(run.status, RunStatus.COMPLETED)
        self.assertEqual(run.row_selection_spec, "1, 3-5, 8")
        self.assertEqual(run.segments.count(), 1)
        seg = run.segments.first()
        self.assertEqual(seg.sequence_number, 1)
        self.assertEqual(seg.selection_mode, "custom")

        executed_rows = sorted(
            run.results.values_list("test_case_row__row_number", flat=True)
        )
        self.assertEqual(executed_rows, [1, 3, 4, 5, 8])
        self.assertEqual(mock_llm.call_count, 5)

    def test_create_run_rejects_invalid_row_selection_server_side(self):
        self.client.force_login(self.owner)
        resp = self.client.post(reverse("core:testrun_create"), {
            "test_case_version": str(self.version.pk),
            "prompt_template": str(self.pt.pk),
            "model_config": str(self.mc.pk),
            "selection_mode": "custom",
            "row_selection": "10-5, 999",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(TestRun.objects.count(), 0)
        self.assertContains(resp, "start row must be less than or equal to end row")

    @patch("core.views.runs.dispatch_task")
    @patch("core.tasks.call_llm")
    def test_expand_run_next_n_and_custom_skips_completed_and_sums_duration(self, mock_llm, mock_dispatch):
        mock_llm.side_effect = lambda model, prompt, **kw: {
            "text": "ok",
            "parsed": None,
            "latency_ms": 10,
            "input_tokens": 10,
            "output_tokens": 5,
        }
        mock_dispatch.side_effect = lambda fn, *args: fn(*args)

        self.client.force_login(self.owner)
        # Initial run: first 10 rows
        self.client.post(reverse("core:testrun_create"), {
            "test_case_version": str(self.version.pk),
            "prompt_template": str(self.pt.pk),
            "model_config": str(self.mc.pk),
            "selection_mode": "first_n",
            "row_limit": "10",
        })
        run = TestRun.objects.get()
        self.assertEqual(run.results.count(), 10)
        self.assertEqual(mock_llm.call_count, 10)

        # Create an evaluation on the initial 10 rows
        eval_cfg = EvaluationConfig.objects.create(
            test_case=self.tc,
            name="KW",
            eval_type=EvalType.KEYWORD_MATCH,
            scoring_criteria={"checks": [{"name": "ok", "type": "contains_phrase", "phrase": "ok"}]},
            created_by=self.owner,
        )
        eval_run = EvaluationRun.objects.create(
            evaluation_config=eval_cfg,
            test_run=run,
            status=EvalRunStatus.COMPLETED,
            created_by=self.owner,
        )
        for trr in run.results.all():
            EvaluationResult.objects.create(
                evaluation_run=eval_run,
                test_run_result=trr,
                assessor_type=AssessorType.AI,
                assessor_id="kw",
                assessment={"ok": True},
            )

        # Expand with custom="8-12" → rows 8-10 already succeeded, only 11-12 run
        mock_llm.reset_mock()
        resp = self.client.post(
            reverse("core:testrun_expand", kwargs={"pk": run.pk}),
            {"expand_mode": "custom", "row_selection": "8-12"},
        )
        self.assertEqual(resp.status_code, 302)
        run.refresh_from_db()
        self.assertEqual(mock_llm.call_count, 2)
        self.assertEqual(run.results.count(), 12)
        self.assertEqual(run.segments.count(), 2)

        # Expand with next_n=3 → runs rows 13-15
        mock_llm.reset_mock()
        resp = self.client.post(
            reverse("core:testrun_expand", kwargs={"pk": run.pk}),
            {"expand_mode": "next_n", "next_n": "3"},
        )
        self.assertEqual(resp.status_code, 302)
        run.refresh_from_db()
        self.assertEqual(mock_llm.call_count, 3)
        self.assertEqual(run.results.count(), 15)
        self.assertEqual(run.segments.count(), 3)

        # Total duration is summative across all segments
        seg_sum = sum(s.duration_seconds for s in run.segments.all())
        self.assertAlmostEqual(run.total_duration_seconds, seg_sum, places=5)

        # Detail view shows Execution History and partial evaluation coverage (10 of 15)
        detail = self.client.get(reverse("core:testrun_detail", kwargs={"pk": run.pk}))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "Execution History (3 batches")
        self.assertContains(detail, "Evaluated 10 of 15 rows")

    def test_expand_rejects_running_run_and_viewer_and_phi_violation(self):
        run = TestRun.objects.create(
            test_case_version=self.version,
            prompt_template=self.pt,
            model_config=self.mc,
            prompt_snapshot=self.pt.template_text,
            status=RunStatus.RUNNING,
            rows_total=15,
            created_by=self.owner,
        )
        # Viewer cannot expand
        self.client.force_login(self.viewer)
        resp_v = self.client.post(
            reverse("core:testrun_expand", kwargs={"pk": run.pk}),
            {"expand_mode": "remaining"},
        )
        self.assertEqual(resp_v.status_code, 404)

        # Owner cannot expand while RUNNING
        self.client.force_login(self.owner)
        resp_r = self.client.post(
            reverse("core:testrun_expand", kwargs={"pk": run.pk}),
            {"expand_mode": "remaining"},
        )
        self.assertEqual(resp_r.status_code, 302)
        self.assertEqual(run.segments.count(), 0)

        # PHI check blocks expansion when project becomes PHI and model is not PHI-approved
        run.status = RunStatus.COMPLETED
        run.save(update_fields=["status"])
        self.tc.contains_phi = True
        self.tc.save(update_fields=["contains_phi"])
        resp_phi = self.client.post(
            reverse("core:testrun_expand", kwargs={"pk": run.pk}),
            {"expand_mode": "remaining"},
        )
        self.assertEqual(resp_phi.status_code, 302)
        self.assertEqual(run.segments.count(), 0)


class DatasetEditingAndLabellingTests(DjangoTestCase):
    """Tests for scalable dataset editing, historical replay, in-app labelling, and labelled-only runs."""

    def setUp(self):
        self.owner = User.objects.create_user(username="lbl_owner", password="testpass123")
        self.viewer = User.objects.create_user(username="lbl_viewer", password="testpass123")
        self.outsider = User.objects.create_user(username="lbl_outsider", password="testpass123")
        self.tc = TestCase.objects.create(
            name="Labelling TC", created_by=self.owner, visibility=Visibility.SHARED
        )
        ProjectShare.objects.create(
            project=self.tc, user=self.viewer, role=ShareRole.VIEWER
        )
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="notes.csv",
            column_names=["input_note", "output_label"],
            input_columns=["input_note"],
            output_columns=["output_label"],
            row_count=15,
            uploaded_by=self.owner,
        )
        self.rows = []
        for i in range(1, 16):
            r = TestCaseRow.objects.create(
                version=self.version,
                row_number=i,
                input_fields={"input_note": f"clinical note {i}"},
                expected_output_fields={"output_label": "yes" if i <= 3 else ""},
            )
            self.rows.append(r)

        self.mc = ModelConfig.objects.create(
            name="LblModel",
            provider=Provider.LOCAL,
            model_name="llama",
            max_concurrency=1,
            rate_limit_rpm=6000,
            created_by=self.owner,
        )
        self.pt = PromptTemplate.objects.create(
            test_case=self.tc,
            name="LblPrompt",
            template_text="Assess: {input_note}",
            response_format=ResponseFormat.FREE_TEXT,
            created_by=self.owner,
        )

    def test_edit_row_creates_audit_log_and_updates_has_expected_output(self):
        from core.models import TestCaseRowEdit

        row4 = self.rows[3]  # initially unlabelled
        self.assertFalse(row4.has_expected_output)

        self.client.force_login(self.owner)
        resp = self.client.post(
            reverse("core:testcaserow_edit", kwargs={"version_pk": self.version.pk, "row_pk": row4.pk}),
            {
                "input__input_note": "corrected clinical note 4",
                "output__output_label": "no",
                "reason": "fixed typo",
            },
        )
        self.assertEqual(resp.status_code, 302)
        row4.refresh_from_db()
        self.assertEqual(row4.input_fields["input_note"], "corrected clinical note 4")
        self.assertEqual(row4.expected_output_fields["output_label"], "no")
        self.assertTrue(row4.has_expected_output)

        edits = list(TestCaseRowEdit.objects.filter(row=row4).order_by("column_name"))
        self.assertEqual(len(edits), 2)
        self.assertEqual(edits[0].column_name, "input_note")
        self.assertEqual(edits[0].old_value, "clinical note 4")
        self.assertEqual(edits[0].new_value, "corrected clinical note 4")
        self.assertEqual(edits[0].reason, "fixed typo")
        self.assertEqual(edits[0].edited_by, self.owner)

        # Clearing output_label flips has_expected_output back to False
        self.client.post(
            reverse("core:testcaserow_edit", kwargs={"version_pk": self.version.pk, "row_pk": row4.pk}),
            {"output__output_label": ""},
        )
        row4.refresh_from_db()
        self.assertFalse(row4.has_expected_output)

    def test_historical_preservation_across_multiple_edits_and_runs(self):
        from datetime import timedelta
        from django.utils import timezone
        from core.models import RowEditFieldGroup, TestCaseRowEdit
        from core.services.row_history import attach_historical_to_test_run_results

        row1 = self.rows[0]
        t1 = timezone.now() - timedelta(minutes=30)
        t2 = timezone.now() - timedelta(minutes=20)
        t3 = timezone.now() - timedelta(minutes=10)
        t4 = timezone.now() - timedelta(minutes=5)

        run_a = TestRun.objects.create(
            test_case_version=self.version, prompt_template=self.pt,
            model_config=self.mc, prompt_snapshot=self.pt.template_text,
            status=RunStatus.COMPLETED, rows_total=1, created_by=self.owner,
        )
        res_a = TestRunResult.objects.create(
            test_run=run_a, test_case_row=row1, prompt_sent="p",
            raw_response="yes", status=ResultStatus.SUCCESS,
        )
        TestRunResult.objects.filter(pk=res_a.pk).update(created_at=t1)
        res_a.refresh_from_db()

        # Sequential edits: v1 ("clinical note 1") -> v2 -> v3
        e1 = TestCaseRowEdit.objects.create(
            row=row1, field_group=RowEditFieldGroup.INPUT, column_name="input_note",
            old_value="clinical note 1", new_value="edited v2", had_key_before=True,
            edited_by=self.owner,
        )
        TestCaseRowEdit.objects.filter(pk=e1.pk).update(edited_at=t2)

        e2 = TestCaseRowEdit.objects.create(
            row=row1, field_group=RowEditFieldGroup.INPUT, column_name="input_note",
            old_value="edited v2", new_value="edited v3", had_key_before=True,
            edited_by=self.owner,
        )
        TestCaseRowEdit.objects.filter(pk=e2.pk).update(edited_at=t3)
        row1.input_fields = {"input_note": "edited v3"}
        row1.save(update_fields=["input_fields"])

        run_b = TestRun.objects.create(
            test_case_version=self.version, prompt_template=self.pt,
            model_config=self.mc, prompt_snapshot=self.pt.template_text,
            status=RunStatus.COMPLETED, rows_total=1, created_by=self.owner,
        )
        res_b = TestRunResult.objects.create(
            test_run=run_b, test_case_row=row1, prompt_sent="p",
            raw_response="yes", status=ResultStatus.SUCCESS,
        )
        TestRunResult.objects.filter(pk=res_b.pk).update(created_at=t4)
        res_b.refresh_from_db()

        # Run A (t1) reconstructs original v1 and flags post-run edit
        cnt_a = attach_historical_to_test_run_results([res_a])
        self.assertEqual(cnt_a, 1)
        self.assertEqual(res_a.historical_input_fields["input_note"], "clinical note 1")
        self.assertEqual(len(res_a.post_run_edits), 1)

        # Run B (t4) sees v3 with NO post-run edit warning
        cnt_b = attach_historical_to_test_run_results([res_b])
        self.assertEqual(cnt_b, 0)
        self.assertEqual(res_b.historical_input_fields["input_note"], "edited v3")
        self.assertEqual(res_b.post_run_edits, [])

        # Detail view for Run A renders historical text and warning badge
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("core:testrun_detail", kwargs={"pk": run_a.pk}))
        self.assertContains(resp, "clinical note 1")
        self.assertContains(resp, "Edited after run")

    def test_permissions_and_scalability_navigation(self):
        data_url = reverse("core:testcaseversion_data", kwargs={"pk": self.version.pk})
        edit_url = reverse(
            "core:testcaserow_edit",
            kwargs={"version_pk": self.version.pk, "row_pk": self.rows[0].pk},
        )
        col_url = reverse("core:dataset_label_column_create", kwargs={"pk": self.version.pk})

        # Viewer can browse read-only, cannot edit or add label columns
        self.client.force_login(self.viewer)
        resp_v = self.client.get(f"{data_url}?row=12")
        self.assertEqual(resp_v.status_code, 200)
        self.assertContains(resp_v, "clinical note 12")
        self.assertNotContains(resp_v, "clinical note 1\n")
        self.assertEqual(self.client.post(edit_url, {"output__output_label": "no"}).status_code, 404)
        self.assertEqual(self.client.post(col_url, {"name": "flag", "field_type": "boolean"}).status_code, 404)

        # Outsider gets 404
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(data_url).status_code, 404)

        # Labelled / unlabelled filters
        self.client.force_login(self.owner)
        resp_lbl = self.client.get(f"{data_url}?labelled=1")
        self.assertEqual(len(resp_lbl.context["page_rows"]), 3)
        resp_unlbl = self.client.get(f"{data_url}?labelled=0")
        self.assertEqual(len(resp_unlbl.context["page_rows"]), 12)

    def test_in_app_labelling_all_types_and_scorer_compatibility(self):
        from core.models import DatasetLabelColumn
        from core.services.scorer import score_field_match

        self.client.force_login(self.owner)
        col_url = reverse("core:dataset_label_column_create", kwargs={"pk": self.version.pk})

        # Create all 5 typed columns (auto-prefixing output_)
        self.client.post(col_url, {"name": "sepsis", "field_type": "boolean"})
        self.client.post(col_url, {"name": "severity", "field_type": "single_select", "choices": "Mild, Moderate, Severe"})
        self.client.post(col_url, {"name": "comorbidities", "field_type": "multi_select", "choices": "Diabetes, Hypertension, Asthma"})
        self.client.post(col_url, {"name": "meds", "field_type": "freeform_list"})
        self.client.post(col_url, {"name": "notes", "field_type": "text"})

        self.version.refresh_from_db()
        for expected_col in [
            "output_sepsis",
            "output_severity",
            "output_comorbidities",
            "output_meds",
            "output_notes",
        ]:
            self.assertIn(expected_col, self.version.output_columns)
        self.assertEqual(DatasetLabelColumn.objects.filter(version=self.version).count(), 5)

        row5 = self.rows[4]
        label_url = reverse("core:testcaseversion_label", kwargs={"pk": self.version.pk})

        # Invalid option on single_select is rejected
        self.client.post(label_url, {
            "row_id": str(row5.pk),
            "label__output_severity": "BogusLevel",
            "action": "save_stay",
        })
        row5.refresh_from_db()
        self.assertNotIn("output_severity", row5.expected_output_fields)

        # Valid save with multi_select + freeform_list + skipped text field
        self.client.post(label_url, {
            "row_id": str(row5.pk),
            "label__output_sepsis": "true",
            "label__output_severity": "Severe",
            "label__output_comorbidities": ["Diabetes", "Asthma"],
            "label__output_meds": "Metformin; Lisinopril",
            "label__output_notes": "",
            "action": "save_stay",
        })
        row5.refresh_from_db()
        self.assertTrue(row5.has_expected_output)
        self.assertEqual(row5.expected_output_fields["output_sepsis"], "true")
        self.assertEqual(row5.expected_output_fields["output_comorbidities"], "Diabetes; Asthma")
        self.assertEqual(row5.expected_output_fields["output_meds"], "Metformin; Lisinopril")

        # Verify semicolon-separated list scores 1.0 with score_field_match
        trr = TestRunResult(
            test_case_row=row5,
            response_parsed={"output_comorbidities": ["Asthma", "Diabetes"]},
            status=ResultStatus.SUCCESS,
        )
        assessment = score_field_match(
            trr,
            row5.expected_output_fields,
            [{"name": "output_comorbidities", "match_type": "exact"}],
        )
        self.assertEqual(assessment["output_comorbidities"], 1.0)

    @patch("core.views.runs.dispatch_task")
    @patch("core.tasks.call_llm")
    def test_only_labelled_rows_run_filters_and_rejects_empty(self, mock_llm, mock_dispatch):
        mock_llm.side_effect = lambda model, prompt, **kw: {
            "text": "ok",
            "parsed": None,
            "latency_ms": 5,
            "input_tokens": 5,
            "output_tokens": 2,
        }
        mock_dispatch.side_effect = lambda fn, *args: fn(*args)

        self.client.force_login(self.owner)
        # Only rows 1..3 have output_label="yes"
        resp = self.client.post(reverse("core:testrun_create"), {
            "test_case_version": str(self.version.pk),
            "prompt_template": str(self.pt.pk),
            "model_config": str(self.mc.pk),
            "selection_mode": "all",
            "only_labelled_rows": "on",
        })
        self.assertEqual(resp.status_code, 302)
        run = TestRun.objects.get()
        self.assertTrue(run.only_labelled_rows)
        self.assertEqual(mock_llm.call_count, 3)
        self.assertEqual(
            sorted(run.results.values_list("test_case_row__row_number", flat=True)),
            [1, 2, 3],
        )

        # Unlabelled version rejects only_labelled_rows=True cleanly
        v2 = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=2,
            original_filename="unlabelled.csv",
            column_names=["input_note"],
            input_columns=["input_note"],
            output_columns=[],
            row_count=2,
            uploaded_by=self.owner,
        )
        TestCaseRow.objects.create(version=v2, row_number=1, input_fields={"input_note": "a"})
        TestCaseRow.objects.create(version=v2, row_number=2, input_fields={"input_note": "b"})

        resp2 = self.client.post(reverse("core:testrun_create"), {
            "test_case_version": str(v2.pk),
            "prompt_template": str(self.pt.pk),
            "model_config": str(self.mc.pk),
            "selection_mode": "all",
            "only_labelled_rows": "on",
        })
        self.assertEqual(resp2.status_code, 200)
        self.assertContains(resp2, "no labelled rows yet")


class ExperimentBatchAndComparisonTests(DjangoTestCase):
    """Tests for multi-pair Experiments, chained dispatch, auto-eval, comparison, and export."""

    def setUp(self):
        self.owner = User.objects.create_user(username="batch_owner", password="testpass123")
        self.outsider = User.objects.create_user(username="batch_outsider", password="testpass123")
        self.tc = TestCase.objects.create(
            name="Batch TC", visibility=Visibility.PRIVATE, created_by=self.owner
        )
        self.other_tc = TestCase.objects.create(name="Other TC", created_by=self.owner)
        self.version = TestCaseVersion.objects.create(
            test_case=self.tc,
            version_number=1,
            original_filename="batch.csv",
            column_names=["input_text", "output_label"],
            input_columns=["input_text"],
            output_columns=["output_label"],
            row_count=3,
            uploaded_by=self.owner,
        )
        self.rows = [
            TestCaseRow.objects.create(
                version=self.version,
                row_number=i,
                input_fields={"input_text": f"note {i}"},
                expected_output_fields={"output_label": "yes"},
            )
            for i in range(1, 4)
        ]
        self.p1 = PromptTemplate.objects.create(
            test_case=self.tc, name="Prompt 1", template_text="P1: {input_text}",
            response_format=ResponseFormat.FREE_TEXT, created_by=self.owner,
        )
        self.p2 = PromptTemplate.objects.create(
            test_case=self.tc, name="Prompt 2", template_text="P2: {input_text}",
            response_format=ResponseFormat.FREE_TEXT, created_by=self.owner,
        )
        self.p3 = PromptTemplate.objects.create(
            test_case=self.tc, name="Prompt 3", template_text="P3: {input_text}",
            response_format=ResponseFormat.FREE_TEXT, created_by=self.owner,
        )
        self.p_other = PromptTemplate.objects.create(
            test_case=self.other_tc, name="Other Prompt", template_text="{input_text}",
            response_format=ResponseFormat.FREE_TEXT, created_by=self.owner,
        )
        self.m1 = ModelConfig.objects.create(
            name="Model 1", provider=Provider.LOCAL, model_name="m1",
            max_concurrency=1, rate_limit_rpm=6000, created_by=self.owner,
        )
        self.m2 = ModelConfig.objects.create(
            name="Model 2", provider=Provider.LOCAL, model_name="m2",
            max_concurrency=1, rate_limit_rpm=6000, created_by=self.owner,
        )
        self.m3 = ModelConfig.objects.create(
            name="Model 3", provider=Provider.LOCAL, model_name="m3",
            max_concurrency=1, rate_limit_rpm=6000, created_by=self.owner,
        )
        self.kw_cfg = EvaluationConfig.objects.create(
            test_case=self.tc,
            name="Has Yes",
            eval_type=EvalType.KEYWORD_MATCH,
            scoring_criteria={"checks": [{"name": "says_yes", "type": "contains_phrase", "phrase": "yes"}]},
            created_by=self.owner,
        )
        self.human_cfg = EvaluationConfig.objects.create(
            test_case=self.tc,
            name="Human Eval",
            eval_type=EvalType.HUMAN,
            scoring_criteria={"review_fields": [{"name": "ok", "type": "boolean"}]},
            created_by=self.owner,
        )

    @patch("core.views.experiments.dispatch_task_chain")
    def test_create_asymmetric_experiment_chains_same_model_runs(self, mock_chain):
        from core.models import Experiment

        self.client.force_login(self.owner)
        pairs = [
            f"{self.p1.pk}:{self.m1.pk}",
            f"{self.p2.pk}:{self.m1.pk}",
            f"{self.p2.pk}:{self.m2.pk}",
            f"{self.p3.pk}:{self.m3.pk}",
        ]
        resp = self.client.post(reverse("core:experiment_create"), {
            "name": "Asymmetric Benchmark",
            "test_case_version": str(self.version.pk),
            "selection_mode": "first_n",
            "row_limit": "2",
            "pairs": pairs,
        })
        self.assertEqual(resp.status_code, 302)
        exp = Experiment.objects.get()
        self.assertEqual(exp.row_selection_spec, "1-2")
        runs = list(exp.runs.order_by("experiment_order"))
        self.assertEqual(len(runs), 4)
        self.assertEqual([r.experiment_order for r in runs], [1, 2, 3, 4])
        # 3 distinct models → 3 chains dispatched; M1 chain has 2 runs
        self.assertEqual(mock_chain.call_count, 3)
        chain_lengths = sorted(len(call.args[0]) for call in mock_chain.call_args_list)
        self.assertEqual(chain_lengths, [1, 1, 2])

    def test_create_experiment_validation_rejects_invalid_inputs(self):
        self.client.force_login(self.owner)
        url = reverse("core:experiment_create")

        # Empty pairs
        r1 = self.client.post(url, {"name": "E1", "test_case_version": str(self.version.pk)})
        self.assertContains(r1, "Select at least one")

        # Duplicate pair
        r2 = self.client.post(url, {
            "name": "E2",
            "test_case_version": str(self.version.pk),
            "pairs": [f"{self.p1.pk}:{self.m1.pk}", f"{self.p1.pk}:{self.m1.pk}"],
        })
        self.assertContains(r2, "Duplicate")

        # Prompt from different project
        r3 = self.client.post(url, {
            "name": "E3",
            "test_case_version": str(self.version.pk),
            "pairs": [f"{self.p_other.pk}:{self.m1.pk}"],
        })
        self.assertContains(r3, "do not belong to this project")

        # Human eval as auto_eval_config
        r4 = self.client.post(url, {
            "name": "E4",
            "test_case_version": str(self.version.pk),
            "pairs": [f"{self.p1.pk}:{self.m1.pk}"],
            "auto_eval_config": str(self.human_cfg.pk),
        })
        self.assertContains(r4, "Human review evaluations cannot be auto-run")

        # Non-PHI model on PHI project
        self.tc.contains_phi = True
        self.tc.save(update_fields=["contains_phi"])
        r5 = self.client.post(url, {
            "name": "E5",
            "test_case_version": str(self.version.pk),
            "pairs": [f"{self.p1.pk}:{self.m1.pk}"],
        })
        self.assertContains(r5, "cannot run on PHI project")

    @patch("core.services.task_dispatch.dispatch_task")
    @patch("core.views.experiments.dispatch_task_chain")
    @patch("core.tasks.call_llm")
    def test_auto_eval_dispatches_once_and_comparison_export_and_access(
        self, mock_llm, mock_chain, mock_eval_dispatch
    ):
        from io import BytesIO
        from openpyxl import load_workbook
        from core.models import Experiment

        def fake_llm(model, prompt, **kw):
            # P1 says "yes" on all rows; P2 says "no" on row 2 (creating a disagreement)
            if prompt.startswith("P2:") and "note 2" in prompt:
                return {"text": "no", "parsed": None, "latency_ms": 20, "input_tokens": 5, "output_tokens": 2}
            return {"text": "yes", "parsed": None, "latency_ms": 15, "input_tokens": 5, "output_tokens": 2}

        mock_llm.side_effect = fake_llm
        mock_chain.side_effect = lambda calls: [fn(*args) for fn, args in calls]
        mock_eval_dispatch.side_effect = lambda fn, *args: fn(*args)

        self.client.force_login(self.owner)
        self.client.post(reverse("core:experiment_create"), {
            "name": "Auto Eval Exp",
            "test_case_version": str(self.version.pk),
            "selection_mode": "all",
            "pairs": [f"{self.p1.pk}:{self.m1.pk}", f"{self.p2.pk}:{self.m1.pk}"],
            "auto_eval_config": str(self.kw_cfg.pk),
        })
        exp = Experiment.objects.get()
        self.assertEqual(EvaluationRun.objects.filter(test_run__experiment=exp).count(), 2)

        # Detail view renders leaderboard and heatmap
        detail = self.client.get(reverse("core:experiment_detail", kwargs={"pk": exp.pk}))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "100.0%")
        self.assertContains(detail, "66.7%")

        # Disagreements-only filter returns only Row 2
        cmp_resp = self.client.get(
            f"{reverse('core:experiment_compare', kwargs={'pk': exp.pk})}?disagreements_only=1"
        )
        self.assertEqual(cmp_resp.status_code, 200)
        self.assertEqual(cmp_resp.context["total_matching_rows"], 1)
        self.assertContains(cmp_resp, "Row #2")

        # Excel export has Summary, Row Comparison, Export Info sheets
        exp_resp = self.client.get(reverse("core:experiment_export", kwargs={"pk": exp.pk}))
        self.assertEqual(exp_resp.status_code, 200)
        wb = load_workbook(BytesIO(exp_resp.content))
        self.assertEqual(wb.sheetnames, ["Summary", "Row Comparison", "Export Info"])

        # Outsider gets 404 on all experiment endpoints
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(reverse("core:experiment_detail", kwargs={"pk": exp.pk})).status_code, 404)
        self.assertEqual(self.client.get(reverse("core:experiment_compare", kwargs={"pk": exp.pk})).status_code, 404)
        self.assertEqual(self.client.get(reverse("core:experiment_export", kwargs={"pk": exp.pk})).status_code, 404)

    @patch("core.views.experiments.dispatch_task")
    def test_evaluate_all_and_cancel_actions(self, mock_dispatch):
        from core.models import Experiment

        exp = Experiment.objects.create(
            name="Actions Exp", test_case_version=self.version, created_by=self.owner
        )
        r_done = TestRun.objects.create(
            test_case_version=self.version, prompt_template=self.p1, model_config=self.m1,
            prompt_snapshot="p1", status=RunStatus.COMPLETED, experiment=exp, experiment_order=1,
            created_by=self.owner,
        )
        r_running = TestRun.objects.create(
            test_case_version=self.version, prompt_template=self.p2, model_config=self.m1,
            prompt_snapshot="p2", status=RunStatus.RUNNING, experiment=exp, experiment_order=2,
            created_by=self.owner,
        )

        self.client.force_login(self.owner)
        # Evaluate-all only dispatches for completed run
        self.client.post(
            reverse("core:experiment_evaluate_all", kwargs={"pk": exp.pk}),
            {"evaluation_config": str(self.kw_cfg.pk)},
        )
        self.assertEqual(mock_dispatch.call_count, 1)
        self.assertTrue(EvaluationRun.objects.filter(test_run=r_done, evaluation_config=self.kw_cfg).exists())
        self.assertFalse(EvaluationRun.objects.filter(test_run=r_running, evaluation_config=self.kw_cfg).exists())

        # Cancel only cancels running/pending runs, leaves completed untouched
        self.client.post(reverse("core:experiment_cancel", kwargs={"pk": exp.pk}))
        r_done.refresh_from_db()
        r_running.refresh_from_db()
        self.assertEqual(r_done.status, RunStatus.COMPLETED)
        self.assertEqual(r_running.status, RunStatus.CANCELLED)


class EvaluationShareLinkTests(DjangoTestCase):
    """Tests for de-identified, time-limited shareable evaluation summaries."""

    def setUp(self):
        self.owner = User.objects.create_user(
            username="share_owner",
            email="owner@hospital.example",
            password="pw",
        )
        self.outsider = User.objects.create_user(
            username="share_outsider",
            email="outsider@hospital.example",
            password="pw",
        )
        self.project = TestCase.objects.create(
            name="Confidential Study Alpha",
            visibility=Visibility.PRIVATE,
            created_by=self.owner,
        )
        self.version = TestCaseVersion.objects.create(
            test_case=self.project,
            version_number=1,
            original_filename="sensitive_patient_cohort_2026.csv",
            column_names=[
                "patient_mrn",
                "input_clinical_note",
                "output_has_sepsis",
                "file_discharge_pdf",
            ],
            input_columns=["input_clinical_note"],
            output_columns=["output_has_sepsis"],
            file_columns=["file_discharge_pdf"],
            id_column="patient_mrn",
            row_count=4,
            uploaded_by=self.owner,
        )
        self.prompt = PromptTemplate.objects.create(
            test_case=self.project,
            name="Sepsis Classifier Prompt",
            version_number=2,
            template_text="Assess the note for sepsis:\n{input_clinical_note}\nReturn JSON.",
            response_format=ResponseFormat.JSON,
            created_by=self.owner,
        )
        self.model = ModelConfig.objects.create(
            name="GPT-4o Clinical",
            provider=Provider.OPENAI,
            model_name="gpt-4o",
            api_key="test-key",
            visibility=Visibility.PRIVATE,
            created_by=self.owner,
        )
        self.test_run = TestRun.objects.create(
            test_case_version=self.version,
            prompt_template=self.prompt,
            model_config=self.model,
            prompt_snapshot="Assess the note for sepsis:\n{input_clinical_note}\nReturn JSON.",
            status=RunStatus.COMPLETED,
            created_by=self.owner,
        )
        self.eval_config = EvaluationConfig.objects.create(
            test_case=self.project,
            name="Sepsis Diagnostic Eval",
            eval_type=EvalType.FIELD_MATCH,
            scoring_criteria={
                "fields": [
                    {
                        "name": "output_has_sepsis",
                        "match_type": "exact",
                        "sens_spec": True,
                        "expected_output_column": "output_has_sepsis",
                    }
                ]
            },
            created_by=self.owner,
        )
        self.eval_run = EvaluationRun.objects.create(
            evaluation_config=self.eval_config,
            test_run=self.test_run,
            status=EvalRunStatus.COMPLETED,
            created_by=self.owner,
        )

        # Create 4 rows covering TP, FP, FN, TN with sensitive strings that must NEVER leak
        cases = [
            (1, "MRN-999001", "Patient John Doe fever", "yes", '{"output_has_sepsis": "yes"}', True),
            (2, "MRN-999002", "Patient Jane Roe afebrile", "no", '{"output_has_sepsis": "yes"}', False),
            (3, "MRN-999003", "Patient Bob Smith lactate", "yes", '{"output_has_sepsis": "no"}', False),
            (4, "MRN-999004", "Patient Alice Wong normal", "no", '{"output_has_sepsis": "no"}', True),
        ]
        for row_num, mrn, note, gt, raw_resp, matched in cases:
            row = TestCaseRow.objects.create(
                version=self.version,
                row_number=row_num,
                input_fields={"patient_mrn": mrn, "input_clinical_note": note},
                expected_output_fields={"output_has_sepsis": gt},
                file_fields={"file_discharge_pdf": f"docs/{mrn}.pdf"},
            )
            trr = TestRunResult.objects.create(
                test_run=self.test_run,
                test_case_row=row,
                prompt_sent=note,
                raw_response=raw_resp,
                response_parsed={"output_has_sepsis": "yes" if row_num in (1, 2) else "no"},
                status=ResultStatus.SUCCESS,
            )
            EvaluationResult.objects.create(
                evaluation_run=self.eval_run,
                test_run_result=trr,
                assessor_type=AssessorType.AI,
                assessor_id="owner@hospital.example",
                assessment={"output_has_sepsis": matched},
                notes=f"Internal note for {mrn}",
            )

    def test_add_months_handles_rollover_and_month_end(self):
        from datetime import datetime, timezone as dt_tz
        from core.models import add_months

        self.assertEqual(
            add_months(datetime(2026, 12, 10, 12, 0, tzinfo=dt_tz.utc), 2),
            datetime(2027, 2, 10, 12, 0, tzinfo=dt_tz.utc),
        )
        # Month-end clamping (non-leap year & leap year)
        self.assertEqual(
            add_months(datetime(2026, 12, 31, 8, 30, tzinfo=dt_tz.utc), 2),
            datetime(2027, 2, 28, 8, 30, tzinfo=dt_tz.utc),
        )
        self.assertEqual(
            add_months(datetime(2027, 12, 31, 8, 30, tzinfo=dt_tz.utc), 2),
            datetime(2028, 2, 29, 8, 30, tzinfo=dt_tz.utc),
        )

    def test_share_link_not_created_until_clicked_and_requires_permission(self):
        from core.models import EvaluationShareLink

        self.assertEqual(EvaluationShareLink.objects.count(), 0)

        # Unauthenticated user cannot generate or revoke a share link
        create_url = reverse("core:evaluationrun_share_create", kwargs={"pk": self.eval_run.pk})
        revoke_url = reverse("core:evaluationrun_share_revoke", kwargs={"pk": self.eval_run.pk})
        self.assertEqual(self.client.post(create_url).status_code, 302)
        self.assertIn("/accounts/login/", self.client.post(create_url).url)
        self.assertEqual(EvaluationShareLink.objects.count(), 0)

        # Outsider without project access gets 404
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.post(create_url).status_code, 404)
        self.assertEqual(self.client.post(revoke_url).status_code, 404)
        self.assertEqual(EvaluationShareLink.objects.count(), 0)

    def test_generate_and_view_deidentified_shared_summary_without_login(self):
        from core.models import EvaluationShareLink

        self.client.force_login(self.owner)
        detail_url = reverse("core:evaluationrun_detail", kwargs={"pk": self.eval_run.pk})
        detail_resp = self.client.get(detail_url)
        self.assertContains(detail_resp, "Share de-identified summary")

        create_url = reverse("core:evaluationrun_share_create", kwargs={"pk": self.eval_run.pk})
        resp = self.client.post(create_url)
        self.assertEqual(resp.status_code, 302)

        link = EvaluationShareLink.objects.get(evaluation_run=self.eval_run)
        self.assertTrue(link.is_active)
        # Default expiry is ~2 months ahead (58-63 days)
        delta_days = (link.expires_at - link.created_at).days
        self.assertGreaterEqual(delta_days, 58)
        self.assertLessEqual(delta_days, 63)

        # Clicking again reuses the existing active link instead of duplicating
        self.client.post(create_url)
        self.assertEqual(EvaluationShareLink.objects.filter(evaluation_run=self.eval_run).count(), 1)

        # Owner sees active share link & expiry on detail page
        detail_resp = self.client.get(detail_url)
        self.assertContains(detail_resp, link.token)
        self.assertContains(detail_resp, f"{link.expires_at:%d %b %Y}")

        # Now log out completely and open the shared URL unauthenticated
        self.client.logout()
        shared_url = reverse("core:evaluationrun_shared_detail", kwargs={"token": link.token})
        shared_resp = self.client.get(shared_url)
        self.assertEqual(shared_resp.status_code, 200)
        self.assertEqual(shared_resp["X-Robots-Tag"], "noindex, nofollow")
        self.assertEqual(shared_resp["Cache-Control"], "no-store")

        html = shared_resp.content.decode("utf-8")

        # Required de-identified content is present
        self.assertIn("Sepsis Diagnostic Eval", html)
        self.assertIn("Sepsis Classifier Prompt", html)
        self.assertIn("GPT-4o Clinical", html)
        self.assertIn("50.0%", html)  # Overall accuracy (2/4)
        self.assertIn("TP: 1", html)
        self.assertIn("FP: 1", html)
        self.assertIn("FN: 1", html)
        self.assertIn("TN: 1", html)
        self.assertIn("Sensitivity", html)
        self.assertIn("Specificity", html)
        self.assertIn("PPV", html)
        self.assertIn("NPV", html)
        # Prompt and column names at bottom
        self.assertIn("Assess the note for sepsis:", html)
        self.assertIn("input_clinical_note", html)
        self.assertIn("output_has_sepsis", html)
        self.assertIn("file_discharge_pdf", html)
        # Expiry date clearly displayed
        self.assertIn(f"{link.expires_at:%d %b %Y}", html)
        # Printable / PDF support present
        self.assertIn("Print / Save as PDF", html)
        self.assertIn("@media print", html)

        # Forbidden elements: no "How to read these numbers", no clickable matrix boxes
        self.assertNotIn("How to read these numbers", html)
        self.assertNotIn("cm-clickable", html)
        self.assertNotIn("openRowInspector", html)
        self.assertNotIn("hx-get", html)
        self.assertNotIn("sens-spec-bucket", html)

        # Strictly de-identified: no row values, MRNs, responses, notes, emails, or filenames
        for forbidden in [
            "MRN-999001",
            "Patient John Doe",
            "Patient Jane Roe",
            "Internal note for MRN-999001",
            "owner@hospital.example",
            "sensitive_patient_cohort_2026.csv",
            "Confidential Study Alpha",
        ]:
            self.assertNotIn(forbidden, html)

        # Printable mode (?print=1) renders light print layout with prompt expanded
        print_resp = self.client.get(f"{shared_url}?print=1")
        self.assertEqual(print_resp.status_code, 200)
        print_html = print_resp.content.decode("utf-8")
        self.assertIn('class="print-mode"', print_html)
        self.assertIn('<details class="prompt-details" open>', print_html)

    def test_expired_revoked_and_unknown_share_links_are_blocked(self):
        from datetime import timedelta
        from django.utils import timezone
        from core.models import EvaluationShareLink

        # Unknown token -> 404
        unknown_resp = self.client.get(
            reverse("core:evaluationrun_shared_detail", kwargs={"token": "does-not-exist"})
        )
        self.assertEqual(unknown_resp.status_code, 404)

        # Expired link -> 410 Gone and does not leak data
        expired_link = EvaluationShareLink.objects.create(
            evaluation_run=self.eval_run,
            created_by=self.owner,
            expires_at=timezone.now() - timedelta(days=1),
        )
        expired_resp = self.client.get(
            reverse("core:evaluationrun_shared_detail", kwargs={"token": expired_link.token})
        )
        self.assertEqual(expired_resp.status_code, 410)
        self.assertContains(expired_resp, "expired", status_code=410)
        self.assertNotContains(expired_resp, "Sepsis Diagnostic Eval", status_code=410)

        # Active link -> revoked -> 410 Gone and does not leak data
        active_link = EvaluationShareLink.objects.create(
            evaluation_run=self.eval_run,
            created_by=self.owner,
        )
        self.client.force_login(self.owner)
        revoke_resp = self.client.post(
            reverse("core:evaluationrun_share_revoke", kwargs={"pk": self.eval_run.pk})
        )
        self.assertEqual(revoke_resp.status_code, 302)
        self.client.logout()

        revoked_resp = self.client.get(
            reverse("core:evaluationrun_shared_detail", kwargs={"token": active_link.token})
        )
        self.assertEqual(revoked_resp.status_code, 410)
        self.assertContains(revoked_resp, "revoked", status_code=410)
        self.assertNotContains(revoked_resp, "Sepsis Diagnostic Eval", status_code=410)






