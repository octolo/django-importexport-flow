"""Create, execute, and relaunch :class:`~django_importexport_flow.models.ImportRequest`."""

from __future__ import annotations

import os
import traceback
from typing import Any, cast

import pandas as pd
from django.db import models, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from ...utils.helpers import get_setting
from .export import collect_dynamic_filter_kwargs
from .hooks import run_import_hook
from .items import (
    _apply_slot_relations,
    _model_objects,
    _scalar_model_kwargs,
    import_row_slots_need_post_create,
)
from .paths import IMPORT_COLUMN_PATHS_KEY, effective_import_column_paths
from .preview import collect_skip_row_indices, normalize_import_dataframe
from .processor import run_import_processor


def create_import_request(
    import_definition: Any,
    uploaded_file: Any,
    filter_payload: dict[str, Any],
    user: Any,
    *,
    relaunched_from: Any = None,
    inferred_column_paths: list[str] | None = None,
    validation_report: dict[str, Any] | None = None,
    related_object: Any | None = None,
    trigger_processing: bool = False,
    asynchronous: bool = False,
) -> Any:
    from django_importexport_flow.models import ImportRequest, ImportRequestRelatedObject
    from django_importexport_flow.models.request import attach_import_file

    if hasattr(uploaded_file, "seek"):
        uploaded_file.seek(0)
    raw = uploaded_file.read()
    name = getattr(uploaded_file, "name", "upload.dat") or "upload.dat"
    fp = dict(filter_payload or {})
    if inferred_column_paths is not None:
        fp[IMPORT_COLUMN_PATHS_KEY] = list(inferred_column_paths)
    ask = ImportRequest(
        import_definition=import_definition,
        filter_payload=fp,
        initiated_by=user,
        status=cast("str", ImportRequest.Status.PENDING),
        relaunched_from=relaunched_from,
        validation_report=dict(validation_report or {}),
    )
    ask.save()
    attach_import_file(
        ask,
        name,
        raw,
        keep_for_later=asynchronous or not trigger_processing,
    )
    if related_object is not None:
        ImportRequestRelatedObject.objects.create(
            import_request=ask,
            content_object=related_object,
        )
    if trigger_processing:
        from ...task import dispatch_import_request

        dispatch_import_request(ask, asynchronous=asynchronous)
    return ask


def _append_row_error(
    errors: list[str],
    *,
    first_data_line_number: int,
    row_idx: int,
    exc: BaseException,
) -> None:
    line_no = first_data_line_number + row_idx
    errors.append(str(_("Row %(i)s: %(err)s") % {"i": line_no, "err": exc}))


def _row_match_value_unusable(value: Any) -> bool:
    if value is None:
        return True
    return bool(isinstance(value, str) and not value.strip())


def _upsert_lookups_for_row(
    merged: dict[str, Any],
    scope_base: dict[str, Any],
    scope_dyn: dict[str, Any],
    match_fields: list[str],
) -> dict[str, Any]:
    """
    Build ``update_or_create`` lookup kwargs: scope (static + dynamic filters) plus
    row match fields. Raises ``ValueError`` when a declared match field is missing
    or empty for this row.
    """
    lookups: dict[str, Any] = {}
    for key in scope_base:
        if key in merged:
            lookups[key] = merged[key]
    for key in scope_dyn:
        if key in merged:
            lookups[key] = merged[key]
    for key in match_fields:
        if key not in merged or _row_match_value_unusable(merged[key]):
            raise ValueError(
                str(_("Match field %(field)s is missing or empty in this row.") % {"field": key})
            )
        lookups[key] = merged[key]
    return lookups


def _persist_one_row(
    model: type[models.Model],
    merged: dict[str, Any],
    m2m_slots: dict[str, dict[int, dict[str, Any]]],
    *,
    match_fields: list[str] | None = None,
    scope_base: dict[str, Any] | None = None,
    scope_dyn: dict[str, Any] | None = None,
) -> None:
    mfields = [str(x).strip() for x in (match_fields or []) if str(x).strip()]
    if mfields:
        lookups = _upsert_lookups_for_row(
            merged,
            scope_base or {},
            scope_dyn or {},
            mfields,
        )
        defaults = {k: v for k, v in merged.items() if k not in lookups}
        obj, _ = _model_objects(model).update_or_create(**lookups, defaults=defaults)
    else:
        obj = _model_objects(model).create(**merged)
    _apply_slot_relations(obj, model, m2m_slots)


def _prepare_import_rows(
    model: Any,
    import_definition: Any,
    df: pd.DataFrame,
    column_paths: list[str],
    base: dict[str, Any],
    dyn: dict[str, Any],
    *,
    first_data_line_number: int,
    skip_row_indices: set[int] | None = None,
) -> tuple[list[tuple[int, dict[str, Any], dict[str, Any]]], list[str]]:
    prepared: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    errors: list[str] = []
    skip = skip_row_indices or set()
    for row_idx, row_data in enumerate(df.iterrows()):
        if row_idx in skip:
            continue
        try:
            row_kw, m2m_slots = _scalar_model_kwargs(
                model, import_definition, row_data[1], column_paths
            )
            prepared.append((row_idx, {**base, **dyn, **row_kw}, m2m_slots))
        except Exception as exc:  # noqa: BLE001 — one bad row must not abort the import
            _append_row_error(
                errors,
                first_data_line_number=first_data_line_number,
                row_idx=row_idx,
                exc=exc,
            )
    return prepared, errors


def _persist_one_prepared_row(
    model: Any,
    row_idx: int,
    merged: dict[str, Any],
    m2m_slots: dict[str, Any],
    *,
    match_fields: list[str],
    scope_base: dict[str, Any],
    scope_dyn: dict[str, Any],
    errors: list[str],
    first_data_line_number: int,
) -> int:
    try:
        with transaction.atomic():
            _persist_one_row(
                model,
                merged,
                m2m_slots,
                match_fields=match_fields,
                scope_base=scope_base,
                scope_dyn=scope_dyn,
            )
    except Exception as exc:  # noqa: BLE001 — one bad row must not abort the import
        _append_row_error(
            errors,
            first_data_line_number=first_data_line_number,
            row_idx=row_idx,
            exc=exc,
        )
        return 0
    return 1


def _persist_prepared_rows(
    model: Any,
    prepared: list[tuple[int, dict[str, Any], dict[str, Any]]],
    errors: list[str],
    *,
    match_fields: list[str],
    batch_size: int,
    scope_base: dict[str, Any],
    scope_dyn: dict[str, Any],
    first_data_line_number: int,
) -> tuple[int, list[str]]:
    imported = 0
    offset = 0
    while offset < len(prepared):
        slice_rows = prepared[offset : offset + batch_size]
        offset += len(slice_rows)
        row_by_row = (
            batch_size == 1
            or bool(match_fields)
            or any(import_row_slots_need_post_create(slots) for _, _, slots in slice_rows)
        )
        if row_by_row:
            imported += _persist_slice_row_by_row(
                model,
                slice_rows,
                match_fields=match_fields,
                scope_base=scope_base,
                scope_dyn=scope_dyn,
                errors=errors,
                first_data_line_number=first_data_line_number,
            )
            continue
        imported += _persist_slice_bulk(
            model,
            slice_rows,
            match_fields=match_fields,
            scope_base=scope_base,
            scope_dyn=scope_dyn,
            errors=errors,
            first_data_line_number=first_data_line_number,
        )
    return imported, errors


def _persist_slice_row_by_row(
    model: Any,
    slice_rows: list[tuple[int, dict[str, Any], dict[str, Any]]],
    **kwargs: Any,
) -> int:
    imported = 0
    for row_idx, merged, m2m_slots in slice_rows:
        imported += _persist_one_prepared_row(model, row_idx, merged, m2m_slots, **kwargs)
    return imported


def _persist_slice_bulk(
    model: Any,
    slice_rows: list[tuple[int, dict[str, Any], dict[str, Any]]],
    **kwargs: Any,
) -> int:
    mergeds = [merged for _, merged, _ in slice_rows]
    try:
        with transaction.atomic():
            model.objects.bulk_create(
                [model(**merged) for merged in mergeds], batch_size=len(mergeds)
            )
    except Exception:  # noqa: BLE001 — one bad row must not abort the import
        return _persist_slice_row_by_row(model, slice_rows, **kwargs)
    return len(mergeds)


def _execute_rows(
    import_definition: Any,
    df: pd.DataFrame,
    filter_cleaned: dict[str, Any],
    *,
    first_data_line_number: int = 2,
    skip_row_indices: set[int] | None = None,
    pre_errors: list[str] | None = None,
) -> tuple[int, list[str]]:
    """
    Rows are grouped into batches of at most ``TABULAR_IMPORT_BATCH_SIZE`` (default
    500, set ``1`` for legacy behaviour).

    * Rows without M2M / reverse O2M slot-derived writes use ``bulk_create`` inside
      one transaction per batch. If that batch fails (e.g. one bad cell), the batch
      is retried row-by-row with one ``transaction.atomic()`` per row so earlier
      rows still commit and errors stay per-line.
    * Rows that need :func:`~django_importexport_flow.engine.core.items._apply_slot_relations`
      stay on the per-row transactional path.
    * ``skip_row_indices`` drops preview-invalid rows so force import can keep valid ones.
    """
    model = import_definition.target.model_class()
    if model is None:
        return 0, [str(_("No target model."))]

    fp = dict(filter_cleaned or {})
    stored = fp.pop(IMPORT_COLUMN_PATHS_KEY, None)
    if stored is not None:
        column_paths = list(stored)
    else:
        column_paths = list(effective_import_column_paths(import_definition))
    if not column_paths:
        return 0, [str(_("No columns for import."))]

    base = dict(import_definition.filter_config or {})
    try:
        dyn = collect_dynamic_filter_kwargs(import_definition, fp)
    except Exception as exc:  # noqa: BLE001 — one bad row must not abort the import
        return 0, [str(exc)]

    match_fields = [
        str(x).strip()
        for x in (
            getattr(import_definition, "match_fields", None)
            or getattr(import_definition, "import_match_fields", None)
            or []
        )
        if x is not None and str(x).strip()
    ]

    raw_batch = int(get_setting("TABULAR_IMPORT_BATCH_SIZE"))
    batch_size = raw_batch if raw_batch > 0 else 500

    prepared, errors = _prepare_import_rows(
        model,
        import_definition,
        df,
        column_paths,
        base,
        dyn,
        first_data_line_number=first_data_line_number,
        skip_row_indices=skip_row_indices,
    )
    if pre_errors:
        errors = [*pre_errors, *errors]
    return _persist_prepared_rows(
        model,
        prepared,
        errors,
        match_fields=match_fields,
        batch_size=batch_size,
        scope_base=base,
        scope_dyn=dyn,
        first_data_line_number=first_data_line_number,
    )


def _run_single_import(
    import_definition: Any,
    source: Any,
    *,
    user: Any,
    filter_payload: dict[str, Any],
    max_bytes: int,
    infer_column_paths: bool = False,
) -> tuple[int, list[str]]:
    result = run_import_processor(
        import_definition,
        source,
        user=user,
        filter_payload=filter_payload,
        preview_only=False,
        max_bytes=max_bytes,
    )
    if result is not None:
        return (0 if result.errors else result.imported_row_count), result.errors
    dataset = run_import_hook(
        import_definition,
        source,
        {"max_bytes": max_bytes, "name": getattr(source, "name", "") or ""},
    )
    df = dataset.dataframe
    fp_payload = dict(filter_payload or {})
    if infer_column_paths:
        from .paths import resolve_import_column_paths

        errors, inferred_paths = resolve_import_column_paths(import_definition, df)
        if errors:
            return 0, errors
        fp_payload[IMPORT_COLUMN_PATHS_KEY] = inferred_paths
    stored_paths = fp_payload.get(IMPORT_COLUMN_PATHS_KEY)
    if stored_paths is not None:
        column_paths = list(stored_paths)
    else:
        column_paths = list(effective_import_column_paths(import_definition))
    df_norm, norm_errs, meta = normalize_import_dataframe(df, import_definition, column_paths)
    if norm_errs:
        return 0, norm_errs

    first_line = int(meta.get("first_data_line", 2))
    pre_errors, skip_indices = collect_skip_row_indices(
        df_norm,
        import_definition,
        list(meta.get("column_paths", column_paths)),
        first_data_line=first_line,
    )
    return _execute_rows(
        import_definition,
        df_norm,
        fp_payload,
        first_data_line_number=first_line,
        skip_row_indices=skip_indices,
        pre_errors=pre_errors,
    )


def run_import_request(ask: Any) -> Any:
    from django_importexport_flow.models import Definition, ImportRequest
    from django_importexport_flow.models.request import request_file

    if not isinstance(ask, ImportRequest):
        raise TypeError("Expected ImportRequest instance.")
    ask.refresh_from_db()
    if ask.status in (ImportRequest.Status.SUCCESS, ImportRequest.Status.FAILURE):
        return ask

    import_definition = ask.import_definition
    max_bytes = get_setting("MAX_TABULAR_IMPORT_BYTES")
    try:
        source = request_file(ask, "data_file")
        manager = Definition.objects.db_manager(import_definition._state.db)
        if manager.has_steps(import_definition.pk):
            from .combined_import import run_combined_import

            n, row_errs = run_combined_import(
                import_definition,
                source,
                user=ask.initiated_by,
                filter_payload=dict(ask.filter_payload or {}),
                max_bytes=max_bytes,
            )
        else:
            n, row_errs = _run_single_import(
                import_definition,
                source,
                user=ask.initiated_by,
                filter_payload=dict(ask.filter_payload or {}),
                max_bytes=max_bytes,
            )
    except Exception:  # noqa: BLE001 — one bad row must not abort the import
        ask.status = cast("str", ImportRequest.Status.FAILURE)
        ask.error_trace = traceback.format_exc()
        ask.completed_at = timezone.now()
        ask.save(update_fields=["status", "error_trace", "completed_at"])
        return ask

    return _complete_import_request(ask, n, row_errs)


def _complete_import_request(ask: Any, row_count: int, errors: list[str]) -> Any:
    ask.imported_row_count = row_count
    ask.completed_at = timezone.now()
    if errors:
        ask.status = ask.Status.FAILURE
        ask.error_trace = "\n".join(errors)
    else:
        ask.status = ask.Status.SUCCESS
        ask.error_trace = ""
    ask.save(
        update_fields=[
            "status",
            "imported_row_count",
            "error_trace",
            "completed_at",
        ]
    )
    return ask


def relaunch_import_request(source_request: Any, user: Any) -> Any:
    from django_importexport_flow.models import ImportRequest
    from django_importexport_flow.models.request import attach_import_file

    if not source_request.data_file:
        raise ValueError("Source request has no file.")
    with source_request.data_file.open("rb") as f:
        content = f.read()
    base = os.path.basename(source_request.data_file.name) or "reimport.dat"
    new_request = ImportRequest(
        import_definition=source_request.import_definition,
        filter_payload=dict(source_request.filter_payload or {}),
        initiated_by=user,
        status=cast("str", ImportRequest.Status.PENDING),
        relaunched_from=source_request,
    )
    new_request.save()
    attach_import_file(new_request, base, content, keep_for_later=True)
    from django_importexport_flow.models import ImportRequestRelatedObject

    for rel in source_request.related_object_links.all():
        ImportRequestRelatedObject.objects.create(
            import_request=new_request,
            content_type_id=rel.content_type_id,
            object_id=rel.object_id,
            object_str=rel.object_str or "",
        )
    return new_request
