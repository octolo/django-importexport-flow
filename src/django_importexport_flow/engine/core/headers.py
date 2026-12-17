"""Resolve opt-in approximate import headers without guessing ambiguous fields."""

from __future__ import annotations

from difflib import SequenceMatcher
from math import isclose
from typing import Any

from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _

from ...utils.helpers import normalize_table_column
from ...utils.translations import catalogs_for_paths, import_header_aliases


def spreadsheet_configuration(definition: Any) -> dict[str, Any]:
    categories = getattr(definition, "category_configs", None)
    if categories is None:
        return {}
    category = next(
        (item for item in categories.all() if getattr(item, "category_key", None) == "spreadsheet"),
        None,
    )
    configuration = getattr(category, "configuration", None)
    return configuration if isinstance(configuration, dict) else {}


def header_similarity_threshold(definition: Any) -> float | None:
    threshold = spreadsheet_configuration(definition).get("import_header_similarity_threshold")
    if threshold is None:
        return None
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not 0 < threshold <= 100
    ):
        raise ValidationError(
            _("import_header_similarity_threshold must be a number above 0 and at most 100.")
        )
    return float(threshold)


def ignore_unknown_import_headers(definition: Any) -> bool:
    value = spreadsheet_configuration(definition).get("import_ignore_unknown_headers", False)
    if not isinstance(value, bool):
        raise ValidationError(_("import_ignore_unknown_headers must be a boolean."))
    return value


def configured_import_header_aliases(
    definition: Any,
    *,
    allowed_paths: list[str] | None = None,
) -> dict[str, list[str]]:
    """Parse ``import_header_aliases`` from the spreadsheet category configuration.

    Args:
        definition: Import definition owning the spreadsheet category config.
        allowed_paths: When set, reject alias keys outside this path list.

    Returns:
        Map of technical path to configured synonym headers (order preserved).

    Raises:
        ValidationError: If the JSON shape is invalid or a path is not allowed.
    """
    raw = spreadsheet_configuration(definition).get("import_header_aliases")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValidationError(_("import_header_aliases must be an object."))

    allowed = set(allowed_paths) if allowed_paths is not None else None
    aliases: dict[str, list[str]] = {}
    for path, configured in raw.items():
        if not isinstance(path, str) or not path.strip():
            raise ValidationError(_("import_header_aliases keys must be non-empty field paths."))
        normalized_path = normalize_table_column(path)
        if allowed is not None and normalized_path not in allowed:
            raise ValidationError(
                _("Unknown import field path in import_header_aliases: %(path)s.") % {"path": path}
            )
        values = [configured] if isinstance(configured, str) else configured
        if not isinstance(values, list) or not values:
            raise ValidationError(
                _(
                    "import_header_aliases values must be a non-empty string or list of strings "
                    "for %(path)s."
                )
                % {"path": path}
            )
        labels: list[str] = []
        for value in values:
            if not isinstance(value, str) or not value.strip():
                raise ValidationError(
                    _("import_header_aliases values must be non-empty strings for %(path)s.")
                    % {"path": path}
                )
            label = value.strip()
            if label not in labels:
                labels.append(label)
        aliases[normalized_path] = labels
    return aliases


def _header_key(value: str) -> str:
    return " ".join(value.casefold().split())


def _match_header(
    header: str,
    aliases: dict[str, set[str]],
    threshold: float,
) -> tuple[str | None, float | None, bool]:
    technical = normalize_table_column(header)
    if technical in aliases:
        return technical, None, False
    header_key = _header_key(header)
    exact = [
        path
        for path, labels in aliases.items()
        if header in labels or any(_header_key(label) == header_key for label in labels)
    ]
    if exact:
        return (exact[0], None, False) if len(exact) == 1 else (None, None, True)

    scores = {
        path: max(
            SequenceMatcher(None, header_key, _header_key(label), autojunk=False).ratio() * 100
            for label in labels
        )
        for path, labels in aliases.items()
    }
    best = max(scores.values(), default=0)
    candidates = [path for path, score in scores.items() if isclose(score, best)]
    if best < threshold:
        return None, None, False
    if len(candidates) != 1:
        return None, None, True
    return candidates[0], best, False


def match_import_header_columns(
    model: type[models.Model],
    headers: list[str],
    column_paths: list[str],
    threshold: float,
    *,
    ignore_unknown_headers: bool = False,
    configuration: dict[str, Any] | None = None,
) -> tuple[list[str], dict[int, str], list[str]]:
    """Match headers exactly first, then by a unique best similarity score.

    Args:
        model: Model owning the import fields.
        headers: Headers in file order.
        column_paths: Allowed technical paths.
        threshold: Minimum similarity percentage, inclusive.
        ignore_unknown_headers: Warn and skip unknown headers, but not ambiguities.
        configuration: Spreadsheet category configuration (for ``import_header_aliases``).

    Returns:
        Errors, unambiguous column indexes mapped to paths, and warnings.
        All columns targeting a duplicated path are excluded from the mapping.
    """
    catalogs = catalogs_for_paths(model, column_paths)
    aliases = {
        path: import_header_aliases(model, path, catalogs=catalogs, configuration=configuration)
        for path in column_paths
    }
    matched: dict[int, str] = {}
    duplicates: set[str] = set()
    errors: list[str] = []
    warnings: list[str] = []
    for index, raw_header in enumerate(headers):
        header = raw_header.strip()
        path, score, ambiguous = _match_header(header, aliases, threshold)
        if path is None:
            if ignore_unknown_headers and not ambiguous:
                warnings.append(
                    _("Ignored unknown import header: %(header)s.") % {"header": raw_header}
                )
                continue
            errors.append(
                _("Unknown or ambiguous import header: %(header)s.") % {"header": raw_header}
            )
            continue
        if path in matched.values():
            errors.append(_("Multiple headers map to import field %(path)s.") % {"path": path})
            duplicates.add(path)
            continue
        matched[index] = path
        if score is not None:
            warnings.append(
                _(
                    "Header %(header)s matched %(path)s by similarity "
                    "(%(score).2f%%; minimum %(threshold).2f%%)."
                )
                % {
                    "header": raw_header,
                    "path": path,
                    "score": score,
                    "threshold": threshold,
                }
            )
    return (
        errors,
        {index: path for index, path in matched.items() if path not in duplicates},
        warnings,
    )


def match_import_headers(
    model: type[models.Model],
    headers: list[str],
    column_paths: list[str],
    threshold: float,
    *,
    ignore_unknown_headers: bool = False,
    configuration: dict[str, Any] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Return header errors, unambiguous paths in file order, and warnings."""
    errors, columns, warnings = match_import_header_columns(
        model,
        headers,
        column_paths,
        threshold,
        ignore_unknown_headers=ignore_unknown_headers,
        configuration=configuration,
    )
    return errors, list(columns.values()), warnings
