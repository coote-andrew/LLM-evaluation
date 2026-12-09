"""Scalable dataset row browser, inline editor, and edit audit history views."""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from core.access import editable_projects, visible_projects
from core.models import (
    RowEditFieldGroup,
    RowEditSource,
    TestCaseRow,
    TestCaseRowEdit,
    TestCaseVersion,
)

DATA_PAGE_SIZE_DEFAULT = 25
DATA_PAGE_SIZE_MAX = 50


def _parse_data_page_size(request) -> int:
    try:
        size = int(request.GET.get("page_size", DATA_PAGE_SIZE_DEFAULT))
    except (TypeError, ValueError):
        size = DATA_PAGE_SIZE_DEFAULT
    return min(max(size, 10), DATA_PAGE_SIZE_MAX)


def _get_visible_version(user, pk) -> TestCaseVersion:
    return get_object_or_404(
        TestCaseVersion.objects.filter(
            test_case__in=visible_projects(user)
        ).select_related("test_case"),
        pk=pk,
    )


def _get_editable_version(user, pk) -> TestCaseVersion:
    return get_object_or_404(
        TestCaseVersion.objects.filter(
            test_case__in=editable_projects(user)
        ).select_related("test_case"),
        pk=pk,
    )


class TestCaseVersionDataView(LoginRequiredMixin, View):
    """Browse, jump, filter, and inline-edit rows of a TestCaseVersion at scale."""

    template_name = "core/dataset_data.html"

    def get(self, request, pk):
        version = _get_visible_version(request.user, pk)
        can_edit = editable_projects(request.user).filter(pk=version.test_case_id).exists()
        page_size = _parse_data_page_size(request)

        qs = TestCaseRow.objects.filter(version=version).order_by("row_number")

        # Filter chips
        labelled_filter = request.GET.get("labelled", "").strip()
        if labelled_filter == "1":
            qs = qs.filter(has_expected_output=True)
        elif labelled_filter == "0":
            qs = qs.filter(has_expected_output=False)

        edited_filter = request.GET.get("edited", "").strip()
        if edited_filter == "1":
            qs = qs.filter(
                Exists(TestCaseRowEdit.objects.filter(row_id=OuterRef("pk")))
            )

        # Jump to exact row number (fast O(log N) lookup via (version, row_number) index)
        jump_row_raw = request.GET.get("row", "").strip()
        jump_row = None
        if jump_row_raw:
            try:
                jump_row = max(1, int(jump_row_raw))
                qs = qs.filter(row_number=jump_row)
            except ValueError:
                messages.warning(request, f"Invalid row number '{jump_row_raw}'.")

        # Column-scoped or general text search
        q = request.GET.get("q", "").strip()
        col = request.GET.get("col", "").strip()
        input_cols = list(version.input_columns or [])
        output_cols = list(version.output_columns or [])

        if q:
            if col in input_cols:
                qs = qs.filter(**{f"input_fields__{col}__icontains": q})
            elif col in output_cols:
                qs = qs.filter(**{f"expected_output_fields__{col}__icontains": q})
            else:
                # Search across all declared columns (bounded by pagination below)
                search_q = Q()
                for c in input_cols:
                    search_q |= Q(**{f"input_fields__{c}__icontains": q})
                for c in output_cols:
                    search_q |= Q(**{f"expected_output_fields__{c}__icontains": q})
                if search_q:
                    qs = qs.filter(search_q)

        # Keyset pagination by row_number so jumping to row 95,000 never pays OFFSET cost
        start_row_raw = request.GET.get("start_row", "").strip()
        start_row = 1
        if start_row_raw and jump_row is None:
            try:
                start_row = max(1, int(start_row_raw))
            except ValueError:
                start_row = 1
            qs = qs.filter(row_number__gte=start_row)

        # Fetch page_size + 1 to know whether a next page exists without a full COUNT(*)
        page_rows = list(qs[: page_size + 1])
        has_next = len(page_rows) > page_size
        if has_next:
            page_rows = page_rows[:page_size]

        has_prev = start_row > 1 and jump_row is None
        next_start_row = (page_rows[-1].row_number + 1) if (has_next and page_rows) else None
        prev_start_row = max(1, start_row - page_size) if has_prev else None

        # Attach edit indicator for displayed rows in one query
        row_ids = [r.pk for r in page_rows]
        edited_row_ids = set(
            TestCaseRowEdit.objects.filter(row_id__in=row_ids)
            .values_list("row_id", flat=True)
            .distinct()
        )
        id_column = version.id_column
        for r in page_rows:
            r.version = version
            r.has_edits = r.pk in edited_row_ids

        labelled_count = TestCaseRow.objects.filter(
            version=version, has_expected_output=True
        ).count()
        runs_using_version = version.test_runs.count()

        return render(
            request,
            self.template_name,
            {
                "version": version,
                "test_case": version.test_case,
                "can_edit": can_edit,
                "page_rows": page_rows,
                "input_columns": input_cols,
                "output_columns": output_cols,
                "id_column": id_column,
                "labelled_count": labelled_count,
                "unlabelled_count": max(0, version.row_count - labelled_count),
                "runs_using_version": runs_using_version,
                "q": q,
                "col": col,
                "jump_row": jump_row_raw,
                "labelled_filter": labelled_filter,
                "edited_filter": edited_filter,
                "page_size": page_size,
                "start_row": start_row,
                "has_next": has_next,
                "has_prev": has_prev,
                "next_start_row": next_start_row,
                "prev_start_row": prev_start_row,
            },
        )


class TestCaseRowEditView(LoginRequiredMixin, View):
    """Inline-edit one or more fields on a TestCaseRow with audit trail."""

    def post(self, request, version_pk, row_pk):
        version = _get_editable_version(request.user, version_pk)
        row = get_object_or_404(TestCaseRow, pk=row_pk, version=version)

        reason = (request.POST.get("reason") or "").strip()[:500]
        input_cols = set(version.input_columns or [])
        output_cols = set(version.output_columns or [])

        # Mode A: single-cell edit (column_name + field_group + new_value)
        single_col = (request.POST.get("column_name") or "").strip()
        if single_col:
            field_group = (request.POST.get("field_group") or "").strip()
            new_value = request.POST.get("new_value", "")
            expected_old = request.POST.get("expected_old_value")

            if field_group == RowEditFieldGroup.INPUT and single_col in input_cols:
                updates = [(RowEditFieldGroup.INPUT, single_col, new_value, expected_old)]
            elif field_group == RowEditFieldGroup.EXPECTED_OUTPUT and single_col in output_cols:
                updates = [(RowEditFieldGroup.EXPECTED_OUTPUT, single_col, new_value, expected_old)]
            else:
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return JsonResponse({"error": f"Unknown column '{single_col}'."}, status=400)
                messages.error(request, f"Unknown column '{single_col}'.")
                return redirect("core:testcaseversion_data", pk=version.pk)
        else:
            # Mode B: full-row drawer form (input__<col> and output__<col>)
            updates = []
            for col in version.input_columns or []:
                key = f"input__{col}"
                if key in request.POST:
                    updates.append((RowEditFieldGroup.INPUT, col, request.POST.get(key, ""), None))
            for col in version.output_columns or []:
                key = f"output__{col}"
                if key in request.POST:
                    updates.append((RowEditFieldGroup.EXPECTED_OUTPUT, col, request.POST.get(key, ""), None))

        edits_created = 0
        with transaction.atomic():
            locked_row = TestCaseRow.objects.select_for_update().get(pk=row.pk)
            input_fields = dict(locked_row.input_fields or {})
            expected_fields = dict(locked_row.expected_output_fields or {})

            for field_group, col_name, new_val, expected_old in updates:
                target = input_fields if field_group == RowEditFieldGroup.INPUT else expected_fields
                had_key = col_name in target
                old_raw = target.get(col_name, "")
                old_str = "" if old_raw is None else str(old_raw)

                if expected_old is not None and old_str != expected_old:
                    msg = (
                        f"Conflict: '{col_name}' on row {locked_row.row_number} was modified "
                        f"by another user while you were editing. Refresh and try again."
                    )
                    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                        return JsonResponse({"error": msg}, status=409)
                    messages.error(request, msg)
                    return redirect(f"{reverse('core:testcaseversion_data', kwargs={'pk': version.pk})}?row={locked_row.row_number}")

                if old_str == new_val:
                    continue

                target[col_name] = new_val
                TestCaseRowEdit.objects.create(
                    row=locked_row,
                    field_group=field_group,
                    column_name=col_name,
                    old_value=old_str,
                    new_value=new_val,
                    had_key_before=had_key,
                    source=RowEditSource.MANUAL_EDIT,
                    reason=reason,
                    edited_by=request.user,
                )
                edits_created += 1

            if edits_created > 0:
                locked_row.input_fields = input_fields
                locked_row.expected_output_fields = expected_fields
                locked_row.save(update_fields=["input_fields", "expected_output_fields"])

        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse({
                "ok": True,
                "edits_created": edits_created,
                "has_expected_output": locked_row.has_expected_output,
            })

        if edits_created:
            messages.success(
                request,
                f"Saved {edits_created} change{'s' if edits_created != 1 else ''} on row {row.row_number}.",
            )
        else:
            messages.info(request, f"No changes detected on row {row.row_number}.")

        next_url = request.POST.get("next") or f"{reverse('core:testcaseversion_data', kwargs={'pk': version.pk})}?start_row={row.row_number}"
        return redirect(next_url)


class TestCaseRowHistoryView(LoginRequiredMixin, View):
    """HTMX partial: audit log of edits for a single TestCaseRow."""

    def get(self, request, version_pk, row_pk):
        version = _get_visible_version(request.user, version_pk)
        row = get_object_or_404(TestCaseRow, pk=row_pk, version=version)
        edits = list(row.edits.select_related("edited_by").order_by("-edited_at"))
        return render(
            request,
            "core/_row_edit_history_modal.html",
            {
                "version": version,
                "row": row,
                "edits": edits,
            },
        )
