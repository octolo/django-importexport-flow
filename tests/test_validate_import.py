"""Tests for :func:`django_importexport_flow.utils.process.validate_import` and helpers."""

from __future__ import annotations

import csv
import json
from io import BytesIO, StringIO
from pathlib import Path

import pandas as pd
import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models.deletion import ProtectedError
from django.urls import reverse
from django.utils.translation import override
from openpyxl import load_workbook

from django_importexport_flow.engine.core.preview import _import_type_validators
from django_importexport_flow.models import (
    ColumnTranslation,
    Definition,
    ExportRequest,
    ImportRequest,
)
from django_importexport_flow.utils.process import (
    generate_example_file,
    import_example_download_response,
    normalize_template_headers,
    process_import,
    validate_import,
)
from tests.sample.models import Book, FieldShowcase
from tests.support import attach_import_spreadsheet, attach_tabular_export

FIXTURES = Path(__file__).resolve().parent / "fixtures"
IMPORT_BOOK_CSV = FIXTURES / "import_book.csv"


def clean_import_reference(value: str) -> str:
    return value.upper()


def validate_import_reference_prefix(value: str) -> None:
    if not value.startswith("REF-"):
        raise ValidationError("Reference must start with REF-.")


def validate_import_reference_suffix(value: str) -> None:
    if not value.endswith("-OK"):
        raise ValidationError("Reference must end with -OK.")


@pytest.fixture
def custom_process_import():
    definition = Definition.objects.create(
        direction="import",
        name="Custom import field processes",
        target=ContentType.objects.get_for_model(FieldShowcase),
    )
    attach_import_spreadsheet(
        definition,
        {
            "import_field_cleaners": {
                "char_f": ["strip", "tests.test_validate_import.clean_import_reference"],
            },
            "import_field_validators": {
                "char_f": [
                    "tests.test_validate_import.validate_import_reference_prefix",
                    "tests.test_validate_import.validate_import_reference_suffix",
                ],
            },
        },
    )
    return definition


@pytest.fixture
def prefilled_template():
    target = ContentType.objects.get_for_model(Book)
    export = Definition.objects.create(
        direction="export", name="Template source", target=target, order_by=["id"]
    )
    attach_tabular_export(export, ["id", "title"])
    definition = Definition.objects.create(
        direction="import",
        name="Prefilled import",
        target=target,
        template_export=export,
        exclude_primary_key=False,
        match_fields=["id"],
        max_relation_hops=0,
        columns_exclude=["price", "metadata", "publication_date", "recorded_at", "author"],
    )
    attach_import_spreadsheet(
        definition,
        {
            "template_columns": ["id", "title", "pages"],
            "template_hook": "not_allowed.must_not_run",
        },
    )
    return definition, export


@pytest.mark.django_db
@pytest.mark.parametrize("file_format", ["csv", "excel", "json"])
@pytest.mark.parametrize("localized", [False, True])
def test_export_prefills_native_template_with_translations(
    prefilled_template, file_format, localized
):
    definition, _export = prefilled_template
    category = definition.category_configs.get()
    if localized:
        category.configuration["template_header_mode"] = "localized"
        category.save()
    for path, label in (("id", "Identifiant"), ("title", "Titre"), ("pages", "Pages")):
        ColumnTranslation.objects.create(
            content_type=definition.target, path=path, language="fr", label=label
        )
    first = Book.objects.create(title="000123456", pages=12)
    second = Book.objects.create(title="Second", pages=20)

    with override("fr"):
        body, _, _ = generate_example_file(definition, example_format=file_format)

    values = [[first.pk, first.title, ""], [second.pk, second.title, ""]]
    if file_format == "json":
        assert json.loads(body) == [
            {"id": book.pk, "title": book.title, "pages": ""} for book in (first, second)
        ]
    else:
        if file_format == "csv":
            rows = list(csv.reader(StringIO(body.decode())))
            values = [[str(value) for value in row] for row in values]
        else:
            workbook = load_workbook(BytesIO(body))
            rows = [list(row) for row in workbook["Sheet1"].values]
            workbook.close()
            values = [[row[0], row[1], None] for row in values]
        labels = ["Identifiant", "Titre", "Pages"]
        assert rows == ([labels] if localized else [["id", "title", "pages"], labels]) + values
        with override("en"):
            normalized = normalize_template_headers(
                definition, pd.DataFrame([values[0]], columns=labels)
            )
        assert list(normalized.columns) == ["id", "title", "pages"]
    assert not ImportRequest.objects.exists()
    assert not ExportRequest.objects.exists()


@pytest.mark.django_db
def test_prefilled_contacts_can_be_modified_and_reimported(prefilled_template, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    definition, _export = prefilled_template
    book = Book.objects.create(title="Original", pages=1)
    body, _, _ = generate_example_file(definition, example_format="json")
    data = json.loads(body)
    data[0].update(title="Updated", pages=42)

    upload = SimpleUploadedFile("contacts.csv", pd.DataFrame(data).to_csv(index=False).encode())
    result = process_import(file=upload, import_definition=definition)

    assert result["success"], result["import_request"].error_trace
    book.refresh_from_db()
    assert (book.title, book.pages) == ("Updated", 42)
    assert Book.objects.count() == 1


@pytest.mark.django_db
def test_template_export_requires_filters_and_preserves_scoping(prefilled_template, admin_client):
    definition, export = prefilled_template
    export.filter_mandatory = {"get": {"name": "title"}}
    export.manager_kwargs_mandatory = {"kwargs": {"selected": "pk"}}
    export.save()
    book = Book.objects.create(title="Selected")
    Book.objects.create(title="Hidden")
    with pytest.raises(ValueError, match="Missing filter payload"):
        generate_example_file(definition, example_format="csv")
    filters = {"fr_get_name": book.title, "mg_kw_selected": str(book.pk)}
    response = import_example_download_response(
        definition, example_format="json", filter_payload=filters
    )
    assert json.loads(response.content) == [{"id": book.pk, "title": book.title, "pages": ""}]

    url = reverse(
        "admin:django_importexport_flow_importdefinition_download_example_file",
        args=[definition.pk],
    )
    missing = admin_client.post(url, {"example_format": "json"})
    assert missing.status_code == 200
    assert "fr_get_name" in missing.context["adminform"].form.errors
    assert "mg_kw_selected" in missing.context["adminform"].form.errors
    download = admin_client.post(url, {"example_format": "json", **filters})
    assert json.loads(download.content) == json.loads(response.content)


@pytest.mark.django_db
@pytest.mark.parametrize("columns", [["price"], ["id", "id"], ["tags.*[name]"]])
def test_template_export_rejects_incompatible_columns(prefilled_template, columns):
    definition, export = prefilled_template
    Book.objects.create(title="Expanded").tags.create(name="Tag")
    category = export.category_configs.get(category_key="spreadsheet")
    category.columns = columns
    category.save()
    with pytest.raises(ValueError, match="unique technical paths"):
        generate_example_file(definition, example_format="csv")


@pytest.mark.django_db
def test_template_export_validates_direction_and_protects_source(prefilled_template):
    definition, export = prefilled_template
    with pytest.raises(ProtectedError):
        export.delete()
    definition.template_export = definition
    with pytest.raises(ValidationError):
        definition.save()
    export.template_export = export
    with pytest.raises(ValidationError, match="Only imports"):
        export.save()


@pytest.mark.django_db
def test_empty_template_export_and_formula_values(prefilled_template):
    definition, _export = prefilled_template
    body, _, _ = generate_example_file(definition, example_format="json")
    assert json.loads(body) == []
    Book.objects.create(title="=DANGEROUS()")
    body, _, _ = generate_example_file(definition, example_format="csv")
    assert list(csv.reader(StringIO(body.decode())))[-1][1] == "'=DANGEROUS()"
    body, _, _ = generate_example_file(definition, example_format="json")
    assert json.loads(body)[0]["title"] == "=DANGEROUS()"


@pytest.mark.django_db
def test_json_template_keeps_exported_structured_values(prefilled_template):
    definition, export = prefilled_template
    category = definition.category_configs.get()
    category.configuration["template_columns"] = ["title", "metadata", "pages"]
    category.save()
    source = export.category_configs.get(category_key="structured_data")
    source.columns = ["title", "metadata"]
    source.save()
    metadata = {"contact": {"active": False}, "values": [0, "000123456"]}
    Book.objects.create(title="Structured", metadata=metadata)

    body, _, _ = generate_example_file(definition, example_format="json")

    assert json.loads(body) == [{"title": "Structured", "metadata": metadata, "pages": ""}]


@pytest.mark.django_db
def test_template_export_admin_requires_export_permission(
    prefilled_template, client, django_user_model
):
    from django.contrib.auth.models import Permission

    definition, _export = prefilled_template
    user = django_user_model.objects.create_user(username="import-viewer", is_staff=True)
    user.user_permissions.add(Permission.objects.get(codename="view_importdefinition"))
    client.force_login(user)
    url = reverse(
        "admin:django_importexport_flow_importdefinition_download_example_file",
        args=[definition.pk],
    )
    assert client.post(url, {"example_format": "csv"}).status_code == 403
    assert client.get(url).status_code == 403


@pytest.mark.django_db
def test_validate_import_builds_validation_dataset():
    ct = ContentType.objects.get_for_model(Book)
    definition = Definition.objects.create(
        direction="import",
        name="Books import",
        target=ct,
        filter_config={},
    )
    attach_import_spreadsheet(definition)
    with IMPORT_BOOK_CSV.open("rb") as f:
        out = validate_import(file=f, import_definition=definition, row_limit=5)

    assert out["errors"] == []
    vds = out["validation_dataset"]
    assert vds["row_count"] >= 1
    assert vds["preview_row_count"] >= 1
    assert len(vds["rows"]) == vds["preview_row_count"]
    assert vds["column_paths"]
    assert len(vds["column_labels"]) == len(vds["column_paths"])
    assert len(vds["columns"]) == len(vds["column_paths"])
    first = vds["rows"][0]
    assert "title" in first
    assert first["title"]


@pytest.mark.django_db
def test_process_import_preview_only_includes_validation_dataset():
    ct = ContentType.objects.get_for_model(Book)
    definition = Definition.objects.create(
        direction="import",
        name="Books import",
        target=ct,
        filter_config={},
    )
    attach_import_spreadsheet(definition)
    with IMPORT_BOOK_CSV.open("rb") as f:
        prev = process_import(
            file=f,
            import_definition=definition,
            preview_only=True,
            preview_row_limit=5,
        )
    assert prev["errors"] == []
    assert "validation_dataset" in prev
    assert prev["validation_dataset"]["row_count"] >= 1


@pytest.mark.django_db
def test_validate_import_accepts_dataframe():
    ct = ContentType.objects.get_for_model(Book)
    definition = Definition.objects.create(
        direction="import",
        name="Books import",
        target=ct,
        filter_config={},
    )
    attach_import_spreadsheet(definition)
    df = pd.read_csv(IMPORT_BOOK_CSV)
    out = validate_import(dataframe=df, import_definition=definition, row_limit=5)
    assert out["errors"] == []
    assert out["validation_dataset"]["preview_row_count"] >= 1


@pytest.mark.django_db
def test_validate_import_checks_model_field_validators_on_every_row():
    definition = Definition.objects.create(
        direction="import",
        name="Field showcase import",
        target=ContentType.objects.get_for_model(FieldShowcase),
    )
    attach_import_spreadsheet(definition)
    frame = pd.DataFrame({"email_f": ["valid@example.com", "not-an-email"]})

    out = validate_import(dataframe=frame, import_definition=definition)

    assert len(out["errors"]) == 1
    assert "Row 3" in out["errors"][0]
    assert "email address" in out["errors"][0].lower()


@pytest.mark.django_db
def test_validate_import_applies_configured_email_type_to_char_field():
    definition = Definition.objects.create(
        direction="import",
        name="Typed field import",
        target=ContentType.objects.get_for_model(FieldShowcase),
    )
    attach_import_spreadsheet(
        definition,
        {"import_field_types": {"char_f": "email"}},
    )
    frame = pd.DataFrame({"char_f": ["valid@example.com", "not-an-email"]})

    out = validate_import(dataframe=frame, import_definition=definition)

    assert len(out["errors"]) == 1
    assert "Row 3" in out["errors"][0]
    assert "email address" in out["errors"][0].lower()


@pytest.mark.django_db
def test_import_field_cleaners_apply_to_preview_and_persisted_values():
    definition = Definition.objects.create(
        direction="import",
        name="Cleaned book import",
        target=ContentType.objects.get_for_model(Book),
    )
    attach_import_spreadsheet(
        definition,
        {"import_field_cleaners": {"title": ["collapse_whitespace"]}},
    )
    preview = validate_import(
        dataframe=pd.DataFrame({"title": ["  Two   spaces\tinside  "], "pages": [3]}),
        import_definition=definition,
    )

    assert preview["errors"] == []
    assert preview["dataframe"]["title"].iloc[0] == "Two spaces inside"
    assert len(preview["warnings"]) == 1
    assert "Row 2, column title:" in preview["warnings"][0]

    result = process_import(
        file=SimpleUploadedFile(
            "books.csv",
            b"title,pages\n  Two   spaces inside  ,3\n",
        ),
        import_definition=definition,
        inferred_column_paths=preview["column_paths"],
    )

    assert result["success"], result["import_request"].error_trace
    assert Book.objects.get().title == "Two spaces inside"


@pytest.mark.django_db
def test_validate_import_rejects_unknown_field_cleaner():
    definition = Definition.objects.create(
        direction="import",
        name="Invalid cleaner import",
        target=ContentType.objects.get_for_model(Book),
    )
    attach_import_spreadsheet(
        definition,
        {"import_field_cleaners": {"title": ["replace_spaces"]}},
    )

    out = validate_import(
        dataframe=pd.DataFrame({"title": ["Sample"], "pages": [3]}),
        import_definition=definition,
    )

    assert any("Unsupported import field process" in error for error in out["errors"])


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("country", "raw", "expected"),
    [
        (None, "06 12 34 56 78", "+33612345678"),
        ("FR", "+44 20 7946 0018", "+442079460018"),
        ("FR", "0044 20 7946 0018", "+442079460018"),
        ("GB", "020 7946 0018", "+442079460018"),
        ("IT", "02 3661 8300", "+390236618300"),
        ("FR", "", ""),
    ],
)
def test_phone_cleaner_preview_and_import(country, raw, expected, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    definition = Definition.objects.create(
        direction="import",
        name="Phone cleanup",
        target=ContentType.objects.get_for_model(FieldShowcase),
    )
    configuration = {"import_field_cleaners": {"char_f": ["strip", "phone"]}}
    if country is not None:
        configuration["import_phone_country"] = country
    attach_import_spreadsheet(definition, configuration)
    frame = pd.DataFrame({"char_f": [raw]})

    preview = validate_import(dataframe=frame, import_definition=definition)
    assert preview["errors"] == []
    assert preview["dataframe"]["char_f"].iloc[0] == expected

    result = process_import(
        file=SimpleUploadedFile("phones.csv", frame.to_csv(index=False).encode()),
        import_definition=definition,
        inferred_column_paths=preview["column_paths"],
    )
    assert result["success"], result["import_request"].error_trace
    assert FieldShowcase.objects.get().char_f == expected


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("country", "raw", "error"),
    [
        ("FR", "123", "Row 2, column char f:"),
        ("FR", "not a phone", "Row 2, column char f:"),
        ("FR", "+33 6 12 34 56 78 ext 12", "Row 2, column char f:"),
        ("XX", "0612345678", "import_phone_country"),
    ],
)
def test_phone_cleaner_reports_invalid_values(country, raw, error):
    definition = Definition.objects.create(
        direction="import",
        name="Invalid phone cleanup",
        target=ContentType.objects.get_for_model(FieldShowcase),
    )
    attach_import_spreadsheet(
        definition,
        {
            "import_field_cleaners": {"char_f": "phone"},
            "import_field_types": {"char_f": "phone"},
            "import_phone_country": country,
        },
    )

    result = validate_import(
        dataframe=pd.DataFrame({"char_f": [raw]}),
        import_definition=definition,
    )

    assert len(result["errors"]) == 1
    assert error in result["errors"][0]
    assert not FieldShowcase.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("path", ["email_f", "char_f"])
@pytest.mark.parametrize(
    ("raw", "expected", "has_warning"),
    [
        ("monemail@domain,com", "monemail@domain.com", True),
        ("monemail@domain;com", "monemail@domain.com", True),
        ("  monemail@domain.com  ", "monemail@domain.com", True),
        ("monemail@domain.com", "monemail@domain.com", False),
        ("", "", False),
    ],
)
def test_email_cleaner_warns_and_persists_corrections(
    path, raw, expected, has_warning, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    definition = Definition.objects.create(
        direction="import",
        name="Email cleanup",
        target=ContentType.objects.get_for_model(FieldShowcase),
    )
    attach_import_spreadsheet(
        definition,
        {
            "import_field_cleaners": {path: "email"},
            "import_field_types": {path: "email"},
        },
    )
    frame = pd.DataFrame({path: [raw]})

    preview = validate_import(dataframe=frame, import_definition=definition)

    assert preview["errors"] == []
    assert bool(preview["warnings"]) == has_warning
    assert preview["dataframe"][path].iloc[0] == expected
    if has_warning:
        assert f"Row 2, column {path}:" in preview["warnings"][0]

    result = process_import(
        file=SimpleUploadedFile("emails.csv", frame.to_csv(index=False).encode()),
        import_definition=definition,
        inferred_column_paths=preview["column_paths"],
    )

    assert result["success"], result["import_request"].error_trace
    assert getattr(FieldShowcase.objects.get(), path) == expected


@pytest.mark.django_db
@pytest.mark.parametrize("path", ["email_f", "char_f"])
@pytest.mark.parametrize(
    ("raw", "expected", "has_warning"),
    [
        (
            "one@domain,com // two@domain;com",
            "one@domain.com // two@domain.com",
            True,
        ),
        ("one@domain.com;two@domain.com", "one@domain.com;two@domain.com", False),
        ("one@domain.com,two@domain.com", "one@domain.com,two@domain.com", False),
        ("not an email", "not an email", False),
    ],
)
def test_email_cleaner_keeps_multiple_addresses_invalid(path, raw, expected, has_warning):
    definition = Definition.objects.create(
        direction="import",
        name="Multiple emails",
        target=ContentType.objects.get_for_model(FieldShowcase),
    )
    attach_import_spreadsheet(
        definition,
        {
            "import_field_cleaners": {path: "email"},
            "import_field_types": {path: "email"},
        },
    )

    preview = validate_import(
        dataframe=pd.DataFrame({path: [raw]}),
        import_definition=definition,
    )

    assert preview["errors"]
    assert "Row 2" in preview["errors"][0]
    assert bool(preview["warnings"]) == has_warning
    assert preview["dataframe"][path].iloc[0] == expected
    assert not FieldShowcase.objects.exists()


@pytest.mark.django_db
def test_cleaner_failure_is_warning_without_replacing_value():
    definition = Definition.objects.create(
        direction="import",
        name="Uncleanable phone",
        target=ContentType.objects.get_for_model(FieldShowcase),
    )
    attach_import_spreadsheet(definition, {"import_field_cleaners": {"char_f": "phone"}})

    preview = validate_import(
        dataframe=pd.DataFrame({"char_f": ["not a phone"]}),
        import_definition=definition,
    )

    assert preview["errors"] == []
    assert len(preview["warnings"]) == 1
    assert "Row 2, column char_f:" in preview["warnings"][0]
    assert preview["dataframe"]["char_f"].iloc[0] == "not a phone"


@pytest.mark.django_db
def test_custom_field_processes_preview_and_persistence(custom_process_import, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    frame = pd.DataFrame({"char_f": [" ref-123-ok "]})

    preview = validate_import(dataframe=frame, import_definition=custom_process_import)

    assert preview["errors"] == []
    assert len(preview["warnings"]) == 2
    assert preview["dataframe"]["char_f"].iloc[0] == "REF-123-OK"
    assert frame["char_f"].iloc[0] == " ref-123-ok "

    result = process_import(
        file=SimpleUploadedFile("references.csv", frame.to_csv(index=False).encode()),
        import_definition=custom_process_import,
        inferred_column_paths=preview["column_paths"],
    )

    assert result["success"], result["import_request"].error_trace
    assert FieldShowcase.objects.get().char_f == "REF-123-OK"


@pytest.mark.django_db
def test_custom_validators_block_preview_and_direct_import(
    custom_process_import, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    settings.DJANGO_IMPORTEXPORT_FLOW = {
        "ALLOWED_HOOK_MODULE_PREFIXES": ["tests.test_validate_import"],
    }
    frame = pd.DataFrame({"char_f": [" bad-reference "]})

    preview = validate_import(dataframe=frame, import_definition=custom_process_import)

    assert len(preview["errors"]) == 2
    assert all("Row 2, column char_f:" in error for error in preview["errors"])
    assert len(preview["warnings"]) == 2

    result = process_import(
        file=SimpleUploadedFile("references.csv", frame.to_csv(index=False).encode()),
        import_definition=custom_process_import,
        inferred_column_paths=preview["column_paths"],
    )

    assert not result["success"]
    assert "Reference must start with REF-." in result["import_request"].error_trace
    assert not FieldShowcase.objects.exists()


@pytest.mark.django_db
def test_custom_field_processes_are_opt_in(custom_process_import):
    category = custom_process_import.category_configs.get()
    category.configuration = {}
    category.save()

    preview = validate_import(
        dataframe=pd.DataFrame({"char_f": [" bad-reference "]}),
        import_definition=custom_process_import,
    )

    assert preview["errors"] == []
    assert preview["warnings"] == []
    assert preview["dataframe"]["char_f"].iloc[0] == " bad-reference "


@pytest.mark.django_db
@pytest.mark.parametrize("option", ["import_field_cleaners", "import_field_validators"])
def test_custom_field_processes_respect_allowed_modules(custom_process_import, option, settings):
    category = custom_process_import.category_configs.get()
    category.configuration = {
        option: {"char_f": ["tests.test_validate_import.clean_import_reference"]},
    }
    category.save()
    settings.DJANGO_IMPORTEXPORT_FLOW = {
        "ALLOWED_HOOK_MODULE_PREFIXES": ["another_app"],
    }

    with pytest.raises(ValidationError, match="outside the allowed hook modules"):
        validate_import(
            dataframe=pd.DataFrame({"char_f": ["ref-123-ok"]}),
            import_definition=custom_process_import,
        )


@pytest.mark.django_db
@pytest.mark.parametrize("option", ["import_field_cleaners", "import_field_validators"])
def test_custom_field_processes_reject_non_callable_paths(custom_process_import, option):
    category = custom_process_import.category_configs.get()
    category.configuration = {
        option: {"char_f": "tests.test_validate_import.IMPORT_BOOK_CSV"},
    }
    category.save()

    with pytest.raises(TypeError, match="not callable"):
        validate_import(
            dataframe=pd.DataFrame({"char_f": ["ref-123-ok"]}),
            import_definition=custom_process_import,
        )


@pytest.mark.django_db
def test_custom_cleaner_validation_error_is_warning(custom_process_import, monkeypatch):
    def reject_cleanup(value: str) -> str:
        raise ValidationError("Cannot normalize this reference.")

    monkeypatch.setattr("tests.test_validate_import.clean_import_reference", reject_cleanup)

    preview = validate_import(
        dataframe=pd.DataFrame({"char_f": ["REF-123-OK"]}),
        import_definition=custom_process_import,
    )

    assert preview["errors"] == []
    assert len(preview["warnings"]) == 1
    assert "Cannot normalize this reference." in preview["warnings"][0]
    assert preview["dataframe"]["char_f"].iloc[0] == "REF-123-OK"


@pytest.mark.django_db
def test_custom_cleaner_rejects_non_string_result(custom_process_import, monkeypatch):
    monkeypatch.setattr("tests.test_validate_import.clean_import_reference", lambda value: None)

    with pytest.raises(TypeError, match="must return a string"):
        validate_import(
            dataframe=pd.DataFrame({"char_f": ["ref-123-ok"]}),
            import_definition=custom_process_import,
        )


@pytest.mark.django_db
@pytest.mark.parametrize(("raw", "valid"), [(" ref-123-ok ", True), (" bad-reference ", False)])
def test_configured_aliases_extend_defaults_and_work_in_imports(
    custom_process_import, settings, tmp_path, raw, valid
):
    settings.MEDIA_ROOT = tmp_path
    settings.DJANGO_IMPORTEXPORT_FLOW = {
        "CLEANER_ALIASES": {
            "reference": "tests.test_validate_import.clean_import_reference",
        },
        "VALIDATOR_ALIASES": {
            "reference": "tests.test_validate_import.validate_import_reference_prefix",
        },
        "ALLOWED_HOOK_MODULE_PREFIXES": ["tests.test_validate_import"],
    }
    category = custom_process_import.category_configs.get()
    category.configuration = {
        "import_field_cleaners": {"char_f": ["strip", "reference"]},
        "import_field_validators": {
            "char_f": [
                "slug",
                "reference",
                "tests.test_validate_import.validate_import_reference_suffix",
            ],
        },
    }
    category.save()
    frame = pd.DataFrame({"char_f": [raw]})

    preview = validate_import(dataframe=frame, import_definition=custom_process_import)
    result = process_import(
        file=SimpleUploadedFile("references.csv", frame.to_csv(index=False).encode()),
        import_definition=custom_process_import,
        inferred_column_paths=preview["column_paths"],
    )

    assert bool(preview["errors"]) is not valid
    assert len(preview["warnings"]) == 2
    assert result["success"] is valid
    if valid:
        assert FieldShowcase.objects.get().char_f == "REF-123-OK"
    else:
        assert not FieldShowcase.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("cleaner_alias", ["email", "phone"])
def test_configured_aliases_can_override_builtins(custom_process_import, cleaner_alias, settings):
    settings.DJANGO_IMPORTEXPORT_FLOW = {
        "CLEANER_ALIASES": {
            cleaner_alias: "tests.test_validate_import.clean_import_reference",
        },
        "VALIDATOR_ALIASES": {
            "email": "tests.test_validate_import.validate_import_reference_prefix",
        },
    }
    category = custom_process_import.category_configs.get()
    category.configuration = {
        "import_field_cleaners": {"char_f": cleaner_alias},
        "import_field_validators": {"char_f": "email"},
        "import_phone_country": "XX",
    }
    category.save()

    preview = validate_import(
        dataframe=pd.DataFrame({"char_f": ["ref-123-ok"]}),
        import_definition=custom_process_import,
    )

    assert preview["errors"] == []
    assert len(preview["warnings"]) == 1
    assert preview["dataframe"]["char_f"].iloc[0] == "REF-123-OK"


@pytest.mark.django_db
def test_alias_declaration_does_not_activate_or_load_processes(custom_process_import, settings):
    settings.DJANGO_IMPORTEXPORT_FLOW = {
        "CLEANER_ALIASES": {"unused": "missing.module.cleaner"},
        "VALIDATOR_ALIASES": {"unused": "missing.module.validator"},
    }
    category = custom_process_import.category_configs.get()
    category.configuration = {
        "import_field_cleaners": {"char_f": "strip"},
        "import_field_validators": {"char_f": "slug"},
    }
    category.save()

    preview = validate_import(
        dataframe=pd.DataFrame({"char_f": ["ref-123-ok"]}),
        import_definition=custom_process_import,
    )

    assert preview["errors"] == []
    assert preview["warnings"] == []
    assert preview["dataframe"]["char_f"].iloc[0] == "ref-123-ok"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("option", "setting_name"),
    [
        ("import_field_cleaners", "CLEANER_ALIASES"),
        ("import_field_validators", "VALIDATOR_ALIASES"),
        ("import_field_types", "VALIDATOR_ALIASES"),
    ],
)
def test_aliases_do_not_bypass_allowed_modules(
    custom_process_import, settings, option, setting_name
):
    settings.DJANGO_IMPORTEXPORT_FLOW = {
        setting_name: {
            "reference": "tests.test_validate_import.clean_import_reference",
        },
        "ALLOWED_HOOK_MODULE_PREFIXES": ["another_app"],
    }
    category = custom_process_import.category_configs.get()
    category.configuration = {option: {"char_f": "reference"}}
    category.save()

    with pytest.raises(ValidationError, match="outside the allowed hook modules"):
        validate_import(
            dataframe=pd.DataFrame({"char_f": ["ref-123-ok"]}),
            import_definition=custom_process_import,
        )


@pytest.mark.django_db
def test_validator_aliases_also_apply_to_field_types(custom_process_import, settings):
    settings.DJANGO_IMPORTEXPORT_FLOW = {
        "VALIDATOR_ALIASES": {
            "reference": "tests.test_validate_import.validate_import_reference_prefix",
        },
    }
    category = custom_process_import.category_configs.get()
    category.configuration = {"import_field_types": {"char_f": "reference"}}
    category.save()

    preview = validate_import(
        dataframe=pd.DataFrame({"char_f": ["bad-reference"]}),
        import_definition=custom_process_import,
    )

    assert len(preview["errors"]) == 1
    assert "Reference must start with REF-." in preview["errors"][0]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("aliases", "message"),
    [
        ([], "must be an object"),
        ({"reference": 123}, "dotted callable paths"),
        ({"reference": ""}, "dotted callable paths"),
        ({"": "myapp.clean_reference"}, "dotted callable paths"),
        (
            {
                "reference": "myapp.clean_reference",
                "REFERENCE": "myapp.other_cleaner",
            },
            "Duplicate alias",
        ),
    ],
)
def test_invalid_alias_settings_are_explicit_errors(
    custom_process_import, settings, aliases, message
):
    settings.DJANGO_IMPORTEXPORT_FLOW = {"CLEANER_ALIASES": aliases}

    with pytest.raises(ValidationError, match=message):
        validate_import(
            dataframe=pd.DataFrame({"char_f": ["ref-123-ok"]}),
            import_definition=custom_process_import,
        )


@pytest.mark.parametrize(
    ("field_type", "valid_value", "invalid_value"),
    [
        ("email", "ada@example.com", "not-an-email"),
        ("url", "https://example.com", "not a url"),
        ("slug", "a-valid-slug", "not a slug"),
        ("int", "42", "4.2"),
        ("integer", "42", "4.2"),
        ("positive_integer", "0", "-1"),
        ("decimal", "42.50", "not-a-number"),
        ("positive_decimal", "0.50", "-0.50"),
        ("float", "42.5", "not-a-number"),
        ("positive_float", "0.5", "-0.5"),
        ("percentage", "100", "100.1"),
        ("port", "443", "65536"),
        ("bool", "yes", "maybe"),
        ("boolean", "yes", "maybe"),
        ("date", "2026-12-14", "not-a-date"),
        ("datetime", "2026-12-14T10:00:00", "not-a-date"),
        ("time", "10:00:00", "not-a-time"),
        ("uuid", "123e4567-e89b-12d3-a456-426614174000", "not-a-uuid"),
        ("ip", "192.0.2.1", "not-an-ip"),
        ("ip_address", "192.0.2.1", "not-an-ip"),
        ("ipv4", "192.0.2.1", "2001:db8::1"),
        ("ipv6", "2001:db8::1", "192.0.2.1"),
        ("json", '{"value": 1}', "{"),
        ("phone", "+1 (415) 555-2671", "not-a-phone"),
    ],
)
def test_common_import_field_type_overrides(field_type, valid_value, invalid_value):
    validator = _import_type_validators()[field_type]

    validator(valid_value)
    with pytest.raises(ValidationError):
        validator(invalid_value)


@pytest.mark.django_db
def test_generate_example_file_csv_json_excel():
    ct = ContentType.objects.get_for_model(Book)
    definition = Definition.objects.create(
        direction="import",
        name="Ex",
        target=ct,
        filter_config={},
    )
    attach_import_spreadsheet(definition)
    for fmt in ("csv", "json", "excel"):
        body, ct_hdr, ext = generate_example_file(definition, example_format=fmt)
        assert body
        assert ext in (".csv", ".json", ".xlsx")
        assert ct_hdr


@pytest.mark.django_db
@pytest.mark.parametrize("file_format", ["csv", "excel"])
@pytest.mark.parametrize("localized", [False, True])
def test_configured_template_localizes_download(file_format, localized):
    """Retain the technical row unless the definition opts into localized headers."""
    definition = Definition.objects.create(
        direction="import",
        name="Books import",
        target=ContentType.objects.get_for_model(Book),
    )
    category = attach_import_spreadsheet(definition)
    category.configuration = {
        "template_columns": ["holder", "quantity"],
        "template_labels": ["Titulaire", "Quantité"],
        "template_labels_by_language": {"en": ["Holder", "Quantity"]},
        "template_filename": {"en": "Register template"},
    }
    if localized:
        category.configuration["template_header_mode"] = "localized"
    category.save()

    with override("en-gb"):
        response = import_example_download_response(definition, example_format=file_format)

    if file_format == "csv":
        rows = list(csv.reader(StringIO(response.content.decode())))
        extension = "csv"
    else:
        workbook = load_workbook(BytesIO(response.content))
        rows = [list(row) for row in workbook["Sheet1"].values]
        workbook.close()
        extension = "xlsx"
    expected = [["Holder", "Quantity"]]
    if not localized:
        expected.insert(0, ["holder", "quantity"])
    assert rows[:-1] == expected
    assert all(not cell for cell in rows[-1])
    assert (
        response["Content-Disposition"] == f'attachment; filename="Register_template.{extension}"'
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "headers",
    [
        ["Quantity", "quantity"],
        ["Quantity", "Quantity.1"],
    ],
)
def test_normalize_template_headers_rejects_duplicate_keys(headers):
    """Reject both mixed aliases and duplicate headers suffixed by pandas."""
    definition = Definition.objects.create(direction="import", name="Example")
    category = attach_import_spreadsheet(definition)
    category.configuration = {
        "template_columns": ["quantity"],
        "template_labels": ["Quantity"],
    }
    category.save()

    with pytest.raises(ValueError, match="[Dd]uplicate|Multiple headers"):
        normalize_template_headers(definition, pd.DataFrame([[1, 2]], columns=headers))


@pytest.mark.django_db
def test_localized_template_rejects_ambiguous_aliases_across_languages():
    """Reject an alias shared by different keys even across languages."""
    definition = Definition.objects.create(direction="import", name="Example")
    category = attach_import_spreadsheet(definition)
    category.configuration = {
        "template_header_mode": "localized",
        "template_columns": ["holder", "quantity"],
        "template_labels": ["Titulaire", "Quantité"],
        "template_labels_by_language": {"en": ["Holder", "Titulaire"]},
    }
    category.save()

    with pytest.raises(ValueError, match="ambiguous template header"):
        generate_example_file(definition, example_format="csv")


@pytest.mark.django_db
def test_configured_template_rejects_misaligned_labels():
    definition = Definition.objects.create(direction="import", name="Example")
    category = attach_import_spreadsheet(definition)
    category.configuration = {
        "template_columns": ["holder", "quantity"],
        "template_labels": ["Holder"],
    }
    category.save()

    with pytest.raises(ValueError, match="one string per template column"):
        generate_example_file(definition, example_format="csv")


@pytest.mark.django_db
@pytest.mark.parametrize("language,label", [("fr", "Titulaire"), ("en-gb", "Holder")])
def test_configured_template_uses_column_translation_and_accepts_other_languages(language, label):
    """Use the catalog for processor keys as well as real model fields."""
    target = ContentType.objects.get_for_model(Book)
    definition = Definition.objects.create(direction="import", name="Catalog", target=target)
    attach_import_spreadsheet(
        definition, {"template_columns": ["holder"], "template_header_mode": "localized"}
    )
    for code, text in (("fr", "Titulaire"), ("en", "Holder")):
        ColumnTranslation.objects.create(
            content_type=target, path="holder", language=code, label=text
        )

    with override(language):
        body, _, _ = generate_example_file(definition, example_format="csv")
        normalized = normalize_template_headers(definition, pd.DataFrame([{"Titulaire": "Ada"}]))

    assert list(csv.reader(StringIO(body.decode()))) == [[label], [""]]
    assert normalized.to_dict("records") == [{"holder": "Ada"}]


@pytest.mark.django_db
def test_validate_import_empty_rows_when_errors():
    ct = ContentType.objects.get_for_model(Book)
    definition = Definition.objects.create(
        direction="import",
        name="Bad target",
        target=ct,
        columns_exclude=[
            "title",
            "pages",
            "price",
            "publication_date",
            "recorded_at",
            "author.name",
            "metadata",
        ],
        filter_config={},
    )
    attach_import_spreadsheet(definition)
    with IMPORT_BOOK_CSV.open("rb") as f:
        out = validate_import(file=f, import_definition=definition)

    assert out["errors"]
    assert out["validation_dataset"]["rows"] == []
    assert out["dataframe"] is None
