"""Admin for persistent import and export requests."""

from __future__ import annotations

from typing import Any, ClassVar

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponseRedirect
from django.urls import reverse
from django.utils.text import smart_split, unescape_string_literal
from django.utils.translation import gettext_lazy as _
from django_boosted import AdminBoostModel, admin_boost_view
from django_boosted.decorators import AdminBoostViewConfig
from virtualqueryset import VirtualQuerySet  # type: ignore[import-untyped]

from ..engine.core.import_ import relaunch_import_request
from ..models import (
    ExportDefinition,
    ExportRequest,
    ExportRequestRelatedObject,
    ImportDefinition,
    ImportRequest,
    ImportRequestRelatedObject,
)
from ..utils.helpers import get_setting
from .format import category_list_filter, format_list_filter
from .mixins import proxy_raw_id_widget
from .preview import (
    build_import_preview_list_payload,
    build_import_preview_title,
    build_import_validation_report,
    show_import_validation_report_messages,
    validate_stored_import,
)


def _related_scope_summary(obj: Any, limit: int = 5) -> str:
    all_links = list(obj.related_object_links.all())
    if not all_links:
        return "—"
    parts = [
        link.object_str or f"{link.content_type_id}:{link.object_id}" for link in all_links[:limit]
    ]
    out = "; ".join(parts)
    if len(all_links) > limit:
        out += "…"
    return out


class ExportRequestAddForm(forms.ModelForm):
    """
    Form used only on the admin Add view.

    Adds an optional ``run_async`` checkbox whose visibility and default value
    are controlled by the ``EXPORT_ADMIN_OFFER_ASYNC`` /
    ``EXPORT_ADMIN_ASYNC_DEFAULT`` settings.
    """

    run_async = forms.BooleanField(
        label=_("Run asynchronously"),
        required=False,
        help_text=_(
            "Enqueue the export task instead of running it inside this HTTP request. "
            "Only effective when IMPORT_TASK_BACKEND is thread, celery, or rq "
            "(with sync, the export always runs inline in this request)."
        ),
    )

    class Meta:
        model = ExportRequest
        fields = (
            "export_definition",
            "export_format",
            "filter_payload",
            "manager_kwargs_payload",
            "template_override",
            "configuration_overrides",
        )


class ExportRequestRelatedObjectInline(admin.TabularInline):
    model = ExportRequestRelatedObject
    extra = 0
    fields = ("content_type", "object_id", "object_str")
    readonly_fields = ("object_str",)


@admin.register(ExportRequest)
class ExportRequestAdmin(admin.ModelAdmin):
    inlines = (ExportRequestRelatedObjectInline,)
    raw_id_fields = ("export_definition",)

    _add_fields_base = (
        "export_definition",
        "export_format",
        "filter_payload",
        "manager_kwargs_payload",
        "template_override",
        "configuration_overrides",
    )

    list_display = (
        "uuid",
        "export_definition",
        "related_scope_summary",
        "export_format",
        "status",
        "output_bytes",
        "created_at",
        "completed_at",
        "initiated_by",
        "created_by",
        "updated_by",
        "updated_at",
    )
    list_filter = (
        "status",
        category_list_filter("", "export", format_field="export_format"),
        format_list_filter("export_format", "export"),
        "created_at",
    )
    search_fields = ("uuid",)
    readonly_fields = (
        "uuid",
        "export_definition",
        "export_format",
        "filter_payload",
        "manager_kwargs_payload",
        "template_override",
        "configuration_overrides",
        "status",
        "output_bytes",
        "output_file",
        "error_trace",
        "created_at",
        "completed_at",
        "initiated_by",
        "created_by",
        "updated_by",
        "updated_at",
    )
    ordering = ("-created_at",)

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("related_object_links")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "export_definition":
            kwargs["queryset"] = ExportDefinition.objects.all()
            kwargs["widget"] = proxy_raw_id_widget(
                db_field,
                self.admin_site,
                ExportDefinition,
                using=kwargs.get("using"),
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.display(description=_("Related scope"))
    def related_scope_summary(self, obj: ExportRequest) -> str:
        return _related_scope_summary(obj)

    def has_add_permission(self, request):
        return request.user.is_superuser

    def get_form(self, request, obj=None, **kwargs):
        if obj is None:
            kwargs["form"] = ExportRequestAddForm
        return super().get_form(request, obj, **kwargs)

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        initial["run_async"] = get_setting("EXPORT_ADMIN_ASYNC_DEFAULT", False)
        return initial

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            fields = list(self._add_fields_base)
            if get_setting("EXPORT_ADMIN_OFFER_ASYNC", True):
                fields.append("run_async")
            return ((None, {"fields": fields}),)
        return super().get_fieldsets(request, obj)

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return (
                "uuid",
                "status",
                "output_bytes",
                "output_file",
                "error_trace",
                "completed_at",
                "initiated_by",
                "created_at",
                "created_by",
                "updated_by",
                "updated_at",
            )
        return self.readonly_fields

    def save_model(self, request, obj, form, change):
        if not change:
            obj.status = ExportRequest.Status.PENDING
            if request.user.is_authenticated:
                obj.initiated_by = request.user
            # Flags consumed by save_related() after inlines are saved.
            obj._trigger_processing_after_related = True
            obj._run_async = bool(form.cleaned_data.get("run_async", False))
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        obj = form.instance
        if not change and getattr(obj, "_trigger_processing_after_related", False):
            obj._trigger_processing_after_related = False
            run_async = getattr(obj, "_run_async", False)
            obj.save(trigger_processing=True, asynchronous=run_async)
            obj.refresh_from_db()
            if obj.status == ExportRequest.Status.FAILURE:
                self.message_user(
                    request,
                    _("Export failed: %(trace)s") % {"trace": (obj.error_trace or "")[:2000]},
                    level=messages.ERROR,
                )
            elif obj.status == ExportRequest.Status.SUCCESS:
                self.message_user(
                    request,
                    _("Export completed: %(n)s bytes.") % {"n": obj.output_bytes or 0},
                )
            elif obj.status == ExportRequest.Status.PROCESSING:
                self.message_user(
                    request,
                    _(
                        "Export queued for background processing. Refresh this page to see the result."
                    ),
                    level=messages.INFO,
                )


class ImportRequestAddForm(forms.ModelForm):
    """
    Form used only on the admin Add view.

    Adds an optional ``run_async`` checkbox whose visibility and default value
    are controlled by the ``IMPORT_ADMIN_OFFER_ASYNC`` /
    ``IMPORT_ADMIN_ASYNC_DEFAULT`` settings.
    """

    run_async = forms.BooleanField(
        label=_("Run asynchronously"),
        required=False,
        help_text=_(
            "Enqueue the import task instead of running it inside this HTTP request. "
            "Only effective when IMPORT_TASK_BACKEND is thread, celery, or rq "
            "(with sync, the import always runs inline in this request)."
        ),
    )

    class Meta:
        model = ImportRequest
        fields = ("import_definition", "data_file", "filter_payload")


class ImportRequestRelatedObjectInline(admin.TabularInline):
    model = ImportRequestRelatedObject
    extra = 0
    fields = ("content_type", "object_id", "object_str")
    readonly_fields = ("object_str",)


@admin.register(ImportRequest)
class ImportRequestAdmin(AdminBoostModel):
    actions = ("relaunch_selected",)
    inlines = (ImportRequestRelatedObjectInline,)
    raw_id_fields = ("import_definition",)

    class Media:
        css: ClassVar[dict[str, tuple[str, ...]]] = {
            "all": ("django_importexport_flow/admin/import_preview.css",)
        }

    _add_fields_base = ("import_definition", "data_file", "filter_payload")

    list_display = (
        "uuid",
        "import_definition",
        "related_scope_summary",
        "status",
        "imported_row_count",
        "created_at",
        "completed_at",
        "initiated_by",
        "created_by",
        "updated_by",
        "updated_at",
        "relaunched_from",
    )
    list_filter = (
        "status",
        category_list_filter("import_definition__category_configs__category_key", "import"),
        format_list_filter(
            "import_definition__category_configs__format_configs__format_key",
            "import",
        ),
        "created_at",
    )
    search_fields = ("uuid",)
    readonly_fields = (
        "uuid",
        "import_definition",
        "relaunched_from",
        "data_file",
        "filter_payload",
        "status",
        "imported_row_count",
        "validation_report",
        "error_trace",
        "created_at",
        "completed_at",
        "initiated_by",
        "created_by",
        "updated_by",
        "updated_at",
    )
    ordering = ("-created_at",)

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("related_object_links")

    def get_search_results(self, request: HttpRequest, queryset: QuerySet, search_term: str):
        """Search preview rows in memory via VirtualQuerySet; keep ORM search elsewhere."""
        if isinstance(queryset, VirtualQuerySet):
            term = (search_term or "").strip()
            if not term:
                return queryset, False
            filtered = queryset
            for bit in smart_split(term):
                if bit.startswith(('"', "'")) and bit[0] == bit[-1]:
                    bit = unescape_string_literal(bit)
                filtered = filtered.filter(preview_search__icontains=bit)
            return filtered, False
        return super().get_search_results(request, queryset, search_term)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "import_definition":
            kwargs["queryset"] = ImportDefinition.objects.all()
            kwargs["widget"] = proxy_raw_id_widget(
                db_field,
                self.admin_site,
                ImportDefinition,
                using=kwargs.get("using"),
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.display(description=_("Related scope"))
    def related_scope_summary(self, obj: ImportRequest) -> str:
        return _related_scope_summary(obj)

    def has_add_permission(self, request):
        return request.user.is_superuser

    def get_form(self, request, obj=None, **kwargs):
        if obj is None:
            kwargs["form"] = ImportRequestAddForm
        return super().get_form(request, obj, **kwargs)

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        initial["run_async"] = get_setting("IMPORT_ADMIN_ASYNC_DEFAULT", False)
        return initial

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            fields = list(self._add_fields_base)
            if get_setting("IMPORT_ADMIN_OFFER_ASYNC", True):
                fields.append("run_async")
            return ((None, {"fields": fields}),)
        return super().get_fieldsets(request, obj)

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return (
                "uuid",
                "status",
                "imported_row_count",
                "validation_report",
                "error_trace",
                "completed_at",
                "initiated_by",
                "relaunched_from",
                "created_at",
                "created_by",
                "updated_by",
                "updated_at",
            )
        return self.readonly_fields

    def _preview_url(self, obj: ImportRequest) -> str:
        return reverse(
            "admin:django_importexport_flow_importrequest_preview",
            args=[obj.pk],
            current_app=self.admin_site.name,
        )

    def _change_url(self, obj: ImportRequest) -> str:
        return reverse(
            "admin:django_importexport_flow_importrequest_change",
            args=[obj.pk],
            current_app=self.admin_site.name,
        )

    def _confirm_import_url(self, obj: ImportRequest) -> str:
        return reverse(
            "admin:django_importexport_flow_importrequest_confirm_import",
            args=[obj.pk],
            current_app=self.admin_site.name,
        )

    def _import_data_url(self, definition: ImportDefinition) -> str:
        return reverse(
            "admin:django_importexport_flow_importdefinition_import_tabular_data",
            args=[definition.pk],
            current_app=self.admin_site.name,
        )

    def _preview_object_tools(
        self,
        obj: ImportRequest,
        *,
        can_confirm: bool,
        can_upload: bool,
        has_errors: bool,
    ) -> list[dict[str, str]]:
        tools: list[dict[str, str]] = []
        if can_confirm:
            tools.append(
                {
                    "url": self._confirm_import_url(obj),
                    "label": str(_("Force import") if has_errors else _("Confirm import")),
                }
            )
        if has_errors and can_upload:
            tools.append(
                {
                    "url": self._import_data_url(obj.import_definition),
                    "label": str(_("Upload a corrected file")),
                }
            )
        return tools

    @admin_boost_view(
        "list",
        _("Preview"),
        config=AdminBoostViewConfig(permission="view"),
    )
    def preview(self, request, obj):
        """Preview an import request with the native django-boosted list view."""
        definition = obj.import_definition
        validated = validate_stored_import(request, definition, obj)
        if validated is None:
            return HttpResponseRedirect(self._change_url(obj))
        report = build_import_validation_report(validated)
        show_import_validation_report_messages(request, report)
        definition_admin = self.admin_site.get_model_admin(ImportDefinition)
        can_confirm = obj.status == ImportRequest.Status.PENDING and (
            definition_admin.has_change_permission(request, definition)
        )
        can_upload = definition_admin.has_change_permission(request, definition)
        return {
            **build_import_preview_list_payload(self, report),
            "title": build_import_preview_title(report),
            "media": self.media,
            "import_validation": report,
            "can_confirm": can_confirm,
            "can_upload": can_upload,
            "object_tools_items": self._preview_object_tools(
                obj,
                can_confirm=can_confirm,
                can_upload=can_upload,
                has_errors=report["has_errors"],
            ),
        }

    @admin_boost_view(
        "confirm",
        _("Confirm import"),
        config=AdminBoostViewConfig(permission="change", hidden=True),
    )
    def confirm_import(self, request, obj, confirmed=False):
        """Confirm a pending import request via the native django-boosted confirm view."""
        definition = obj.import_definition
        definition_admin = self.admin_site.get_model_admin(ImportDefinition)
        if not definition_admin.has_change_permission(request, definition):
            raise PermissionDenied
        if obj.status != ImportRequest.Status.PENDING:
            messages.error(request, _("Import request not found or already processed."))
            return HttpResponseRedirect(self._change_url(obj))

        validated = validate_stored_import(request, definition, obj)
        if validated is None:
            return HttpResponseRedirect(self._change_url(obj))

        report = build_import_validation_report(validated)
        preview_url = self._preview_url(obj)
        force = bool(report["has_errors"])
        if not confirmed:
            if force:
                return {
                    "confirm": _(
                        "Force import of %(rows)s data row(s)? Invalid rows will be "
                        "skipped as much as possible (%(errors)s error(s), "
                        "%(warnings)s warning(s))."
                    )
                    % {
                        "rows": report["row_count"],
                        "errors": report["error_count"],
                        "warnings": report["warning_count"],
                    },
                    "choices": [_("Force import"), _("Cancel")],
                    "original_url": preview_url,
                }
            return {
                "confirm": _(
                    "Confirm import of %(rows)s data row(s)? Warnings do not prevent import."
                )
                % {"rows": report["row_count"]},
                "choices": [_("Confirm import"), _("Cancel")],
                "original_url": preview_url,
            }

        async_ok = get_setting("IMPORT_TASK_BACKEND", "sync") != "sync" and bool(
            get_setting("IMPORT_ADMIN_ASYNC_DEFAULT", False)
        )
        obj.save(trigger_processing=True, asynchronous=async_ok)
        obj.refresh_from_db()
        if obj.status == ImportRequest.Status.PROCESSING:
            messages.info(
                request,
                _(
                    "Import is running in the background. Check the import request "
                    "record for the final status."
                ),
            )
        elif obj.status == ImportRequest.Status.SUCCESS:
            messages.success(
                request,
                _("Imported %(n)s row(s).") % {"n": obj.imported_row_count or 0},
            )
        elif (obj.imported_row_count or 0) > 0:
            messages.warning(
                request,
                _(
                    "Imported %(n)s row(s); some rows were skipped. "
                    "See the import request record for details."
                )
                % {"n": obj.imported_row_count},
            )
            if obj.error_trace:
                messages.warning(request, obj.error_trace[:4000])
        else:
            messages.error(request, _("Import failed. See the import request record for details."))
            if obj.error_trace:
                messages.error(request, obj.error_trace[:4000])
        return HttpResponseRedirect(self._change_url(obj))

    def save_model(self, request, obj, form, change):
        if not change:
            obj.status = ImportRequest.Status.PENDING
            if request.user.is_authenticated:
                obj.initiated_by = request.user
            # Flags consumed by save_related() after inlines are saved.
            obj._trigger_processing_after_related = True
            obj._run_async = bool(form.cleaned_data.get("run_async", False))
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        obj = form.instance
        if not change and getattr(obj, "_trigger_processing_after_related", False):
            obj._trigger_processing_after_related = False
            run_async = getattr(obj, "_run_async", False)
            obj.save(trigger_processing=True, asynchronous=run_async)
            obj.refresh_from_db()
            if obj.status == ImportRequest.Status.FAILURE:
                self.message_user(
                    request,
                    _("Import failed: %(trace)s") % {"trace": (obj.error_trace or "")[:2000]},
                    level=messages.ERROR,
                )
            elif obj.status == ImportRequest.Status.SUCCESS:
                self.message_user(
                    request,
                    _("Imported %(n)s row(s) successfully.") % {"n": obj.imported_row_count or 0},
                )
            elif obj.status == ImportRequest.Status.PROCESSING:
                self.message_user(
                    request,
                    _(
                        "Import queued for background processing. Refresh this page to see the result."
                    ),
                    level=messages.INFO,
                )

    @admin.action(description=_("Relaunch selected requests (new row, same file)"))
    def relaunch_selected(self, request, queryset):
        n = 0
        for ask in queryset:
            try:
                relaunch_import_request(ask, request.user)
                n += 1
            except Exception as exc:  # noqa: BLE001 — one failed relaunch must not abort the rest
                self.message_user(
                    request,
                    _("Relaunch failed for %(uuid)s: %(err)s") % {"uuid": ask.uuid, "err": exc},
                    level=messages.ERROR,
                )
        if n:
            self.message_user(
                request,
                _("Created %(n)s new pending import request(s).") % {"n": n},
            )
