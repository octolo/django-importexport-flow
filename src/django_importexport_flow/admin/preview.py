"""Import preview rows built from a validated dataframe."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import pandas as pd
from django.contrib import messages
from django.contrib.admin import ModelAdmin
from django.db import models
from django.http import HttpRequest
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext_lazy as _
from virtualqueryset import VirtualQuerySet  # type: ignore[import-untyped]

from ..engine.core.preview import ImportCellMessage
from ..forms import MAX_TABULAR_IMPORT_BYTES
from ..models.preview import DataPreviewRow
from ..utils.helpers import get_setting, preview_scalar
from ..utils.process import validate_import
from ..utils.recoverable_errors import TABULAR_ENGINE_RECOVERABLE

logger = logging.getLogger(__name__)


def _filter_keys_from_cleaned(cleaned: dict) -> dict:
    return {k: v for k, v in cleaned.items() if k.startswith("fr_")}


_PREVIEW_ROW_LIMIT = get_setting("IMPORT_PREVIEW_ROW_LIMIT")


def build_import_validation_summary(validated: dict[str, Any]) -> dict[str, Any]:
    """Serialize diagnostics and counts without duplicating imported cell values."""
    summary: dict[str, Any] = {
        "validated_at": timezone.now().isoformat(),
        "row_count": validated["validation_dataset"]["row_count"],
        "column_paths": list(validated["column_paths"]),
    }
    for level in ("errors", "warnings"):
        summary[level] = [
            {
                "message": str(message),
                "row": message.row if isinstance(message, ImportCellMessage) else None,
                "column": message.column if isinstance(message, ImportCellMessage) else None,
            }
            for message in validated[level]
        ]
        summary[f"{level[:-1]}_count"] = len(validated[level])
    return summary


def validate_stored_import(request: HttpRequest, obj: Any, ask: Any) -> dict[str, Any] | None:
    """Validate a stored upload and persist its latest summary without processing."""
    try:
        validated = validate_import(
            file=ask.data_file,
            import_definition=obj,
            max_bytes=MAX_TABULAR_IMPORT_BYTES,
            user=ask.initiated_by,
            filter_payload=ask.filter_payload,
        )
        ask.validation_report = build_import_validation_summary(validated)
        ask.save(update_fields=["validation_report"])
        return validated
    except MemoryError:
        logger.exception(
            "Not enough memory reading import file for import definition pk=%s", obj.pk
        )
        messages.error(request, _("Not enough memory to read the import file."))
    except TABULAR_ENGINE_RECOVERABLE as exc:
        logger.warning("read_import_filefield failed for import definition pk=%s: %s", obj.pk, exc)
        messages.error(request, str(exc))
    except Exception as exc:
        logger.exception("Unexpected error reading import file for import definition pk=%s", obj.pk)
        messages.error(request, str(exc))
    return None


def show_import_validation_messages(request: HttpRequest, validated: dict[str, Any]) -> None:
    """Group all diagnostics into at most one admin message per severity."""
    for level, key, label in (
        (messages.ERROR, "errors", _("Validation errors")),
        (messages.WARNING, "warnings", _("Validation warnings")),
    ):
        diagnostics = validated[key]
        if diagnostics:
            messages.add_message(
                request,
                level,
                format_html(
                    "<details><summary>{} ({})</summary><ul>{}</ul></details>",
                    label,
                    len(diagnostics),
                    format_html_join("", "<li>{}</li>", ((message,) for message in diagnostics)),
                ),
            )


def build_import_preview_title(report: dict[str, Any]) -> str:
    """Native list header with row, error, and warning counts (no custom template)."""
    return _("Preview — %(rows)s data rows, %(errors)s errors, %(warnings)s warnings") % {
        "rows": report["row_count"],
        "errors": report["error_count"],
        "warnings": report["warning_count"],
    }


def show_import_validation_report_messages(request: HttpRequest, report: dict[str, Any]) -> None:
    """Surface blocking status and truncation notes for the native list preview."""
    if report["has_errors"]:
        messages.warning(
            request,
            _(
                "Errors found. Force import to skip invalid rows as much as possible, "
                "or upload a corrected file."
            ),
        )
    else:
        messages.info(request, _("No blocking errors. Warnings do not prevent import."))
    if report["truncated"]:
        messages.info(
            request,
            _(
                "Showing %(shown)s of %(total)s rows. Validation covers the entire file; "
                "diagnostics appear on the preview table."
            )
            % {
                "shown": report["preview_row_count"],
                "total": report["row_count"],
            },
        )
    if not report["rows"]:
        messages.warning(
            request,
            _("No safely recognized data rows can be displayed. Review the diagnostics above."),
        )


def _column_path_markers(path: str) -> tuple[str, ...]:
    """Message fragments that bind a file-level diagnostic to one import path."""
    return (
        f"matched {path} by similarity",
        f"import field {path}",
        f"column {path}:",
        f"“{path}”",
        f'"{path}"',
    )


def _bind_column_diagnostics(
    messages_by_level: dict[str, list[Any]],
    column_paths: list[str],
) -> dict[str, dict[str, list[str]]]:
    """Attach non-cell diagnostics (fuzzy headers, etc.) to their column path."""
    bound: dict[str, dict[str, list[str]]] = {
        path: {"errors": [], "warnings": []} for path in column_paths
    }
    paths_by_length = sorted(column_paths, key=len, reverse=True)
    for level, messages_list in messages_by_level.items():
        for message in messages_list:
            if isinstance(message, ImportCellMessage):
                continue
            text = str(message)
            for path in paths_by_length:
                if any(marker in text for marker in _column_path_markers(path)):
                    bound[path][level].append(text)
                    break
    return bound


def build_import_validation_report(validated: dict[str, Any]) -> dict[str, Any]:
    """Build a bounded table with per-row, per-cell, and per-column diagnostics."""
    dataset = validated["validation_dataset"]
    frame = validated["dataframe"]
    diagnostics: dict[tuple[int, str], dict[str, list[str]]] = {}
    for level in ("errors", "warnings"):
        for message in validated[level]:
            if isinstance(message, ImportCellMessage):
                cell = diagnostics.setdefault(
                    (message.row, message.column), {"errors": [], "warnings": []}
                )
                cell[level].append(str(message))
    column_paths = [column["path"] for column in dataset["columns"]]
    column_diagnostics = _bind_column_diagnostics(
        {"errors": validated["errors"], "warnings": validated["warnings"]},
        column_paths,
    )
    columns = [
        {
            **column,
            "errors": column_diagnostics[column["path"]]["errors"],
            "warnings": column_diagnostics[column["path"]]["warnings"],
        }
        for column in dataset["columns"]
    ]
    rows: list[dict[str, Any]] = []
    first_line = frame.attrs.get("first_data_line", 2) if frame is not None else 2
    for index, record in enumerate(dataset["rows"]):
        line = first_line + index
        cells: list[dict[str, Any]] = []
        row_errors: list[str] = []
        row_warnings: list[str] = []
        for column in columns:
            cell = diagnostics.get((line, column["path"]), {"errors": [], "warnings": []})
            row_errors.extend(cell["errors"])
            row_warnings.extend(cell["warnings"])
            cells.append(
                {
                    "value": preview_scalar(record[column["path"]]),
                    "errors": cell["errors"],
                    "warnings": cell["warnings"],
                }
            )
        rows.append(
            {
                "line": line,
                "cells": cells,
                "errors": row_errors,
                "warnings": row_warnings,
            }
        )
    all_errors = [str(message) for message in validated["errors"]]
    all_warnings = [str(message) for message in validated["warnings"]]
    for index, column in enumerate(columns):
        total_errors = list(column["errors"])
        total_warnings = list(column["warnings"])
        for row in rows:
            cell = row["cells"][index]
            total_errors.extend(cell["errors"])
            total_warnings.extend(cell["warnings"])
        column["total_errors"] = total_errors
        column["total_warnings"] = total_warnings
    return {
        "columns": columns,
        "rows": rows,
        "row_count": dataset["row_count"],
        "preview_row_count": dataset["preview_row_count"],
        "truncated": dataset["preview_row_count"] < dataset["row_count"],
        "errors": all_errors,
        "warnings": all_warnings,
        "error_count": len(all_errors),
        "warning_count": len(all_warnings),
        "has_errors": bool(all_errors),
    }


def _sanitize_path_to_field_name(path: str, used: set[str]) -> str:
    base = path.replace(".", "_").replace("-", "_")
    if not base.isidentifier():
        base = f"f_{abs(hash(path)) % (10**9)}"
    name = base
    n = 0
    while name in used:
        n += 1
        name = f"{base}_{n}"
    used.add(name)
    return name


def build_import_preview_model_class(
    column_paths: list[str],
    column_labels: list[str],
) -> tuple[type[models.Model], list[str]]:
    """
    Return a concrete unmanaged model class and ``list_display`` field names (same order as paths).

    Field ``verbose_name`` is the human label; technical paths are not stored as DB columns
    (Django field names cannot contain dots).
    """
    if len(column_labels) != len(column_paths):
        raise ValueError("column_labels and column_paths must have the same length.")
    used: set[str] = {"id"}
    fields: dict[str, models.Field] = {
        "id": models.BigAutoField(primary_key=True),
    }
    display_fields: list[str] = []
    for path, label in zip(column_paths, column_labels, strict=True):
        fname = _sanitize_path_to_field_name(path, used)
        fields[fname] = models.CharField(
            max_length=4096,
            verbose_name=label,
            blank=True,
        )
        display_fields.append(fname)

    meta = type(
        "Meta",
        (),
        {
            "managed": False,
            "ordering": ("id",),
            "app_label": "django_importexport_flow",
            "verbose_name": "Import preview row",
            "verbose_name_plural": "Import preview rows",
        },
    )
    attrs = {
        "Meta": meta,
        "__module__": "django_importexport_flow.models.preview",
        **fields,
    }
    cls = type("ImportPreviewDynamic", (DataPreviewRow,), attrs)
    return cls, display_fields


def dataframe_to_preview_rows(
    df: Any,
    column_paths: list[str],
    list_display_fields: list[str],
    *,
    limit: int = _PREVIEW_ROW_LIMIT,
) -> list[dict[str, Any]]:
    """Map dataframe columns (same order as paths) to model field names; include ``id``."""
    if not isinstance(df, pd.DataFrame):
        raise TypeError("dataframe_to_preview_rows expects a pandas DataFrame.")
    if len(df.columns) != len(list_display_fields) or len(column_paths) != len(list_display_fields):
        raise ValueError("DataFrame columns and import paths are out of sync.")
    rows: list[dict[str, Any]] = []
    for i, (_ix, row) in enumerate(df.head(limit).iterrows(), start=1):
        d: dict[str, Any] = {"id": i}
        for col, fn in zip(df.columns, list_display_fields, strict=True):
            d[fn] = str(preview_scalar(row[col]))
        rows.append(d)
    return rows


def _diagnostic_badge(diagnostics: list[str], *, severity: str, label: str) -> str:
    if not diagnostics:
        return ""
    return format_html(
        '<details class="cell-diagnostic cell-diagnostic-{}">'
        '<summary aria-label="{}: {}">{}</summary>'
        '<ul aria-label="{}">{}</ul></details>',
        severity,
        label,
        len(diagnostics),
        len(diagnostics),
        label,
        format_html_join("", "<li>{}</li>", ((message,) for message in diagnostics)),
    )


def _preview_header_count(diagnostics: list[str], *, severity: str, label: str) -> str:
    """Just the count under the column title (expandable for the message list)."""
    if not diagnostics:
        return ""
    return format_html(
        '<details class="header-count header-count-{}">'
        '<summary aria-label="{}: {}">{}</summary>'
        '<ul aria-label="{}">{}</ul></details>',
        severity,
        label,
        len(diagnostics),
        len(diagnostics),
        label,
        format_html_join("", "<li>{}</li>", ((message,) for message in diagnostics)),
    )


def _preview_column_header(
    label: str,
    *,
    errors: list[str],
    warnings: list[str],
    header_errors: list[str] | None = None,
    header_warnings: list[str] | None = None,
) -> str:
    """Column title with counts underneath; dotted rule only for header-level issues."""
    # Label must come first: Django's change_list applies ``capfirst`` to header text.
    header_errors = header_errors if header_errors is not None else errors
    header_warnings = header_warnings if header_warnings is not None else warnings
    rule_class = "column-header-rule"
    if header_errors:
        rule_class += " has-errors"
    if header_warnings:
        rule_class += " has-warnings"
    return format_html(
        '{}<span class="{}"></span><span class="column-header-counts">{}{}</span>',
        label,
        rule_class,
        _preview_header_count(errors, severity="error", label=str(_("Errors"))),
        _preview_header_count(warnings, severity="warning", label=str(_("Warnings"))),
    )


def _preview_diagnostic_cell(errors: list[str], warnings: list[str], *, value: str = "") -> str:
    return format_html(
        '<div class="cell-content"><div class="cell-value">{}</div>'
        '<div class="cell-diagnostics">{}{}</div></div>',
        value,
        _diagnostic_badge(errors, severity="error", label=str(_("Errors"))),
        _diagnostic_badge(warnings, severity="warning", label=str(_("Warnings"))),
    )


def _preview_column(index: int, column: dict[str, Any]) -> Callable[[Any], str]:
    """Render cell values and expandable diagnostic counts."""

    def display(obj: Any) -> str:
        cell = obj._import_preview_row["cells"][index]
        return _preview_diagnostic_cell(cell["errors"], cell["warnings"], value=cell["value"])

    display.short_description = _preview_column_header(  # type: ignore[attr-defined]
        column["label"],
        errors=column["total_errors"],
        warnings=column["total_warnings"],
        header_errors=column["errors"],
        header_warnings=column["warnings"],
    )
    return display


def _preview_row_diagnostics_column(report: dict[str, Any]) -> Callable[[Any], str]:
    """Issues column: per-row badges, header shows file-wide error/warning totals."""

    def display(obj: Any) -> str:
        row = obj._import_preview_row
        return _preview_diagnostic_cell(row["errors"], row["warnings"])

    display.short_description = _preview_column_header(  # type: ignore[attr-defined]
        str(_("Issues")),
        errors=report["errors"],
        warnings=report["warnings"],
        header_errors=[],
        header_warnings=[],
    )
    return display


_PREVIEW_SEARCH_ATTR = "preview_search"


def _preview_row_search_text(record: dict[str, Any]) -> str:
    """Flatten cell values and diagnostics for VirtualQuerySet admin search."""
    parts: list[str] = []
    for cell in record["cells"]:
        parts.append(str(cell["value"]))
        parts.extend(cell["errors"])
        parts.extend(cell["warnings"])
    parts.extend(record.get("errors") or [])
    parts.extend(record.get("warnings") or [])
    return "\n".join(parts)


def build_import_preview_list_payload(
    parent_model_admin: ModelAdmin,
    report: dict[str, Any],
) -> dict[str, Any]:
    """Build a read-only django-boosted list using unsaved hosting-model rows."""
    rows = []
    for record in report["rows"]:
        row = parent_model_admin.model()
        row._import_preview_row = record
        setattr(row, _PREVIEW_SEARCH_ATTR, _preview_row_search_text(record))
        rows.append(row)
    preview_columns = [
        _preview_row_diagnostics_column(report),
        *(_preview_column(index, column) for index, column in enumerate(report["columns"])),
    ]
    return {
        "queryset": VirtualQuerySet(model=parent_model_admin.model, data=rows),
        "list_display": preview_columns,
        "list_display_links": (),
        "list_filter": (),
        "search_fields": (_PREVIEW_SEARCH_ATTR,),
        "list_per_page": max(1, report["preview_row_count"]),
        "show_full_result_count": False,
        "actions_on_top": False,
        "actions_on_bottom": False,
        "can_change": False,
        "has_change_permission": False,
        "has_create": False,
        "has_add_permission": False,
    }
