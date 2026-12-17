"""Admin client coverage for the export form and the import wizard."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from django_importexport_flow.engine.core.import_ import default_importable_column_paths
from django_importexport_flow.models import (
    Definition,
    ExportDefinition,
    ExportRequest,
    FormatConfig,
    ImportDefinition,
    ImportRequest,
)
from tests.sample.models import Book
from tests.support import attach_import_spreadsheet, attach_pdf_export, attach_tabular_export

User = get_user_model()
SEEN: dict[str, str] = {}


def see_template(dataset, _category, _format_config, payload):
    SEEN["template"] = dataset.engine.get_template()
    SEEN["override"] = payload["template_override"]
    return b"captured", "text/plain", ".txt"


def _perm(model, codename: str) -> Permission:
    return Permission.objects.get(
        codename=codename,
        content_type=ContentType.objects.get_for_model(model, for_concrete_model=False),
    )


def _staff(*permissions: Permission):
    user = User.objects.create_user("staff", "staff@test.local", "secret", is_staff=True)
    user.user_permissions.add(*permissions)
    return user


def _export_definition(**kwargs):
    ct = ContentType.objects.get_for_model(Book)
    definition = Definition.objects.create(
        direction="export", name="Admin export", target=ct, manager="objects", **kwargs
    )
    attach_tabular_export(export=definition, columns=["title"], configuration={}, formats=("csv",))
    pdf = attach_pdf_export(export=definition, template="<p>stored</p>")
    pdf.hook = ["tests.test_admin_workflows.see_template"]
    pdf.save()
    Book.objects.create(title="Shelf", pages=2)
    return definition


def _import_definition():
    ct = ContentType.objects.get_for_model(Book)
    excluded = [
        path for path in default_importable_column_paths(Book) if path not in {"title", "pages"}
    ]
    definition = Definition.objects.create(
        direction="import",
        name="Admin import",
        target=ct,
        columns_exclude=excluded,
    )
    attach_import_spreadsheet(definition)
    return definition


def test_preview_diagnostic_badges_show_counts_and_escape_messages():
    from django_importexport_flow.admin.preview import _diagnostic_badge

    badge = _diagnostic_badge(
        ["<script>alert(1)</script>", "Second error"],
        severity="error",
        label="Errors",
    )

    assert '<details class="cell-diagnostic cell-diagnostic-error">' in badge
    assert '<summary aria-label="Errors: 2">2</summary>' in badge
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in badge
    assert "Second error" in badge
    assert _diagnostic_badge([], severity="warning", label="Warnings") == ""


@pytest.mark.django_db
@pytest.mark.parametrize("custom_filename", [False, True])
def test_export_admin_download_and_invalid_post(client, settings, tmp_path, custom_filename):
    settings.MEDIA_ROOT = tmp_path
    User.objects.create_superuser("admin", "admin@test.local", "secret")
    definition = _export_definition(
        filename_hook="tests.test_admin_workflows.custom_export_filename" if custom_filename else ""
    )
    client.login(username="admin", password="secret")
    url = reverse(
        "admin:django_importexport_flow_exportdefinition_process_export",
        args=[definition.pk],
    )
    page = client.get(url)
    assert page.status_code == 200
    assert b"export_format" in page.content

    invalid = client.post(url, {"export_format": "missing"})
    assert invalid.status_code == 200
    assert b"attachment" not in invalid.get("Content-Disposition", "").encode()

    downloaded = client.post(url, {"export_format": "csv"})
    assert downloaded.status_code == 200
    export_request = ExportRequest.objects.get(export_definition=definition)
    stored_name = PurePosixPath(export_request.output_file.name).name
    if custom_filename:
        assert (
            downloaded["Content-Disposition"]
            == f'attachment; filename="books-{export_request.pk}.csv"'
        )
        assert stored_name == f"books-{export_request.pk}.csv"
    else:
        assert re.fullmatch(
            r'attachment; filename="Admin_export_\d{8}_\d{6}\.csv"',
            downloaded["Content-Disposition"],
        )
        assert stored_name == "export.csv"
    assert b"Shelf" in downloaded.content


def custom_export_filename(export_request, extension):
    return f"books-{export_request.pk}{extension}"


@pytest.mark.django_db
def test_pdf_template_override_follows_the_format_permission(client):
    definition = _export_definition()
    url = reverse(
        "admin:django_importexport_flow_exportdefinition_process_export",
        args=[definition.pk],
    )
    User.objects.create_superuser("root", "root@test.local", "secret")
    client.login(username="root", password="secret")
    visible = client.get(url)
    assert b'name="template_override"' in visible.content
    SEEN.clear()
    applied = client.post(
        url,
        {"export_format": "pdf", "template_override": "<p>company</p>"},
    )
    assert applied.status_code == 200
    assert applied.content == b"captured"
    assert SEEN["template"] == "<p>company</p>"
    assert ExportRequest.objects.get().template_override == "<p>company</p>"

    client.logout()
    _staff(_perm(ExportDefinition, "change_exportdefinition"))
    client.login(username="staff", password="secret")
    hidden = client.get(url)
    assert hidden.status_code == 200
    assert b'name="template_override"' not in hidden.content
    SEEN.clear()
    ExportRequest.objects.all().delete()
    forged = client.post(
        url,
        {"export_format": "pdf", "template_override": "<p>forged</p>"},
    )
    assert forged.status_code == 200
    assert b"permission" in forged.content
    assert forged.content != b"captured"
    assert SEEN == {}
    assert not ExportRequest.objects.exists()

    client.logout()
    User.objects.filter(username="staff").delete()
    _staff(
        _perm(ExportDefinition, "change_exportdefinition"),
        _perm(FormatConfig, "change_formatconfig"),
    )
    client.login(username="staff", password="secret")
    allowed = client.get(url)
    assert b'name="template_override"' in allowed.content
    SEEN.clear()
    empty = client.post(url, {"export_format": "pdf", "template_override": ""})
    assert empty.content == b"captured"
    assert SEEN["template"] == "<p>stored</p>"
    assert SEEN["override"] == ""
    assert "attachment" in empty["Content-Disposition"]


@pytest.mark.django_db
def test_export_admin_requires_change_permission(client):
    definition = _export_definition()
    url = reverse(
        "admin:django_importexport_flow_exportdefinition_process_export",
        args=[definition.pk],
    )
    anonymous = client.get(url)
    assert anonymous.status_code == 302
    _staff()
    client.login(username="staff", password="secret")
    denied = client.get(url)
    assert denied.status_code == 403


@pytest.mark.django_db
def test_import_admin_wizard_uploads_previews_and_confirms(client):
    User.objects.create_superuser("admin", "admin@test.local", "secret")
    definition = _import_definition()
    client.login(username="admin", password="secret")
    url = reverse(
        "admin:django_importexport_flow_importdefinition_import_tabular_data",
        args=[definition.pk],
    )
    page = client.get(url)
    assert page.status_code == 200
    assert b"multipart/form-data" in page.content
    assert b'name="_preview"' in page.content
    assert b'name="_save"' in page.content

    invalid = client.post(url, {"step": "upload"})
    assert invalid.status_code == 200
    assert b"required" in invalid.content.lower()

    broken = client.post(
        url,
        {
            "step": "upload",
            "file": SimpleUploadedFile("books.xlsx", b"not-a-workbook"),
        },
    )
    assert broken.status_code == 200
    assert b"Excel" in broken.content
    assert ImportRequest.objects.count() == 0

    uploaded = client.post(
        url,
        {
            "step": "upload",
            "file": SimpleUploadedFile("books.csv", b"title,pages\nOriginal,3\n"),
        },
    )
    assert uploaded.status_code == 302
    assert "/importrequest/" in uploaded["Location"]
    assert uploaded["Location"].endswith("/preview/")
    preview = client.get(uploaded["Location"])
    assert preview.status_code == 200
    assert b"Original" in preview.content
    assert b'id="result_list"' in preview.content

    ask = ImportRequest.objects.get()
    confirm_url = reverse(
        "admin:django_importexport_flow_importrequest_confirm_import",
        args=[ask.pk],
    )
    assert confirm_url.encode() in preview.content
    confirm_page = client.get(confirm_url)
    assert confirm_page.status_code == 200
    confirmed = client.post(confirm_url, {"action": "confirm"})
    assert confirmed.status_code == 302
    ask.refresh_from_db()
    assert ask.status == ImportRequest.Status.SUCCESS
    assert ask.validation_report["error_count"] == 0
    assert ask.validation_report["row_count"] == 1
    assert Book.objects.filter(title="Original", pages=3).exists()


@pytest.mark.django_db
def test_import_preview_groups_diagnostics_and_marks_source_cells(client, settings, tmp_path):
    from django.contrib import messages

    settings.MEDIA_ROOT = tmp_path
    user = User.objects.create_superuser("preview", password="test-password")
    client.force_login(user)
    definition = _import_definition()
    category = definition.category_configs.get()
    category.configuration = {
        "import_header_similarity_threshold": 90,
        "import_field_cleaners": {"title": "collapse_whitespace"},
        "import_field_types": {"title": "email"},
    }
    category.save()
    url = reverse(
        "admin:django_importexport_flow_importdefinition_import_tabular_data",
        args=[definition.pk],
    )
    response = client.post(
        url,
        {
            "step": "upload",
            "_preview": "1",
            "file": SimpleUploadedFile(
                "invalid.csv",
                b"Commentaire,tittle,pages\nNotes,Book title,Nb. of pages\n"
                b"Comment,  invalid   email <script>alert(1)</script>  ,bad\n",
            ),
        },
    )

    assert response.status_code == 302
    assert "/importrequest/" in response["Location"]
    assert response["Location"].endswith("/preview/")
    stored = ImportRequest.objects.get()
    assert stored.validation_report["error_count"] > 0
    assert stored.validation_report["warning_count"] > 0
    assert "rows" not in stored.validation_report
    assert any(
        error["row"] == 3 and error["column"] == "title"
        for error in stored.validation_report["errors"]
    )
    assert any(
        warning["column"] is None and "similarity" in warning["message"]
        for warning in stored.validation_report["warnings"]
    )
    response = client.get(response["Location"])
    assert response.status_code == 200
    report = response.context["import_validation"]
    assert report["has_errors"]
    assert report["rows"][0]["line"] == 3
    assert report["rows"][0]["errors"]
    assert report["rows"][0]["warnings"]
    assert report["rows"][0]["cells"][0]["errors"]
    assert report["rows"][0]["cells"][0]["warnings"]
    title_column = next(column for column in report["columns"] if column["path"] == "title")
    assert any("similarity" in warning for warning in title_column["warnings"])
    assert any("similarity" in warning for warning in title_column["total_warnings"])
    assert title_column["total_errors"]
    assert report["errors"]
    assert report["warnings"]
    assert (
        f"Preview — {report['row_count']} data rows, "
        f"{report['error_count']} errors, {report['warning_count']} warnings"
    ).encode() in response.content
    assert response.context["title"].startswith("Preview —")
    assert b'id="result_list"' in response.content
    assert b"Source row" not in response.content
    assert b"Issues" in response.content
    assert b"column-header-counts" in response.content
    assert b"header-count header-count-error" in response.content
    assert b"column-header-rule has-warnings" in response.content
    assert title_column["warnings"]
    assert not title_column["errors"]
    assert f'aria-label="Errors: {report["error_count"]}"'.encode() in response.content
    assert response.context["cl"].result_count == 1
    assert response.context["cl"].result_list[0]._import_preview_row["line"] == 3
    assert response.context["cl"].result_list[0]._import_preview_row["errors"]
    assert response.context["cl"].result_list[0]._import_preview_row["warnings"]
    assert b'class="cell-diagnostic cell-diagnostic-error"' in response.content
    assert b'class="cell-diagnostic cell-diagnostic-warning"' in response.content
    assert b"similarity" in response.content
    assert b"<script>alert(1)</script>" not in response.content
    assert b"&lt;script&gt;alert(1)&lt;/script&gt;" in response.content
    notices = list(response.context["messages"])
    assert sum(notice.level == messages.ERROR for notice in notices) == 0
    assert sum(notice.level == messages.WARNING for notice in notices) == 1
    assert any("force import" in str(notice).lower() for notice in notices)
    assert ImportRequest.objects.get().status == ImportRequest.Status.PENDING
    confirm_url = reverse(
        "admin:django_importexport_flow_importrequest_confirm_import",
        args=[ImportRequest.objects.get().pk],
    )
    assert confirm_url.encode() in response.content
    assert b"Force import" in response.content
    assert b"Confirm import" not in response.content
    assert not Book.objects.exists()
    ask = ImportRequest.objects.get()
    confirm_page = client.get(confirm_url)
    assert confirm_page.status_code == 200
    assert b"Force import" in confirm_page.content
    confirmed = client.post(confirm_url, {"action": "confirm"})
    assert confirmed.status_code == 302
    ask.refresh_from_db()
    assert ask.status == ImportRequest.Status.FAILURE
    assert ask.imported_row_count in (0, None)
    assert ask.error_trace
    assert ask.validation_report["error_count"] == report["error_count"]
    assert not Book.objects.exists()


@pytest.mark.django_db
def test_preview_button_redirects_to_native_admin_list_without_importing(
    client, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    user = User.objects.create_superuser("preview", password="test-password")
    client.force_login(user)
    definition = _import_definition()
    url = reverse(
        "admin:django_importexport_flow_importdefinition_import_tabular_data",
        args=[definition.pk],
    )
    response = client.post(
        url,
        {
            "step": "upload",
            "_preview": "1",
            "file": SimpleUploadedFile("books.csv", b"title,pages\nA book,7\n"),
        },
    )

    assert response.status_code == 302
    response = client.get(response["Location"])
    assert response.status_code == 200
    assert response.context["import_validation"]["error_count"] == 0
    assert b'id="result_list"' in response.content
    assert response.context["cl"].list_display_links == ()
    assert response.context["cl"].search_fields == ("preview_search",)
    ask = ImportRequest.objects.get()
    confirm_url = reverse(
        "admin:django_importexport_flow_importrequest_confirm_import",
        args=[ask.pk],
    )
    assert confirm_url.encode() in response.content
    assert b"Confirm import" in response.content
    assert ask.status == ImportRequest.Status.PENDING
    assert not Book.objects.exists()


@pytest.mark.django_db
def test_force_import_skips_invalid_rows_and_keeps_valid_ones(client, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    user = User.objects.create_superuser("force", password="test-password")
    client.force_login(user)
    definition = _import_definition()
    category = definition.category_configs.get()
    category.configuration = {"import_field_types": {"title": "email"}}
    category.save()
    url = reverse(
        "admin:django_importexport_flow_importdefinition_import_tabular_data",
        args=[definition.pk],
    )
    uploaded = client.post(
        url,
        {
            "step": "upload",
            "_preview": "1",
            "file": SimpleUploadedFile(
                "books.csv",
                b"title,pages\nok@example.com,3\nnot-an-email,5\n",
            ),
        },
    )
    assert uploaded.status_code == 302
    preview = client.get(uploaded["Location"])
    assert preview.status_code == 200
    assert preview.context["import_validation"]["has_errors"]
    assert b"Force import" in preview.content
    ask = ImportRequest.objects.get()
    confirm_url = reverse(
        "admin:django_importexport_flow_importrequest_confirm_import",
        args=[ask.pk],
    )
    confirmed = client.post(confirm_url, {"action": "confirm"})
    assert confirmed.status_code == 302
    ask.refresh_from_db()
    assert ask.status == ImportRequest.Status.FAILURE
    assert ask.imported_row_count == 1
    assert Book.objects.filter(title="ok@example.com", pages=3).exists()
    assert not Book.objects.filter(title="not-an-email").exists()


@pytest.mark.django_db
def test_preview_search_filters_virtual_rows(client, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    user = User.objects.create_superuser("preview", password="test-password")
    client.force_login(user)
    definition = _import_definition()
    url = reverse(
        "admin:django_importexport_flow_importdefinition_import_tabular_data",
        args=[definition.pk],
    )
    uploaded = client.post(
        url,
        {
            "step": "upload",
            "_preview": "1",
            "file": SimpleUploadedFile(
                "books.csv",
                b"title,pages\nAlpha book,3\nBeta novel,5\n",
            ),
        },
    )
    assert uploaded.status_code == 302
    preview_url = uploaded["Location"]
    all_rows = client.get(preview_url)
    assert all_rows.context["cl"].result_count == 2
    assert b"Alpha book" in all_rows.content
    assert b"Beta novel" in all_rows.content

    filtered = client.get(preview_url, {"q": "beta"})
    assert filtered.status_code == 200
    assert filtered.context["cl"].result_count == 1
    assert b"Beta novel" in filtered.content
    assert b"Alpha book" not in filtered.content

    missing = client.get(preview_url, {"q": "missing-title"})
    assert missing.status_code == 200
    assert missing.context["cl"].result_count == 0


@pytest.mark.django_db
def test_preview_list_uses_request_view_and_definition_change_permissions(
    client, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    user = _staff(
        _perm(ImportDefinition, "change_importdefinition"),
        _perm(ImportRequest, "view_importrequest"),
    )
    client.force_login(user)
    definition = _import_definition()
    url = reverse(
        "admin:django_importexport_flow_importdefinition_import_tabular_data",
        args=[definition.pk],
    )
    response = client.post(
        url,
        {
            "step": "upload",
            "_preview": "1",
            "file": SimpleUploadedFile("books.csv", b"title,pages\nA book,7\n"),
        },
        follow=True,
    )

    assert response.status_code == 200
    assert b'id="result_list"' in response.content
    assert response.context["cl"].result_count == 1
    assert response.context["has_change_permission"] is False
    assert response.context["has_add_permission"] is False
    assert not Book.objects.exists()


@pytest.mark.django_db
def test_request_preview_is_reachable_from_the_request_and_read_only_for_viewers(
    client, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    definition = _import_definition()
    from django_importexport_flow.engine.core.run import create_import_request

    ask = create_import_request(
        definition, SimpleUploadedFile("books.csv", b"title,pages\nA book,7\n"), {}, None
    )
    viewer = _staff(_perm(ImportRequest, "view_importrequest"))
    client.force_login(viewer)
    preview_url = reverse("admin:django_importexport_flow_importrequest_preview", args=[ask.pk])
    detail = client.get(
        reverse("admin:django_importexport_flow_importrequest_change", args=[ask.pk])
    )
    assert detail.status_code == 200
    assert preview_url.encode() in detail.content
    preview = client.get(preview_url)
    assert preview.status_code == 200
    assert preview.context["cl"].result_count == 1
    assert preview.context["can_confirm"] is False
    assert b"Confirm import" not in preview.content
    ask.refresh_from_db()
    assert ask.validation_report["error_count"] == 0
    assert ask.validation_report["row_count"] == 1
    assert ask.status == ImportRequest.Status.PENDING
    assert not Book.objects.exists()


@pytest.mark.django_db
def test_request_preview_rejects_users_without_request_permissions(client, settings, tmp_path):
    from django_importexport_flow.engine.core.run import create_import_request

    settings.MEDIA_ROOT = tmp_path
    definition = _import_definition()
    ask = create_import_request(
        definition, SimpleUploadedFile("books.csv", b"title,pages\nA book,7\n"), {}, None
    )
    user = _staff(_perm(ImportDefinition, "change_importdefinition"))
    client.force_login(user)
    response = client.get(
        reverse("admin:django_importexport_flow_importrequest_preview", args=[ask.pk])
    )
    assert response.status_code == 403
    ask.refresh_from_db()
    assert ask.validation_report == {}


@pytest.mark.django_db
def test_legacy_definition_preview_redirects_to_the_request_subview(client, settings, tmp_path):
    from django_importexport_flow.engine.core.run import create_import_request

    settings.MEDIA_ROOT = tmp_path
    user = User.objects.create_superuser("preview", password="test-password")
    client.force_login(user)
    definition = _import_definition()
    ask = create_import_request(
        definition, SimpleUploadedFile("books.csv", b"title,pages\nA book,7\n"), {}, user
    )
    legacy_url = reverse(
        "admin:django_importexport_flow_importdefinition_import_tabular_preview",
        args=[definition.pk],
    )
    response = client.get(legacy_url, {"import_request_uuid": str(ask.uuid)})
    assert response.status_code == 302
    assert response["Location"] == reverse(
        "admin:django_importexport_flow_importrequest_preview", args=[ask.pk]
    )


@pytest.mark.django_db
def test_preview_with_no_resolved_cells_still_opens_the_dedicated_list(client, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    user = User.objects.create_superuser("preview", password="test-password")
    client.force_login(user)
    definition = _import_definition()
    category = definition.category_configs.get()
    category.configuration = {"import_header_similarity_threshold": 90}
    category.save()
    url = reverse(
        "admin:django_importexport_flow_importdefinition_import_tabular_data",
        args=[definition.pk],
    )
    response = client.post(
        url,
        {
            "step": "upload",
            "_preview": "1",
            "file": SimpleUploadedFile("unknown.csv", b"Commentaire\nNo known column\n"),
        },
        follow=True,
    )
    assert response.status_code == 200
    assert response.redirect_chain
    assert response.context["cl"].result_count == 0
    assert response.context["import_validation"]["has_errors"]
    assert b"Force import" in response.content
    assert b"Confirm import" not in response.content
    assert not Book.objects.exists()


@pytest.mark.django_db
def test_preview_limit_does_not_hide_validation_outside_the_table(client, settings, tmp_path):
    from django.contrib import messages

    settings.MEDIA_ROOT = tmp_path
    settings.DJANGO_IMPORTEXPORT_FLOW = {"IMPORT_PREVIEW_ROW_LIMIT": 1}
    user = User.objects.create_superuser("preview", password="test-password")
    client.force_login(user)
    definition = _import_definition()
    url = reverse(
        "admin:django_importexport_flow_importdefinition_import_tabular_data",
        args=[definition.pk],
    )
    response = client.post(
        url,
        {
            "step": "upload",
            "_preview": "1",
            "file": SimpleUploadedFile("books.csv", b"title,pages\nA book,7\nAnother book,bad\n"),
        },
        follow=True,
    )

    report = response.context["import_validation"]
    assert report["truncated"]
    assert report["row_count"] == 2
    assert report["preview_row_count"] == 1
    assert report["error_count"] == 1
    assert b"Row 3," in response.content
    assert sum(notice.level == messages.WARNING for notice in response.context["messages"]) >= 1


@pytest.mark.django_db
def test_import_confirm_revalidates_saved_file(client):
    User.objects.create_superuser("admin", "admin@test.local", "secret")
    definition = _import_definition()
    client.login(username="admin", password="secret")
    url = reverse(
        "admin:django_importexport_flow_importdefinition_import_tabular_data",
        args=[definition.pk],
    )
    uploaded = client.post(
        url,
        {
            "step": "upload",
            "file": SimpleUploadedFile("books.csv", b"title,pages\nnot-an-email,3\n"),
        },
    )
    assert uploaded.status_code == 302
    ask = ImportRequest.objects.get()

    category = definition.category_configs.get(category_key="spreadsheet")
    category.configuration = {"import_field_types": {"title": "email"}}
    category.save()
    preview = client.get(uploaded["Location"])
    assert preview.status_code == 200
    assert preview.context["import_validation"]["has_errors"]
    assert b"Force import" in preview.content
    confirmed = client.post(
        url,
        {"step": "confirm", "import_request_uuid": str(ask.uuid)},
        follow=True,
    )

    assert confirmed.status_code == 200
    ask.refresh_from_db()
    assert ask.status == ImportRequest.Status.FAILURE
    assert ask.imported_row_count in (0, None)
    assert not Book.objects.filter(title="not-an-email").exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("raw", "valid"),
    [
        ("one@domain,com", True),
        ("one@domain,com // two@domain;com", False),
    ],
)
def test_email_cleaning_warnings_do_not_bypass_admin_validation(client, raw, valid):
    User.objects.create_superuser("admin", "admin@test.local", "secret")
    definition = _import_definition()
    category = definition.category_configs.get(category_key="spreadsheet")
    category.configuration = {
        "import_field_cleaners": {"title": "email"},
        "import_field_types": {"title": "email"},
    }
    category.save()
    client.login(username="admin", password="secret")
    url = reverse(
        "admin:django_importexport_flow_importdefinition_import_tabular_data",
        args=[definition.pk],
    )

    uploaded = client.post(
        url,
        {
            "step": "upload",
            "file": SimpleUploadedFile("emails.csv", f'title,pages\n"{raw}",3\n'.encode()),
        },
    )

    if not valid:
        assert uploaded.status_code == 200
        assert b"Value normalized by cleaner email." in uploaded.content
        assert b"Enter a valid email address." in uploaded.content
        assert not ImportRequest.objects.exists()
        assert not Book.objects.exists()
        return

    assert uploaded.status_code == 302
    preview = client.get(uploaded["Location"])
    assert preview.status_code == 200
    assert b"Value normalized by cleaner email." in preview.content
    assert b"one@domain.com" in preview.content
    ask = ImportRequest.objects.get()
    confirmed = client.post(url, {"step": "confirm", "import_request_uuid": str(ask.uuid)})
    assert confirmed.status_code == 302
    assert Book.objects.get().title == "one@domain.com"


@pytest.mark.django_db(transaction=True)
def test_import_confirm_can_enqueue_without_running_inline(client, settings, monkeypatch):
    User.objects.create_superuser("admin", "admin@test.local", "secret")
    definition = _import_definition()
    client.login(username="admin", password="secret")
    url = reverse(
        "admin:django_importexport_flow_importdefinition_import_tabular_data",
        args=[definition.pk],
    )
    settings.DJANGO_IMPORTEXPORT_FLOW = {"IMPORT_TASK_BACKEND": "thread"}
    queued: list[str] = []
    monkeypatch.setattr(
        "django_importexport_flow.task.thread.ThreadBackend.enqueue",
        lambda _self, request_uuid: queued.append(request_uuid),
    )
    uploaded = client.post(
        url,
        {
            "step": "upload",
            "file": SimpleUploadedFile("books.csv", b"title,pages\nLater,8\n"),
        },
    )
    assert uploaded.status_code == 302
    ask = ImportRequest.objects.get()
    response = client.post(
        url,
        {
            "step": "confirm",
            "import_request_uuid": str(ask.uuid),
            "defer_to_task": "on",
        },
    )
    assert response.status_code == 302
    ask.refresh_from_db()
    assert ask.status == ImportRequest.Status.PROCESSING
    assert queued == [str(ask.uuid)]
    assert not Book.objects.filter(title="Later").exists()


@pytest.mark.django_db
def test_import_admin_requires_change_permission(client):
    definition = _import_definition()
    url = reverse(
        "admin:django_importexport_flow_importdefinition_import_tabular_data",
        args=[definition.pk],
    )
    assert client.get(url).status_code == 302
    _staff(_perm(ImportDefinition, "change_importdefinition"))
    client.login(username="staff", password="secret")
    assert client.get(url).status_code == 200
    client.logout()
    User.objects.filter(username="staff").delete()
    _staff()
    client.login(username="staff", password="secret")
    assert client.get(url).status_code == 403
