"""Dynamic column-header catalog."""

from __future__ import annotations

import pandas as pd
import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import translation

from django_importexport_flow.engine import ExportTableEngine
from django_importexport_flow.engine.core.paths import default_importable_column_paths
from django_importexport_flow.engine.core.preview import validate_import_preview
from django_importexport_flow.models import (
    ColumnTranslation,
    Definition,
)
from django_importexport_flow.utils.helpers import resolve_column_header
from django_importexport_flow.utils.process import process_import, validate_import
from tests.sample.models import Author, Book
from tests.support import attach_import_spreadsheet, attach_tabular_export


def _label(model, path: str, language: str, label: str) -> None:
    ColumnTranslation.objects.create(
        content_type=ContentType.objects.get_for_model(model),
        path=path,
        language=language,
        label=label,
    )


@pytest.mark.django_db
def test_catalog_uses_active_language():
    _label(Book, "title", "fr", "Titre")
    _label(Book, "title", "en", "Title")
    with translation.override("fr"):
        assert resolve_column_header(Book, "title") == "Titre"
    with translation.override("en"):
        assert resolve_column_header(Book, "title") == "Title"


@pytest.mark.django_db
def test_configuration_override_takes_priority_over_translation():
    _label(Book, "title", "fr", "Titre")
    with translation.override("fr"):
        assert (
            resolve_column_header(
                Book,
                "title",
                configuration={"title_label": "Titre personnalisé"},
            )
            == "Titre personnalisé"
        )


@pytest.mark.django_db
def test_catalog_falls_back_to_default_language():
    _label(Book, "title", "en", "Title")
    with translation.override("de"):
        assert resolve_column_header(Book, "title") == "Title"


@pytest.mark.django_db
def test_related_path_uses_the_model_that_owns_the_field():
    _label(Author, "name", "fr", "Nom")
    with translation.override("fr"):
        assert resolve_column_header(Book, "author.name") == "Nom"


@pytest.mark.django_db
def test_slot_header_reuses_one_catalog_row():
    _label(Book, "tags.name", "fr", "Étiquette")
    with translation.override("fr"):
        assert resolve_column_header(Book, "tags.0.name") == "Étiquette 1"
        assert resolve_column_header(Book, "tags.1.name") == "Étiquette 2"


@pytest.mark.django_db
def test_export_headers_follow_the_catalog():
    _label(Book, "title", "fr", "Titre")
    ct = ContentType.objects.get_for_model(Book)
    definition = Definition.objects.create(
        direction="export", name="FR books", target=ct, manager="objects"
    )
    attach_tabular_export(export=definition, columns=["title"], configuration={})
    Book.objects.create(title="Guide", pages=1)
    with translation.override("fr"):
        assert ExportTableEngine(definition).get_headers() == ["Titre"]


@pytest.mark.django_db
def test_import_accepts_a_header_from_another_language():
    _label(Book, "title", "fr", "Titre")
    ct = ContentType.objects.get_for_model(Book)
    paths = default_importable_column_paths(Book)
    definition = Definition.objects.create(
        direction="import",
        name="FR import",
        target=ct,
        columns_exclude=[path for path in paths if path != "title"],
        filter_config={},
    )
    frame = pd.DataFrame([{"Titre": "Guide"}])
    with translation.override("en"):
        errors, _warnings, resolved, _df = validate_import_preview(frame, definition)
    assert errors == []
    assert resolved == ["title"]


@pytest.fixture
def fuzzy_import_definition():
    paths = default_importable_column_paths(Book)
    definition = Definition.objects.create(
        direction="import",
        name="Approximate headers",
        target=ContentType.objects.get_for_model(Book),
        columns_exclude=[path for path in paths if path not in {"title", "pages"}],
    )
    attach_import_spreadsheet(definition, {"import_header_similarity_threshold": 90})
    return definition


@pytest.mark.django_db
def test_fuzzy_headers_warn_and_preserve_column_values(fuzzy_import_definition, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    frame = pd.DataFrame({"pages": [7], "tittle": ["A book"]})

    preview = validate_import(dataframe=frame, import_definition=fuzzy_import_definition)

    assert preview["errors"] == []
    assert preview["column_paths"] == ["pages", "title"]
    assert preview["dataframe"].to_dict("records") == [
        {"pages": 7, "title": "A book"},
    ]
    assert list(frame.columns) == ["pages", "tittle"]
    assert len(preview["warnings"]) == 1
    assert "tittle" in preview["warnings"][0]
    assert "title" in preview["warnings"][0]
    assert "90.91%" in preview["warnings"][0]

    result = process_import(
        file=SimpleUploadedFile("books.csv", frame.to_csv(index=False).encode()),
        import_definition=fuzzy_import_definition,
        inferred_column_paths=preview["column_paths"],
    )

    assert result["success"], result["import_request"].error_trace
    book = Book.objects.get()
    assert (book.title, book.pages) == ("A book", 7)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("threshold", "header", "accepted", "warning"),
    [
        (90, "tittle", True, True),
        (91, "tittle", False, False),
        (100, "title", True, False),
        (100, "Book title", True, False),
        (90, "unrelated column", False, False),
    ],
)
def test_header_similarity_threshold_is_enforced(
    fuzzy_import_definition, threshold, header, accepted, warning
):
    category = fuzzy_import_definition.category_configs.get()
    category.configuration["import_header_similarity_threshold"] = threshold
    category.save()

    result = validate_import(
        dataframe=pd.DataFrame({header: ["A book"]}),
        import_definition=fuzzy_import_definition,
    )

    assert (not result["errors"]) is accepted
    assert bool(result["warnings"]) is warning


@pytest.mark.django_db
def test_approximate_headers_are_opt_in(fuzzy_import_definition):
    category = fuzzy_import_definition.category_configs.get()
    category.configuration = {}
    category.save()

    result = validate_import(
        dataframe=pd.DataFrame({"tittle": ["A book"]}),
        import_definition=fuzzy_import_definition,
    )

    assert result["errors"]
    assert result["warnings"] == []


@pytest.mark.django_db
def test_fuzzy_headers_use_translations(fuzzy_import_definition):
    _label(Book, "title", "fr", "Intitule du livre")

    with translation.override("en"):
        result = validate_import(
            dataframe=pd.DataFrame({"Intitule du livr": ["A book"]}),
            import_definition=fuzzy_import_definition,
        )

    assert result["errors"] == []
    assert result["column_paths"] == ["title"]
    assert len(result["warnings"]) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("active_language", ["en", "fr", "de"])
def test_fuzzy_headers_accept_mixed_languages(fuzzy_import_definition, active_language):
    _label(Book, "title", "fr", "Intitule du livre")
    _label(Book, "title", "de", "Buchtitel")
    _label(Book, "pages", "en", "Number of pages")

    with translation.override(active_language):
        result = validate_import(
            dataframe=pd.DataFrame({"Intitule du livr": ["A book"], "Number of page": [7]}),
            import_definition=fuzzy_import_definition,
        )

    assert result["errors"] == []
    assert result["column_paths"] == ["title", "pages"]
    assert len(result["warnings"]) == 2


@pytest.mark.django_db
def test_exact_foreign_translation_does_not_warn(fuzzy_import_definition):
    _label(Book, "title", "fr", "Intitule du livre")

    with translation.override("de"):
        result = validate_import(
            dataframe=pd.DataFrame({"Intitule du livre": ["A book"]}),
            import_definition=fuzzy_import_definition,
        )

    assert result["errors"] == []
    assert result["column_paths"] == ["title"]
    assert result["warnings"] == []


@pytest.mark.django_db
def test_fuzzy_header_and_cleaner_warnings_keep_source_row_numbers(
    fuzzy_import_definition,
):
    category = fuzzy_import_definition.category_configs.get()
    category.configuration["import_field_cleaners"] = {
        "title": "collapse_whitespace",
    }
    category.save()

    result = validate_import(
        dataframe=pd.DataFrame(
            {
                "tittle": ["Book title", "  A   book  "],
                "pages": ["Nb. of pages", "7"],
            }
        ),
        import_definition=fuzzy_import_definition,
    )

    assert result["errors"] == []
    assert result["dataframe"]["title"].tolist() == ["A book"]
    assert len(result["warnings"]) == 2
    assert "similarity" in result["warnings"][0]
    assert "Row 3, column title:" in result["warnings"][1]


@pytest.mark.django_db
def test_technical_header_wins_over_a_translated_alias(fuzzy_import_definition):
    _label(Book, "pages", "fr", "title")

    result = validate_import(
        dataframe=pd.DataFrame({"title": ["A book"]}),
        import_definition=fuzzy_import_definition,
    )

    assert result["errors"] == []
    assert result["column_paths"] == ["title"]
    assert result["warnings"] == []


@pytest.mark.django_db
def test_fuzzy_headers_reject_equal_best_candidates(fuzzy_import_definition):
    _label(Book, "title", "en", "Phone A")
    _label(Book, "pages", "en", "Phone B")
    category = fuzzy_import_definition.category_configs.get()
    category.configuration["import_header_similarity_threshold"] = 80
    category.save()

    result = validate_import(
        dataframe=pd.DataFrame({"Phone C": ["A book"]}),
        import_definition=fuzzy_import_definition,
    )

    assert result["errors"]
    assert "ambiguous" in result["errors"][0]


@pytest.mark.django_db
def test_fuzzy_headers_do_not_reassign_duplicate_targets(fuzzy_import_definition):
    result = validate_import(
        dataframe=pd.DataFrame({"title": ["First"], "tittle": ["Second"]}),
        import_definition=fuzzy_import_definition,
    )

    assert result["errors"]
    assert "Multiple headers" in result["errors"][0]


@pytest.mark.django_db
@pytest.mark.parametrize("threshold", [None, 90])
@pytest.mark.parametrize("ignore_unknown", [False, True])
def test_header_errors_do_not_hide_cell_validation(
    fuzzy_import_definition, threshold, ignore_unknown
):
    category = fuzzy_import_definition.category_configs.get()
    category.configuration.update(
        {
            "import_header_similarity_threshold": threshold,
            "import_ignore_unknown_headers": ignore_unknown,
            "import_field_cleaners": {"title": ["strip"]},
        }
    )
    category.save()
    result = validate_import(
        dataframe=pd.DataFrame(
            {
                "Commentaire": ["Notes", "A comment"],
                "title": ["Book title", "  A book  "],
                "pages": ["Nb. of pages", "not-a-number"],
            }
        ),
        import_definition=fuzzy_import_definition,
    )
    assert any("Row 3," in error for error in result["errors"])
    assert not any("Row 2," in error for error in result["errors"])
    assert any("Row 3, column title:" in warning for warning in result["warnings"])
    assert result["dataframe"]["title"].tolist() == ["A book"]
    assert result["column_paths"] == ["title", "pages"]
    assert any("Commentaire" in error for error in result["errors"]) is not ignore_unknown
    if ignore_unknown:
        assert any("Ignored unknown" in warning for warning in result["warnings"])


@pytest.mark.django_db
def test_duplicate_headers_skip_both_columns_but_validate_other_fields(fuzzy_import_definition):
    category = fuzzy_import_definition.category_configs.get()
    category.configuration["import_ignore_unknown_headers"] = True
    category.save()
    result = validate_import(
        dataframe=pd.DataFrame(
            {
                "title": ["First"],
                "tittle": ["Second"],
                "pages": ["invalid"],
            }
        ),
        import_definition=fuzzy_import_definition,
    )
    assert any("Multiple headers" in error for error in result["errors"])
    assert any("Row 2," in error for error in result["errors"])
    assert result["column_paths"] == ["pages"]
    assert "title" not in result["dataframe"].columns


@pytest.mark.django_db
def test_ignoring_unknown_headers_does_not_ignore_ambiguity(fuzzy_import_definition):
    _label(Book, "title", "fr", "Shared label")
    _label(Book, "pages", "fr", "Shared label")
    category = fuzzy_import_definition.category_configs.get()
    category.configuration["import_ignore_unknown_headers"] = True
    category.save()
    result = validate_import(
        dataframe=pd.DataFrame({"Shared label": ["A value"]}),
        import_definition=fuzzy_import_definition,
    )
    assert any("ambiguous" in error for error in result["errors"])
    assert result["dataframe"] is None


@pytest.mark.django_db
@pytest.mark.parametrize("threshold", [None, 90])
def test_comment_columns_can_be_ignored_during_import(
    fuzzy_import_definition, settings, tmp_path, threshold
):
    settings.MEDIA_ROOT = tmp_path
    category = fuzzy_import_definition.category_configs.get()
    category.configuration.update(
        {
            "import_header_similarity_threshold": threshold,
            "import_ignore_unknown_headers": True,
        }
    )
    category.save()
    raw = b"Commentaire,title,pages\nNot imported,A book,7\n"
    preview = validate_import(
        file=SimpleUploadedFile("books.csv", raw),
        import_definition=fuzzy_import_definition,
    )
    assert preview["errors"] == []
    assert any("Ignored unknown" in warning for warning in preview["warnings"])
    assert preview["column_paths"] == ["title", "pages"]
    result = process_import(
        file=SimpleUploadedFile("books.csv", raw),
        import_definition=fuzzy_import_definition,
    )
    assert result["success"] is True
    assert Book.objects.get(title="A book").pages == 7


@pytest.mark.django_db
def test_ignored_headers_without_any_known_columns_cannot_import(fuzzy_import_definition):
    category = fuzzy_import_definition.category_configs.get()
    category.configuration["import_ignore_unknown_headers"] = True
    category.save()
    result = validate_import(
        dataframe=pd.DataFrame({"Commentaire": ["Nothing to import"]}),
        import_definition=fuzzy_import_definition,
    )
    assert result["errors"]
    assert result["dataframe"] is None
    assert any("Ignored unknown" in warning for warning in result["warnings"])


@pytest.mark.django_db
@pytest.mark.parametrize("value", ["true", 1, None])
def test_ignore_unknown_headers_requires_a_boolean(fuzzy_import_definition, value):
    category = fuzzy_import_definition.category_configs.get()
    category.configuration["import_ignore_unknown_headers"] = value
    category.save()
    with pytest.raises(ValidationError, match="import_ignore_unknown_headers"):
        validate_import(
            dataframe=pd.DataFrame({"title": ["A book"]}),
            import_definition=fuzzy_import_definition,
        )


@pytest.mark.django_db
@pytest.mark.parametrize("threshold", [0, 101, False, "90"])
def test_invalid_header_similarity_threshold_is_rejected(fuzzy_import_definition, threshold):
    category = fuzzy_import_definition.category_configs.get()
    category.configuration["import_header_similarity_threshold"] = threshold
    category.save()

    with pytest.raises(ValidationError, match="import_header_similarity_threshold"):
        validate_import(
            dataframe=pd.DataFrame({"title": ["A book"]}),
            import_definition=fuzzy_import_definition,
        )


@pytest.mark.django_db
def test_configured_header_aliases_match_without_similarity(
    fuzzy_import_definition, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    category = fuzzy_import_definition.category_configs.get()
    category.configuration = {
        "import_header_aliases": {
            "title": ["titre ouvrage", "book_title", "Intitulé"],
        }
    }
    category.save()

    preview = validate_import(
        dataframe=pd.DataFrame({"pages": [4], "Titre Ouvrage": ["Alias book"]}),
        import_definition=fuzzy_import_definition,
    )
    assert preview["errors"] == []
    assert preview["warnings"] == []
    assert preview["column_paths"] == ["pages", "title"]
    assert preview["dataframe"].to_dict("records") == [{"pages": 4, "title": "Alias book"}]

    result = process_import(
        file=SimpleUploadedFile(
            "books.csv",
            b"pages,book_title\n5,Technical alias\n",
        ),
        import_definition=fuzzy_import_definition,
    )
    assert result["success"], result["import_request"].error_trace
    assert Book.objects.get(title="Technical alias").pages == 5


@pytest.mark.django_db
def test_configured_header_aliases_detect_ambiguity(fuzzy_import_definition):
    category = fuzzy_import_definition.category_configs.get()
    category.configuration = {
        "import_header_aliases": {
            "title": ["shared alias"],
            "pages": ["shared alias"],
        }
    }
    category.save()
    result = validate_import(
        dataframe=pd.DataFrame({"shared alias": ["A value"]}),
        import_definition=fuzzy_import_definition,
    )
    assert any("ambiguous" in error.lower() for error in result["errors"])
    assert result["dataframe"] is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("value", "match"),
    [
        ("title", "must be an object"),
        ({"": ["label"]}, "non-empty field paths"),
        ({"title": []}, "non-empty string or list"),
        ({"title": [""]}, "non-empty strings"),
        ({"missing": ["label"]}, "Unknown import field path"),
    ],
)
def test_configured_header_aliases_require_valid_shape(fuzzy_import_definition, value, match):
    category = fuzzy_import_definition.category_configs.get()
    category.configuration = {"import_header_aliases": value}
    category.save()
    with pytest.raises(ValidationError, match=match):
        validate_import(
            dataframe=pd.DataFrame({"title": ["A book"]}),
            import_definition=fuzzy_import_definition,
        )
