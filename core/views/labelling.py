"""In-app ground-truth label column management and focused row labelling workbench."""

from __future__ import annotations

import re

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from core.access import editable_projects, visible_projects
from core.models import (
    DatasetLabelColumn,
    LabelFieldType,
    RowEditFieldGroup,
    RowEditSource,
    TestCaseRow,
    TestCaseRowEdit,
    TestCaseVersion,
)

_COL_SLUG_RE = re.compile(r"[^a-z0-9_]+")


def normalise_output_column_name(raw_name: str) -> str:
    """Normalise a user-supplied label column name so it starts with 'output_'."""
    slug = _COL_SLUG_RE.sub("_", (raw_name or "").strip().lower()).strip("_")
    if not slug:
        return ""
    if not slug.startswith("output_"):
        slug = f"output_{slug}"
    return slug


def parse_choices_input(raw_choices: str) -> list[str]:
    """Split comma- or newline-separated choices, preserving order and deduplicating."""
    seen: set[str] = set()
    result: list[str] = []
    for part in re.split(r"[\n,]+", raw_choices or ""):
        item = part.strip()
        if not item or item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


class DatasetLabelColumnCreateView(LoginRequiredMixin, View):
    """Create a typed output_* label column on a TestCaseVersion."""

    def post(self, request, pk):
        version = get_object_or_404(
            TestCaseVersion.objects.filter(
                test_case__in=editable_projects(request.user)
            ).select_related("test_case"),
            pk=pk,
        )
        raw_name = request.POST.get("name", "")
        col_name = normalise_output_column_name(raw_name)
        label = (request.POST.get("label") or "").strip()[:255]
        field_type = (request.POST.get("field_type") or LabelFieldType.TEXT).strip()
        raw_choices = request.POST.get("choices", "")

        if not col_name or col_name == "output_":
            messages.error(request, "Enter a valid column name (letters, numbers, underscores).")
            return redirect("core:testcaseversion_label", pk=version.pk)

        valid_types = {choice[0] for choice in LabelFieldType.choices}
        if field_type not in valid_types:
            messages.error(request, f"Invalid field type '{field_type}'.")
            return redirect("core:testcaseversion_label", pk=version.pk)

        choices = parse_choices_input(raw_choices)
        if field_type in (LabelFieldType.SINGLE_SELECT, LabelFieldType.MULTI_SELECT) and not choices:
            messages.error(request, "Provide at least one allowed option for predefined list fields.")
            return redirect("core:testcaseversion_label", pk=version.pk)

        if DatasetLabelColumn.objects.filter(version=version, name=col_name).exists():
            messages.error(request, f"Label column '{col_name}' already exists on this version.")
            return redirect("core:testcaseversion_label", pk=version.pk)

        with transaction.atomic():
            next_order = version.label_columns.count() + 1
            DatasetLabelColumn.objects.create(
                version=version,
                name=col_name,
                label=label or col_name.removeprefix("output_").replace("_", " ").capitalize(),
                field_type=field_type,
                choices=choices if field_type in (LabelFieldType.SINGLE_SELECT, LabelFieldType.MULTI_SELECT) else [],
                display_order=next_order,
                created_by=request.user,
            )
            out_cols = list(version.output_columns or [])
            all_cols = list(version.column_names or [])
            changed = False
            if col_name not in out_cols:
                out_cols.append(col_name)
                changed = True
            if col_name not in all_cols:
                all_cols.append(col_name)
                changed = True
            if changed:
                version.output_columns = out_cols
                version.column_names = all_cols
                version.save(update_fields=["output_columns", "column_names"])

        messages.success(request, f"Added label column '{col_name}'.")
        return redirect("core:testcaseversion_label", pk=version.pk)


class DatasetLabelColumnDeleteView(LoginRequiredMixin, View):
    """Delete a DatasetLabelColumn schema definition (keeps existing row data)."""

    def post(self, request, version_pk, col_pk):
        version = get_object_or_404(
            TestCaseVersion.objects.filter(
                test_case__in=editable_projects(request.user)
            ),
            pk=version_pk,
        )
        col = get_object_or_404(DatasetLabelColumn, pk=col_pk, version=version)
        name = col.name
        col.delete()
        messages.success(request, f"Removed label schema for '{name}' (existing cell values were kept).")
        return redirect("core:testcaseversion_label", pk=version.pk)


class DatasetLabellingView(LoginRequiredMixin, View):
    """Focused two-pane row-by-row labelling workbench."""

    template_name = "core/dataset_label.html"

    def _get_version(self, request, pk, require_edit=False):
        projects_qs = editable_projects(request.user) if require_edit else visible_projects(request.user)
        return get_object_or_404(
            TestCaseVersion.objects.filter(test_case__in=projects_qs).select_related("test_case"),
            pk=pk,
        )

    def _select_row(self, version, row_param: str | None, only_unlabelled: bool):
        if row_param:
            try:
                num = max(1, int(row_param))
                row = TestCaseRow.objects.filter(version=version, row_number=num).first()
                if row:
                    return row
            except ValueError:
                pass
        if only_unlabelled:
            row = (
                TestCaseRow.objects.filter(version=version, has_expected_output=False)
                .order_by("row_number")
                .first()
            )
            if row:
                return row
        return TestCaseRow.objects.filter(version=version).order_by("row_number").first()

    def get(self, request, pk):
        version = self._get_version(request, pk, require_edit=False)
        can_edit = editable_projects(request.user).filter(pk=version.test_case_id).exists()
        label_columns = list(version.label_columns.order_by("display_order", "created_at"))
        only_unlabelled = request.GET.get("unlabelled") == "1"
        row = self._select_row(version, request.GET.get("row"), only_unlabelled)

        labelled_count = TestCaseRow.objects.filter(
            version=version, has_expected_output=True
        ).count()
        total_rows = version.row_count

        prev_row_num = None
        next_row_num = None
        next_unlabelled_num = None
        field_states = []
        attachments = []

        if row:
            prev_row_num = (
                TestCaseRow.objects.filter(version=version, row_number__lt=row.row_number)
                .order_by("-row_number")
                .values_list("row_number", flat=True)
                .first()
            )
            next_row_num = (
                TestCaseRow.objects.filter(version=version, row_number__gt=row.row_number)
                .order_by("row_number")
                .values_list("row_number", flat=True)
                .first()
            )
            next_unlabelled_num = (
                TestCaseRow.objects.filter(
                    version=version, has_expected_output=False, row_number__gt=row.row_number
                )
                .order_by("row_number")
                .values_list("row_number", flat=True)
                .first()
            )
            expected = row.expected_output_fields or {}
            for col in label_columns:
                raw_val = expected.get(col.name, "")
                val_str = "" if raw_val is None else str(raw_val).strip()
                selected_list = (
                    [p.strip() for p in val_str.split(";") if p.strip()]
                    if col.field_type in (LabelFieldType.MULTI_SELECT, LabelFieldType.FREEFORM_LIST)
                    else []
                )
                field_states.append({
                    "col": col,
                    "value": val_str,
                    "selected_list": selected_list,
                })
            if row.file_fields:
                att_map = {
                    a.relative_path: a for a in version.attachments.all()
                }
                for col_name, rel_path in row.file_fields.items():
                    if rel_path:
                        attachments.append({
                            "column": col_name,
                            "path": rel_path,
                            "attachment": att_map.get(rel_path),
                        })

        return render(
            request,
            self.template_name,
            {
                "version": version,
                "test_case": version.test_case,
                "can_edit": can_edit,
                "label_columns": label_columns,
                "label_field_types": LabelFieldType.choices,
                "row": row,
                "display_id": row.get_display_id(version.id_column) if row else "",
                "id_column": version.id_column,
                "field_states": field_states,
                "attachments": attachments,
                "labelled_count": labelled_count,
                "total_rows": total_rows,
                "labelled_pct": round((labelled_count / total_rows) * 100, 1) if total_rows else 0,
                "prev_row_num": prev_row_num,
                "next_row_num": next_row_num,
                "next_unlabelled_num": next_unlabelled_num,
            },
        )

    def post(self, request, pk):
        version = self._get_version(request, pk, require_edit=True)
        row_id = request.POST.get("row_id")
        row = get_object_or_404(TestCaseRow, pk=row_id, version=version)
        label_columns = list(version.label_columns.order_by("display_order", "created_at"))
        action = request.POST.get("action", "save_next")

        if action == "skip":
            next_num = (
                TestCaseRow.objects.filter(version=version, row_number__gt=row.row_number)
                .order_by("row_number")
                .values_list("row_number", flat=True)
                .first()
            )
            url = reverse("core:testcaseversion_label", kwargs={"pk": version.pk})
            return redirect(f"{url}?row={next_num}" if next_num else url)

        parsed_updates: list[tuple[str, str]] = []
        errors: list[str] = []

        for col in label_columns:
            field_key = f"label__{col.name}"
            if col.field_type == LabelFieldType.BOOLEAN:
                raw = (request.POST.get(field_key) or "").strip().lower()
                if raw in ("", "true", "false"):
                    parsed_updates.append((col.name, raw))
                else:
                    errors.append(f"Invalid boolean value '{raw}' for {col.name}.")
            elif col.field_type == LabelFieldType.SINGLE_SELECT:
                raw = (request.POST.get(field_key) or "").strip()
                if raw and raw not in (col.choices or []):
                    errors.append(f"'{raw}' is not an allowed option for {col.name}.")
                else:
                    parsed_updates.append((col.name, raw))
            elif col.field_type == LabelFieldType.MULTI_SELECT:
                selected = [v.strip() for v in request.POST.getlist(field_key) if v.strip()]
                allowed = set(col.choices or [])
                invalid = [v for v in selected if v not in allowed]
                if invalid:
                    errors.append(f"Invalid option(s) {', '.join(invalid)} for {col.name}.")
                else:
                    parsed_updates.append((col.name, "; ".join(selected)))
            elif col.field_type == LabelFieldType.FREEFORM_LIST:
                raw = (request.POST.get(field_key) or "").strip()
                items = [p.strip() for p in re.split(r"[;\n]+", raw) if p.strip()]
                parsed_updates.append((col.name, "; ".join(items)))
            else:
                raw = (request.POST.get(field_key) or "").strip()
                parsed_updates.append((col.name, raw))

        if errors:
            for err in errors:
                messages.error(request, err)
            return redirect(f"{reverse('core:testcaseversion_label', kwargs={'pk': version.pk})}?row={row.row_number}")

        with transaction.atomic():
            locked_row = TestCaseRow.objects.select_for_update().get(pk=row.pk)
            expected = dict(locked_row.expected_output_fields or {})
            changed = False

            for col_name, new_val in parsed_updates:
                had_key = col_name in expected
                old_raw = expected.get(col_name, "")
                old_str = "" if old_raw is None else str(old_raw)
                if old_str == new_val:
                    continue
                if new_val == "":
                    expected.pop(col_name, None)
                else:
                    expected[col_name] = new_val
                TestCaseRowEdit.objects.create(
                    row=locked_row,
                    field_group=RowEditFieldGroup.EXPECTED_OUTPUT,
                    column_name=col_name,
                    old_value=old_str,
                    new_value=new_val,
                    had_key_before=had_key,
                    source=RowEditSource.IN_APP_LABEL,
                    edited_by=request.user,
                )
                changed = True

            if changed:
                locked_row.expected_output_fields = expected
                locked_row.save(update_fields=["expected_output_fields"])

        base_url = reverse("core:testcaseversion_label", kwargs={"pk": version.pk})
        if action == "save_stay":
            messages.success(request, f"Saved labels for row {row.row_number}.")
            return redirect(f"{base_url}?row={row.row_number}")
        if action == "save_next_unlabelled":
            next_un = (
                TestCaseRow.objects.filter(
                    version=version, has_expected_output=False, row_number__gt=row.row_number
                )
                .order_by("row_number")
                .values_list("row_number", flat=True)
                .first()
            )
            if next_un:
                return redirect(f"{base_url}?row={next_un}")
            messages.success(request, "Saved! No more unlabelled rows after this one.")
            return redirect(f"{base_url}?row={row.row_number}")

        next_num = (
            TestCaseRow.objects.filter(version=version, row_number__gt=row.row_number)
            .order_by("row_number")
            .values_list("row_number", flat=True)
            .first()
        )
        if next_num:
            return redirect(f"{base_url}?row={next_num}")
        messages.success(request, f"Saved labels for final row ({row.row_number}).")
        return redirect(f"{base_url}?row={row.row_number}")
