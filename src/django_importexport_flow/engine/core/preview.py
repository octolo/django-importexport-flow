"""Normalize uploaded tables and validate before commit."""

from __future__ import annotations

import re
from collections.abc import Callable
from decimal import Decimal
from functools import partial
from typing import Any, Self

import pandas as pd
import phonenumbers
from django import forms
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _

from ...utils.helpers import (
    M2M_SLOT_PATH_PATTERN,
    _next_model_for_rel_field,
    get_field_or_accessor,
    get_setting,
    normalize_table_column,
    parse_reverse_expand_spec,
)
from .headers import (
    configured_import_header_aliases,
    header_similarity_threshold,
    ignore_unknown_import_headers,
    match_import_header_columns,
)
from .headers import (
    spreadsheet_configuration as _spreadsheet_configuration,
)
from .hooks import _load_hook
from .paths import (
    effective_import_column_paths,
    resolve_import_column_paths,
    sample_headers_for_import_definition,
)

ImportValueValidator = Callable[[Any], Any]
ImportValueCleaner = Callable[[Any], Any]


class ImportCellMessage(str):
    """Keep string-compatible diagnostics with their source cell coordinates."""

    row: int
    column: str

    def __new__(cls, message: str, *, row: int, column: str) -> Self:
        instance = super().__new__(cls, message)
        instance.row = row
        instance.column = column
        return instance


def _expected_headers(import_definition: Any, column_paths: list[str] | None = None) -> list[str]:
    return sample_headers_for_import_definition(import_definition, column_paths=column_paths)


def _trim_import_value(value: Any) -> Any:
    return value.strip() if isinstance(value, str) else value


def _collapse_import_whitespace(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return re.sub(r"\s+", " ", value).strip()


def _clean_import_email(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return re.sub(
        r"(@[A-Za-z0-9.-]+)[,;](?=[A-Za-z]{2,}(?:$|[\s/;,]))",
        r"\1.",
        value.strip(),
    )


def _clean_import_phone(value: Any, country: str) -> Any:
    if not isinstance(value, str) or not value.strip():
        return value
    raw = value.strip()
    if raw.startswith("00"):
        raw = "+" + raw[2:]
    try:
        number = phonenumbers.parse(raw, country)
    except phonenumbers.NumberParseException as exc:
        raise ValidationError(_("Enter a valid phone number.")) from exc
    if number.extension or not phonenumbers.is_valid_number(number):
        raise ValidationError(_("Enter a valid phone number."))
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)


_IMPORT_VALUE_CLEANERS: dict[str, ImportValueCleaner] = {
    "strip": _trim_import_value,
    "collapse_whitespace": _collapse_import_whitespace,
    "email": _clean_import_email,
}


def _columns_match_paths(df: pd.DataFrame, col_paths: list[str]) -> bool:
    for i, p in enumerate(col_paths):
        if str(df.columns[i]).strip() != normalize_table_column(str(p)):
            return False
    return True


def _maybe_strip_label_data_row(
    df: pd.DataFrame,
    import_definition: Any,
    model: type[models.Model],
    col_paths: list[str],
) -> pd.DataFrame:
    if df.empty:
        return df
    expected_labels = sample_headers_for_import_definition(
        import_definition, column_paths=col_paths
    )
    first = df.iloc[0]
    if not all(
        _header_matches_expected_import(
            str(first.iloc[i]).strip(),
            str(expected_labels[i]).strip(),
            model,
            col_paths[i],
        )
        for i in range(len(col_paths))
    ):
        return df
    return df.iloc[1:].reset_index(drop=True)


def _import_process_aliases(setting_name: str) -> dict[str, str]:
    configured = get_setting(setting_name)
    if not isinstance(configured, dict):
        raise ValidationError(_("%(setting)s must be an object.") % {"setting": setting_name})
    aliases: dict[str, str] = {}
    for name, path in configured.items():
        if (
            not isinstance(name, str)
            or not name.strip()
            or "." in name
            or not isinstance(path, str)
            or "." not in path.strip()
        ):
            raise ValidationError(
                _("%(setting)s must map alias names to dotted callable paths.")
                % {"setting": setting_name}
            )
        normalized = name.strip().lower()
        if normalized in aliases:
            raise ValidationError(
                _("Duplicate alias %(alias)s in %(setting)s.")
                % {"alias": normalized, "setting": setting_name}
            )
        aliases[normalized] = path.strip()
    return aliases


def _resolve_import_process(
    name: str,
    builtins: dict[str, ImportValueCleaner],
    aliases: dict[str, str],
) -> ImportValueCleaner | None:
    alias_path = aliases.get(name.lower())
    if alias_path is not None:
        return _load_hook(alias_path)
    if name.lower() in builtins:
        return builtins[name.lower()]
    if "." in name:
        return _load_hook(name)
    return None


def _import_field_processes(
    import_definition: Any,
    option: str,
    builtins: dict[str, ImportValueCleaner],
) -> tuple[dict[str, list[tuple[str, ImportValueCleaner]]], list[str]]:
    configuration = _spreadsheet_configuration(import_definition)
    if option not in configuration:
        return {}, []
    raw_cleaners = configuration[option]
    if not isinstance(raw_cleaners, dict):
        return {}, [str(_("%(option)s must be an object.") % {"option": option})]

    aliases = _import_process_aliases(
        "CLEANER_ALIASES" if option == "import_field_cleaners" else "VALIDATOR_ALIASES"
    )
    allowed_paths = {
        normalize_table_column(str(path))
        for path in effective_import_column_paths(import_definition)
    }
    field_cleaners: dict[str, list[tuple[str, ImportValueCleaner]]] = {}
    errors: list[str] = []
    for path, configured_cleaners in raw_cleaners.items():
        if not isinstance(path, str) or not path.strip():
            errors.append(
                str(_("%(option)s keys must be non-empty field paths.") % {"option": option})
            )
            continue
        normalized_path = normalize_table_column(path)
        if normalized_path not in allowed_paths:
            errors.append(
                str(
                    _("Unknown import field path in %(option)s: %(path)s.")
                    % {"option": option, "path": path}
                )
            )
            continue
        cleaners = (
            [configured_cleaners] if isinstance(configured_cleaners, str) else configured_cleaners
        )
        if not isinstance(cleaners, list) or not all(
            isinstance(cleaner, str) for cleaner in cleaners
        ):
            errors.append(
                str(
                    _("Processes for %(path)s in %(option)s must be a name or list of names.")
                    % {"path": path, "option": option}
                )
            )
            continue
        processes: list[tuple[str, ImportValueCleaner]] = []
        for cleaner in cleaners:
            name = cleaner.strip()
            process = _resolve_import_process(name, builtins, aliases)
            if process is None:
                errors.append(
                    str(
                        _("Unsupported import field process in %(option)s for %(path)s: %(name)s.")
                        % {"option": option, "path": path, "name": name}
                    )
                )
                continue
            processes.append((name, process))
        field_cleaners[normalized_path] = processes
    return field_cleaners, errors


def _apply_import_field_cleaners(
    df: pd.DataFrame,
    import_definition: Any,
    *,
    first_data_line: int,
) -> tuple[pd.DataFrame, list[str], list[str]]:
    country = _spreadsheet_configuration(import_definition).get("import_phone_country", "FR")
    phone_cleaner = partial(
        _clean_import_phone,
        country=country.upper() if isinstance(country, str) else country,
    )
    field_cleaners, errors = _import_field_processes(
        import_definition,
        "import_field_cleaners",
        {
            **_IMPORT_VALUE_CLEANERS,
            "phone": phone_cleaner,
        },
    )
    if errors or not field_cleaners:
        return df, errors, []
    if any(
        process is phone_cleaner
        for processes in field_cleaners.values()
        for _name, process in processes
    ) and (not isinstance(country, str) or country.upper() not in phonenumbers.SUPPORTED_REGIONS):
        return df, [str(_("Invalid import_phone_country ISO country code."))], []

    cleaned = df.copy()
    warnings: list[str] = []
    for path, cleaners in field_cleaners.items():
        if path not in cleaned.columns:
            continue
        values = list(cleaned[path])
        for index, value in enumerate(values):
            if not isinstance(value, str):
                continue
            for cleaner, process in cleaners:
                try:
                    next_value = process(value)
                    if not isinstance(next_value, str):
                        raise TypeError(f"Import cleaner {cleaner} must return a string.")
                except ValidationError as exc:
                    message = _("Cleaner %(cleaner)s could not clean the value: %(error)s") % {
                        "cleaner": cleaner,
                        "error": "; ".join(exc.messages),
                    }
                else:
                    if not isinstance(value, str) or next_value == value:
                        continue
                    value = next_value
                    message = _("Value normalized by cleaner %(cleaner)s.") % {
                        "cleaner": cleaner,
                    }
                warnings.append(
                    ImportCellMessage(
                        str(
                            _("Row %(row)s, column %(column)s: %(message)s")
                            % {
                                "row": first_data_line + index,
                                "column": path,
                                "message": message,
                            }
                        ),
                        row=first_data_line + index,
                        column=path,
                    )
                )
            values[index] = value
        cleaned[path] = values
    return cleaned, errors, warnings


def _finish_normalized_frame(
    out: pd.DataFrame,
    import_definition: Any,
    model: type[models.Model],
    col_paths: list[str],
    meta: dict[str, Any],
    *,
    strip_label_row: bool = True,
) -> tuple[pd.DataFrame, list[str], dict[str, Any]]:
    if strip_label_row:
        before = len(out)
        out = _maybe_strip_label_data_row(out, import_definition, model, col_paths)
        if len(out) < before:
            meta["first_data_line"] = 3
    out, cleaner_errors, cleaner_warnings = _apply_import_field_cleaners(
        out, import_definition, first_data_line=meta["first_data_line"]
    )
    meta.setdefault("warnings", [])
    meta["warnings"].extend(cleaner_warnings)
    return out, cleaner_errors, meta


def _normalize_matched_headers(
    df: pd.DataFrame,
    import_definition: Any,
    model: type[models.Model],
    col_paths: list[str],
    meta: dict[str, Any],
    *,
    allow_partial_headers: bool,
    ignore_unknown: bool,
    configuration: dict[str, Any],
    threshold: float | None,
) -> tuple[pd.DataFrame, list[str], dict[str, Any]]:
    errors, columns, warnings = match_import_header_columns(
        model,
        [str(column) for column in df.columns],
        col_paths,
        threshold if threshold is not None else 100,
        ignore_unknown_headers=ignore_unknown,
        configuration=configuration,
    )
    meta["warnings"] = warnings
    if not columns:
        return df, errors or [str(_("No columns for import."))], meta
    if errors and not allow_partial_headers:
        return df, errors, meta
    matched = list(columns.values())
    out = df.iloc[:, list(columns)].set_axis(matched, axis="columns")
    paths = matched
    if allow_partial_headers or ignore_unknown:
        meta["column_paths"] = matched
        meta["partial_headers"] = bool(errors)
    else:
        out = out.reindex(columns=col_paths)
        paths = col_paths
    out, cleaner_errors, meta = _finish_normalized_frame(out, import_definition, model, paths, meta)
    return out, [*errors, *cleaner_errors], meta


def normalize_import_dataframe(
    df: pd.DataFrame,
    import_definition: Any,
    col_paths: list[str],
    *,
    allow_partial_headers: bool = False,
) -> tuple[pd.DataFrame, list[str], dict[str, Any]]:
    """
    Align ``df`` to ``col_paths`` and strip an optional human-label row.

    Returns ``(dataframe, errors, meta)``; ``meta`` includes the 1-based
    ``first_data_line`` and cleaner ``warnings`` when cleaning is applied.
    ``allow_partial_headers`` is preview-only: header errors remain blocking,
    but uniquely recognized columns can still be cleaned and validated.
    """
    meta: dict[str, Any] = {"first_data_line": 2}
    if not col_paths:
        return df, [str(_("No columns for import."))], meta
    model = import_definition.target.model_class() if import_definition.target_id else None
    if model is None:
        return df, [str(_("Target model is not set."))], meta

    ignore_unknown = ignore_unknown_import_headers(import_definition)
    configuration = _spreadsheet_configuration(import_definition)
    configured_aliases = configured_import_header_aliases(
        import_definition, allowed_paths=col_paths
    )
    flexible = allow_partial_headers or ignore_unknown or bool(configured_aliases)
    if len(df.columns) != len(col_paths) and not flexible:
        return (
            df,
            [str(_("File columns must match the definition (column count)."))],
            meta,
        )

    threshold = header_similarity_threshold(import_definition)
    if threshold is not None or flexible:
        return _normalize_matched_headers(
            df,
            import_definition,
            model,
            col_paths,
            meta,
            allow_partial_headers=allow_partial_headers,
            ignore_unknown=ignore_unknown,
            configuration=configuration,
            threshold=threshold,
        )

    if _columns_match_paths(df, col_paths):
        out = df.copy()
        out.columns = list(col_paths)
        return _finish_normalized_frame(out, import_definition, model, col_paths, meta)

    expected_labels = sample_headers_for_import_definition(
        import_definition, column_paths=col_paths
    )
    if all(
        _header_matches_expected_import(
            str(list(df.columns)[i]).strip(),
            str(expected_labels[i]).strip(),
            model,
            col_paths[i],
            configuration=configuration,
        )
        for i in range(len(col_paths))
    ):
        out = df.copy()
        out.columns = list(col_paths)
        return _finish_normalized_frame(
            out, import_definition, model, col_paths, meta, strip_label_row=False
        )

    return (
        df,
        [
            str(
                _(
                    "Could not match file columns to import paths "
                    "(technical paths or legacy label headers)."
                )
            )
        ],
        meta,
    )


def _header_matches_expected_import(
    actual: str,
    expected: str,
    model: type[models.Model],
    path: str,
    *,
    configuration: dict[str, Any] | None = None,
) -> bool:
    from ...utils.translations import import_header_aliases

    a = actual.strip()
    aliases = import_header_aliases(model, path, configuration=configuration)
    if a == expected.strip() or a in aliases:
        return True
    return any(base and a.startswith(base) for base in aliases)


def _reverse_expand_warnings(column_paths: list[str]) -> list[str]:
    warnings: list[str] = []
    for spec in column_paths:
        label = str(spec)
        if parse_reverse_expand_spec(label):
            warnings.append(
                str(_("“%(col)s”: reverse-expand columns are not imported.") % {"col": label})
            )
    return warnings


def _validate_boolean_value(value: Any) -> None:
    if isinstance(value, bool):
        return
    valid_values = {"true", "false", "1", "0", "yes", "no", "y", "n", "on", "off"}
    if str(value).strip().lower() not in valid_values:
        raise ValidationError(_("Enter a valid boolean value."))


def _validate_phone_value(value: Any) -> None:
    phone = str(value).strip()
    digits = sum(character.isdigit() for character in phone)
    if not re.fullmatch(r"\+?[0-9(). -]+", phone) or not 7 <= digits <= 15:
        raise ValidationError(_("Enter a valid phone number."))


def _import_type_validators() -> dict[str, ImportValueValidator]:
    integer_validator = forms.IntegerField().clean
    float_validator = forms.FloatField().clean
    decimal_validator = forms.DecimalField().clean
    boolean_validator = _validate_boolean_value
    ip_address_validator = forms.GenericIPAddressField().clean
    return {
        "str": forms.CharField().clean,
        "email": forms.EmailField().clean,
        "url": forms.URLField().clean,
        "slug": forms.SlugField().clean,
        "int": integer_validator,
        "integer": integer_validator,
        "positive_integer": forms.IntegerField(min_value=0).clean,
        "float": float_validator,
        "positive_float": forms.FloatField(min_value=0).clean,
        "decimal": decimal_validator,
        "positive_decimal": forms.DecimalField(min_value=Decimal(0)).clean,
        "percentage": forms.DecimalField(
            min_value=Decimal(0),
            max_value=Decimal(100),
        ).clean,
        "port": forms.IntegerField(min_value=0, max_value=65535).clean,
        "bool": boolean_validator,
        "boolean": boolean_validator,
        "date": forms.DateField().clean,
        "datetime": forms.DateTimeField().clean,
        "time": forms.TimeField().clean,
        "uuid": forms.UUIDField().clean,
        "ip": ip_address_validator,
        "ip_address": ip_address_validator,
        "ipv4": forms.GenericIPAddressField(protocol="IPv4").clean,
        "ipv6": forms.GenericIPAddressField(protocol="IPv6").clean,
        "json": forms.JSONField().clean,
        "phone": _validate_phone_value,
    }


def _import_field_types(
    import_definition: Any,
) -> tuple[dict[str, ImportValueValidator], list[str]]:
    configuration = _spreadsheet_configuration(import_definition)
    if "import_field_types" not in configuration:
        return {}, []
    raw_types = configuration["import_field_types"]
    if not isinstance(raw_types, dict):
        return {}, [str(_("import_field_types must be an object."))]

    allowed_paths = {
        normalize_table_column(str(path))
        for path in effective_import_column_paths(import_definition)
    }
    validators = _import_type_validators()
    aliases = _import_process_aliases("VALIDATOR_ALIASES")
    field_types: dict[str, ImportValueValidator] = {}
    errors: list[str] = []
    for path, field_type in raw_types.items():
        if not isinstance(path, str) or not path.strip():
            errors.append(str(_("import_field_types keys must be non-empty field paths.")))
            continue
        normalized_path = normalize_table_column(path)
        if normalized_path not in allowed_paths:
            errors.append(
                str(
                    _("Unknown import field path in import_field_types: %(path)s.") % {"path": path}
                )
            )
            continue
        validator = (
            _resolve_import_process(field_type.strip(), validators, aliases)
            if isinstance(field_type, str)
            else None
        )
        if validator is None:
            errors.append(
                str(
                    _("Unsupported import field type for %(path)s: %(type)s.")
                    % {"path": path, "type": field_type}
                )
            )
            continue
        field_types[normalized_path] = validator
    return field_types, errors


def _model_field_for_path(model: type[models.Model], path: str) -> Any | None:
    current = model
    slot = M2M_SLOT_PATH_PATTERN.match(path)
    if slot:
        relation, _slot_index, path = slot.groups()
        relation_field = get_field_or_accessor(current, relation)
        if relation_field is None:
            return None
        related = _next_model_for_rel_field(relation_field)
        if related is None:
            return None
        current = related

    parts = path.split(".")
    for index, part in enumerate(parts):
        field = get_field_or_accessor(current, part)
        if field is None:
            return None
        if index == len(parts) - 1:
            if getattr(field, "many_to_many", False) or getattr(field, "one_to_many", False):
                return None
            return field if hasattr(field, "to_python") else None
        related = _next_model_for_rel_field(field)
        if related is None:
            return None
        current = related
    return None


def _cell_is_empty(value: Any) -> bool:
    if isinstance(value, (dict, list, tuple, set)):
        return False
    return bool(pd.isna(value))


def validate_import_field_validators(
    df: pd.DataFrame,
    import_definition: Any,
    *,
    first_data_line: int,
) -> list[str]:
    """Run explicitly configured validators on non-empty normalized cells.

    Args:
        df: Normalized source rows, after configured cleaners.
        import_definition: Import defining field validator names or paths.
        first_data_line: One-based source line of the first data row.

    Returns:
        Configuration errors or blocking row and column validation errors.

    Raises:
        ImportError: If a configured callable cannot be imported.
        TypeError: If a configured path does not resolve to a callable.
        ValidationError: If a callable is outside the allowed modules.
    """
    if "import_field_validators" not in _spreadsheet_configuration(import_definition):
        return []
    field_validators, errors = _import_field_processes(
        import_definition, "import_field_validators", _import_type_validators()
    )
    if errors:
        return errors
    for path, validators in field_validators.items():
        if path not in df.columns:
            continue
        for index, value in enumerate(df[path]):
            if _cell_is_empty(value) or (isinstance(value, str) and not value.strip()):
                continue
            for _name, validator in validators:
                try:
                    validator(value)
                except ValidationError as exc:
                    errors.extend(
                        ImportCellMessage(
                            str(
                                _("Row %(row)s, column %(column)s: %(error)s")
                                % {
                                    "row": first_data_line + index,
                                    "column": path,
                                    "error": message,
                                }
                            ),
                            row=first_data_line + index,
                            column=path,
                        )
                        for message in exc.messages
                    )
    return errors


def collect_skip_row_indices(
    df: pd.DataFrame,
    import_definition: Any,
    column_paths: list[str],
    *,
    first_data_line: int,
) -> tuple[list[str], set[int]]:
    """Return validation messages and 0-based dataframe indices to skip on force import."""
    model = import_definition.target.model_class() if import_definition.target_id else None
    if model is None:
        return [str(_("Target model is not set."))], set(range(len(df)))

    expected = _expected_headers(import_definition, column_paths=column_paths)
    field_types, configuration_errors = _import_field_types(import_definition)
    errors: list[str] = [*configuration_errors]
    errors.extend(
        _validate_import_field_values(
            df,
            model,
            column_paths,
            expected,
            first_data_line=first_data_line,
            field_types=field_types,
        )
    )
    errors.extend(
        validate_import_field_validators(
            df,
            import_definition,
            first_data_line=first_data_line,
        )
    )
    skip_indices: set[int] = set()
    for message in errors:
        if isinstance(message, ImportCellMessage) and message.row is not None:
            index = message.row - first_data_line
            if 0 <= index < len(df):
                skip_indices.add(index)
    return [str(message) for message in errors], skip_indices


def _field_skips_empty_import_cell(field: Any) -> bool:
    return bool(
        field is None
        or getattr(field, "auto_now", False)
        or getattr(field, "auto_now_add", False)
        or field.has_default()
    )


def _append_import_cell_errors(
    errors: list[str],
    *,
    messages: list[str],
    row: int,
    column_label: str,
    column_path: str,
) -> None:
    for message in messages:
        errors.append(
            ImportCellMessage(
                str(
                    _("Row %(row)s, column %(column)s: %(error)s")
                    % {"row": row, "column": column_label, "error": message}
                ),
                row=row,
                column=normalize_table_column(column_path),
            )
        )


def _validate_import_field_values(
    df: pd.DataFrame,
    model: type[models.Model],
    column_paths: list[str],
    expected: list[str],
    *,
    first_data_line: int,
    field_types: dict[str, ImportValueValidator],
) -> list[str]:
    fields = [
        _model_field_for_path(model, normalize_table_column(str(path))) for path in column_paths
    ]
    errors: list[str] = []
    for row_index, (_index, row) in enumerate(df.iterrows()):
        for column_index, path in enumerate(column_paths):
            field = fields[column_index]
            validator = field_types.get(normalize_table_column(str(path)))
            if field is None and validator is None:
                continue
            raw = row.iloc[column_index]
            if _cell_is_empty(raw):
                if _field_skips_empty_import_cell(field):
                    continue
                value = None
            else:
                value = raw.strip() if isinstance(raw, str) else raw
                if isinstance(value, str) and not value and field is not None and field.null:
                    value = None
            try:
                cleaned = field.clean(value, None) if field is not None else value
                if validator is not None and cleaned not in (None, ""):
                    validator(cleaned)
            except ValidationError as exc:
                header = expected[column_index] if column_index < len(expected) else str(path)
                _append_import_cell_errors(
                    errors,
                    messages=list(exc.messages),
                    row=first_data_line + row_index,
                    column_label=header,
                    column_path=str(path),
                )
    return errors


def validate_import_preview(
    df: pd.DataFrame,
    import_definition: Any,
) -> tuple[list[str], list[str], list[str], pd.DataFrame | None]:
    path_errs, col_paths = resolve_import_column_paths(import_definition, df)
    if path_errs or not col_paths:
        col_paths = effective_import_column_paths(import_definition)
        if not col_paths:
            return path_errs, [], [], None

    model = import_definition.target.model_class() if import_definition.target_id else None
    if model is None:
        return [str(_("Target model is not set."))], [], col_paths, None

    expected = _expected_headers(import_definition, column_paths=col_paths)
    if not expected:
        return [str(_("Could not resolve column headers for this import."))], [], col_paths, None

    df_norm, norm_errs, meta = normalize_import_dataframe(
        df, import_definition, col_paths, allow_partial_headers=bool(path_errs)
    )
    if norm_errs and not path_errs and not meta.get("partial_headers"):
        df_norm, norm_errs, meta = normalize_import_dataframe(
            df, import_definition, col_paths, allow_partial_headers=True
        )
    col_paths = meta.get("column_paths", col_paths)
    expected = _expected_headers(import_definition, column_paths=col_paths)
    warnings = [*meta.get("warnings", []), *_reverse_expand_warnings(col_paths)]
    if norm_errs and not meta.get("partial_headers"):
        return norm_errs, warnings, col_paths, None

    if df_norm.empty:
        return [*norm_errs, str(_("The file contains no data rows."))], warnings, col_paths, None
    field_types, configuration_errors = _import_field_types(import_definition)
    errors = [*norm_errs, *configuration_errors]
    errors.extend(
        _validate_import_field_values(
            df_norm,
            model,
            col_paths,
            expected,
            first_data_line=meta.get("first_data_line", 2),
            field_types=field_types,
        )
    )
    errors.extend(
        validate_import_field_validators(
            df_norm,
            import_definition,
            first_data_line=meta.get("first_data_line", 2),
        )
    )
    df_norm.attrs["first_data_line"] = meta.get("first_data_line", 2)
    return errors, warnings, col_paths, df_norm
