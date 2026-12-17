# Import data (admin wizard)

On an import **`Definition`** change page, **Import data** opens a wizard:

1. **Upload** — choose a **CSV** or **Excel (.xlsx)** file whose **headers** match the example for this definition (technical field paths or the same human-readable labels as in the example). **Tabular JSON upload is not supported** (JSON remains available for *example template* download and for **definition** import/export). Fill **filter** fields (`fr_get_*`, `fr_kw_*`) the same way as **Process export** on exports.
   The django-boosted form offers **Save** and **Preview**:
   - **Preview** validates, stores the upload in a pending `ImportRequest`, and
     redirects to a dedicated django-boosted **admin list view**, including when
     the file has validation errors. This **Preview** subview belongs to the
     `ImportRequest` and is also accessible from its admin change page.
     No data is imported at this stage.
     The native read-only result list displays recognized, cleaned columns,
     with small red and orange counts beside affected values and original
     source-row numbers. Select a count to see its messages. A summary appears
     above the list. Wide tables scroll horizontally to keep columns readable.
     Valid uploads can be confirmed
     from this page without uploading the file again.
   - **Save** validates and stores a valid upload and its filter payload in a
     **pending** `ImportRequest`, then opens the confirmation preview.
   All errors are grouped in one expandable admin error message, and all
   warnings in one expandable warning message; individual diagnostics are
   preserved. Header and
   configuration diagnostics remain in this recap rather than being assigned
   to guessed cells. The table respects `IMPORT_PREVIEW_ROW_LIMIT`, while
   validation and the grouped recap cover the entire file.

   Each stored wizard upload records a read-only JSON `ImportRequest.validation_report`.
   Opening the request's Preview subview or attempting confirmation refreshes
   this summary, including `validated_at`, `row_count`, `column_paths`,
   `error_count`, `warning_count`, and `errors` / `warnings`. Each diagnostic has
   `message`, `row`, and `column`; global diagnostics use `null` coordinates.
   Preview cell values are not copied into this field. An empty object means
   no validation summary has been recorded yet, for example on an API-created
   request before it has been previewed.

   `error_trace` remains separate: it contains execution tracebacks or row-write
   failures, not the validation summary. A pending request can therefore have
   validation errors without being marked as an execution failure.
   Preview access requires request view/change permission; uploading and
   confirming additionally require change permission on the import definition.
   Confirmation returns to the import request's change page after execution.
   The former definition-level preview URL remains a redirect for compatibility.

2. **Preview** — first rows are shown. Validation checks headers and validates
   every supplied scalar value against its target Django model field, including
   that field's validators. Errors identify the source row and column; any error
   blocks confirmation. For semantic checks not expressed by the model, set
   `import_field_types` on the spreadsheet `CategoryConfig.configuration`, for
   example `{"import_field_types": {"contact_email": "email", "homepage": "url"}}`.
   Supported types are `str`, `email`, `url`, `slug`, `int`/`integer`,
   `positive_integer`, `float`, `positive_float`, `decimal`, `positive_decimal`,
   `percentage`, `port`, `bool`/`boolean`, `date`, `datetime`, `time`, `uuid`,
   `ip`/`ip_address`, `ipv4`, `ipv6`, `json`, and `phone`. Phone validation
   checks a general number syntax, not country-specific numbering plans. This
   mapping uses technical import paths; dotted model paths are resolved to
   their related field. Overrides validate values; persisted conversion still
   follows the model field.
   To normalize text before both preview validation and persistence, configure
   `import_field_cleaners` on the same spreadsheet category:

   ```json
   {
     "import_field_cleaners": {
       "full_name": ["collapse_whitespace"]
     }
   }
   ```

   `collapse_whitespace` replaces each run of whitespace with one space and
   trims the ends; `strip` only trims the ends. A cleaner can be a string or an
   ordered list of cleaner names or dotted callable paths. Cleaners apply only
   to string cells. Custom import processors must perform their own cleaning.

   Cleaners report non-blocking warnings with the source row and column whenever
   they change a value. If a cleaner cannot normalize a value, it leaves that
   value unchanged and reports a warning. Field validators run afterwards and
   produce blocking errors when the cleaned value is still invalid. Invalid
   cleaner configuration remains a blocking configuration error.

   The `email` cleaner trims the ends and corrects a comma or semicolon used
   instead of the final domain dot, for example `monemail@domain,com` or
   `monemail@domain;com` becomes `monemail@domain.com`, with a warning:

   ```json
   {
     "import_field_cleaners": {"email": ["email"]},
     "import_field_types": {"email": "email"}
   }
   ```

   Use your technical field path instead of the `email` key. The explicit type
   is optional for a Django `EmailField`, whose validators already check the
   result. The cleaner never selects or discards addresses: a cell containing
   `one@domain,com // two@domain;com` becomes
   `one@domain.com // two@domain.com`, reports a warning, and still fails email
   validation because multiple addresses are not one valid email.

   The `phone` cleaner uses country numbering metadata to validate and normalize
   numbers to E.164 before validation and persistence:

   ```json
   {
     "import_phone_country": "FR",
     "import_field_cleaners": {
       "phone": ["strip", "phone"]
     }
   }
   ```

   Replace the `phone` field key with an allowed technical import path.
   `import_phone_country` is an ISO country code, defaulting to `FR`. It is only
   a fallback for national numbers: `06 12 34 56 78` becomes `+33612345678`.
   Numbers starting with `+` or `00` keep their international calling code,
   regardless of the fallback country. Empty cells stay empty. Invalid numbers
   and extensions are preserved with a row/column warning rather than losing
   data; configure the `phone` field type to reject invalid syntax as an error.
   Supply telephone cells as text to preserve national leading zeros.
3. **Confirm** — POST runs the import and updates the same **`ImportRequest`**: **success** or **failure**, `imported_row_count`, `error_trace`, `completed_at`. If **`IMPORT_TASK_BACKEND`** is not **`sync`** and **`IMPORT_ADMIN_OFFER_ASYNC`** is true, the form can show **Process import in background**; when checked, status becomes **`processing`** first, then the configured backend (**`thread`**, **Celery**, **django-rq**) runs **`run_import_request`**.

Settings (defaults in **`DjangoImportExportFlowConfig.default_settings`**, overridable via **`DJANGO_IMPORTEXPORT_FLOW`**): **`IMPORT_TASK_BACKEND`** (`sync` \| `thread` \| `celery` \| `rq`), **`IMPORT_ADMIN_OFFER_ASYNC`**, **`IMPORT_ADMIN_ASYNC_DEFAULT`**, **`PERSIST_IMPORT_REQUEST_FILES`** and **`PERSIST_EXPORT_REQUEST_FILES`** (both default **true**; when **false**, a synchronous call keeps that file in memory and leaves the request file field empty). **`IMPORT_FILE_STORAGE`** and **`EXPORT_OUTPUT_STORAGE`** are dotted storage classes; empty uses Django's default storage. **`IMPORT_FILE_UPLOAD_TO`** and **`EXPORT_OUTPUT_UPLOAD_TO`** are either a relative path template (`report_import_asks/%Y/%m/`, `export_outputs/%Y/%m/`) or a dotted `callable(instance, filename)`. A template must contain `/` or `%`. API: **`process_import(..., run_async=True)`** returns **`queued=True`** when the row is deferred; CLI: **`process_import ... --async`**. The admin wizard, relaunch, and async workers require **`PERSIST_IMPORT_REQUEST_FILES`**.

Implementation: **`django_importexport_flow.task.get_import_task_backend`**, **`dispatch_import_request`**; workers call **`django_importexport_flow.tasks.execute_import_request_by_uuid`** (Celery task name **`django_importexport_flow.run_import_request`**). Those backends only control execution. In the standard pipeline, the file is read by the format hook list on **`FormatConfig`**: empty uses the native hook, and a non-empty list replaces it. Hook options stay in **`configuration`**.

### Sample validation playground

In the test application, run **Load sample fixtures**, then open
**Sample fixture — Import validation playground** and choose **Import data**.
The loader automatically includes
[`report_import_validation_playground.json`](../tests/sample/importexport_fixtures/report_import_validation_playground.json).
Upload and click **Preview** with
[`import_validation_playground.csv`](../tests/sample/importexport_fixtures/tabular/import_validation_playground.csv)
to see blocking errors and non-blocking warnings together on the preview page.
No new model or migration is needed: the definition targets `FieldShowcase`.

The definition explicitly configures every built-in validator name (including
synonyms), all four built-in cleaners, sample custom cleaner/validator paths, and
`import_header_aliases` for `email_f` (`courriel`), `url_f` (`Lien web`), and
`decimal_f` (`montant creance`). It uses the `FR` telephone fallback and a 90%
header similarity threshold. Headers mix French, English, configured aliases, and
technical paths; `Identifian` approximately matches the stored French label
`Identifiant`, even with English active.

| CSV line | Demonstration |
|----------|---------------|
| 2 | Valid values for every configured check. |
| 3 | Trimming, repeated spaces, national telephone normalization, email punctuation correction, and custom slug lowercasing; no field errors. |
| 4 | Invalid scalar values across all columns, including native duration validation. The unrestricted `str` type itself accepts text. |
| 5 | Port above 65535, negative positive-float value, and percentage above 100. |
| 6 | Multiple email addresses stay in the cell and fail validation after cleaning; international `00` telephone conversion, negative port/decimal, and IPv4 rejected by the IPv6 validator. |
| 7 | Telephone extension preserved with a cleaner warning, plus a reserved identifier rejected by the custom validator. |

The same CSV also contains an unknown `Commentaire` header and two columns
targeting `bool_null_f`. The preview reports these header errors alongside cell
errors and cleaner warnings. Both duplicated columns are excluded from field
validation; neither is chosen arbitrarily. Uniquely matched columns are still
validated, and any remaining header error blocks confirmation.

The misspelled header produces a warning for the whole file. For a preview
without blocking errors, remove the last two columns and keep only the header
and the first two data rows.
Custom process implementations are in
[`tests/sample/import_validation.py`](../tests/sample/import_validation.py).
They use direct callable paths, so the demo needs no project-wide alias settings.
If hook modules are restricted, allow `tests.sample.import_validation`.

Set `import_ignore_unknown_headers` to `true` to ignore the comment column with
a warning. The duplicate-target error and invalid cell values still block import.

### Ignoring comment columns

To allow extra columns such as comments, set this option on the import's
spreadsheet `CategoryConfig.configuration`:

```json
{
  "import_ignore_unknown_headers": true
}
```

The option is disabled by default and must be a JSON boolean. Unknown headers
produce warnings, and their cells are not cleaned, validated, or persisted.
It works with exact header recognition alone or together with
`import_header_similarity_threshold`. Ambiguous matches and multiple headers
targeting the same field remain blocking errors. A file without any recognized
import column is also rejected.

Regardless of this option, the standard preview aggregates header errors and
field errors wherever the column-to-field mapping is unambiguous. It does not
guess the type of unknown or ambiguous columns. Standard execution remains
strict: blocking header errors prevent any rows from being written.

### Explicit header aliases

A field already matches its technical path, Django `verbose_name`, and every
stored `ColumnTranslation` label. To accept additional synonyms in uploaded
files (for example `montant creance` or `cout creance` for `amount`), set
`import_header_aliases` on the spreadsheet `CategoryConfig.configuration`:

```json
{
  "import_header_aliases": {
    "amount": ["montant creance", "cout creance", "amount_creditor"]
  }
}
```

Keys must be allowed technical import paths. Values accept a non-empty string or
list of non-empty strings. Matching is exact after trim, with case and inner
whitespace normalized the same way as similarity scoring. Configured aliases are
import synonyms only: they do not change the example template header. They work
alone or together with `import_header_similarity_threshold` and
`import_ignore_unknown_headers`. Ambiguous aliases that resolve to more than one
field, and multiple file headers that map to the same field, remain blocking
errors. Technical paths still win when a header equals another field's path.

### Approximate header recognition

The standard import pipeline can optionally tolerate misspelled column headers.
Set a percentage threshold on the import's spreadsheet
`CategoryConfig.configuration`:

```json
{
  "import_header_similarity_threshold": 90
}
```

Omit this key or set it to `null` to retain the existing header recognition.
When enabled, Flow first tries exact technical paths and exact labels (including
`import_header_aliases`). Only unknown headers are compared by similarity
against allowed technical names, Django field labels, configured aliases, and
**every stored `ColumnTranslation` language**, including related-model labels.
The active language does not restrict the catalog. A file may therefore mix
technical names, French labels, English labels, and other registered languages.

Similarity uses Python's `SequenceMatcher` ratio multiplied by 100 after
case-folding and whitespace normalization. The unrounded score must reach the
configured threshold, which must be above 0 and at most 100. For example,
`tittle` matches `title` at approximately 90.91%: accepted at 90, rejected at 91.

Each approximate match produces a non-blocking validation warning containing
the original header, selected technical path, score, and threshold. Exact
matches produce no similarity warning. Equally good matches to different
fields, unmatched headers, and multiple headers targeting the same field are
blocking errors; Flow does not pick another field to avoid a collision. Column
values stay paired with the matched headers during preview and persistence.
Custom business processors continue to own their header normalization.

### Custom field cleaners and validators

Configure custom functions on the import's spreadsheet
`CategoryConfig.configuration`, alongside the built-in processes:

```json
{
  "import_field_cleaners": {
    "reference": ["strip", "myapp.imports.clean_reference"]
  },
  "import_field_validators": {
    "reference": ["myapp.imports.validate_reference"]
  }
}
```

Each key must be an allowed technical import path. Values accept a single name
or an ordered list. Nothing runs unless configured on that import.
`import_field_validators` also accepts the built-in names from
`import_field_types`; those checks supplement the model's native validators.

For example, implement these functions in your application:

```python
from django.core.exceptions import ValidationError


def clean_reference(value: str) -> str:
    """Normalize a reference without discarding its content."""
    return value.upper()


def validate_reference(value: str) -> None:
    """Reject references without the business prefix."""
    if not value.startswith('REF-'):
        raise ValidationError('The reference must start with REF-.')
```

Cleaners receive a string and must return a string. A change emits a warning.
Raising `ValidationError` emits a warning and preserves the previous value.
Validators receive the normalized cell value after cleaning, before model
conversion, and are skipped for empty cells. Raise `ValidationError` for a
blocking error; validator return values are ignored. Configured validators run
in preview and again before any standard import row writes, including direct
API imports. Native model validation still applies in preview.

Dotted paths use the existing `ALLOWED_HOOK_MODULE_PREFIXES` setting. Missing
imports, non-callables and unexpected exceptions propagate explicitly rather
than being ignored. A cleaner returning a non-string raises `TypeError`.
Functions must be deterministic and free of database writes or external side
effects: they may run multiple times across preview, confirmation and relaunch.
Business import processors continue to own their validation and cleaning.

#### Configurable aliases

The package provides its built-in cleaner and validator names by default.
Add project-wide aliases in Django settings without editing the library:

```python
DJANGO_IMPORTEXPORT_FLOW = {
    'CLEANER_ALIASES': {
        'reference': 'myapp.imports.clean_reference',
    },
    'VALIDATOR_ALIASES': {
        'reference': 'myapp.imports.validate_reference',
    },
    'ALLOWED_HOOK_MODULE_PREFIXES': ['myapp.imports'],
}
```

Select them explicitly on each import's spreadsheet category:

```json
{
  "import_field_cleaners": {"reference": ["strip", "reference"]},
  "import_field_validators": {"reference": ["reference"]}
}
```

Both settings default to `{}`: overrides are merged with the built-in registry,
not substituted for it. A configured name replaces the built-in with that same
name; unrelated built-ins remain available. Cleaner and validator registries
are independent. Alias names are case-insensitive and cannot contain dots;
values must be dotted callable paths, not other aliases.

Validator aliases also work in `import_field_types`. Direct callable paths
remain supported. Registering an alias does not activate or import its target:
the import must select it. Selected alias targets follow
`ALLOWED_HOOK_MODULE_PREFIXES`, just like direct paths. Invalid alias settings
raise configuration errors instead of falling back silently.

### Business import processors

Set `{"import_processor": "myapp.imports.process_register"}` on an import
**`CategoryConfig.configuration`** to replace generic validation and row persistence
for that category. Keep its file formats enabled on `FormatConfig`. The processor
receives `(file, context)` instead of running the format hook chain and may reuse
the normal readers itself. Use a filename with the enabled format's extension.
The dotted path uses the same `ALLOWED_HOOK_MODULE_PREFIXES` setting as custom
format hooks.

Import `ImportProcessorContext` and `ImportProcessorResult` from
`django_importexport_flow.engine.core.processor`. The context exposes the
definition, format key, initiating user, a copy of the saved `filter_payload`,
and `preview_only`. Put business options needed on relaunch in `filter_payload`;
for example, `process_import(..., filter_payload={"fr_get_company_id": "42", "reset": True})`.
The result uses `errors` to signal failure and `imported_row_count` to report
the number of committed rows. It can also provide `warnings`, a preview
`dataframe`, corresponding `column_paths`, and an optional total `row_count`.

The API and admin call the processor in preview mode without committing any
writes on Django's default database. Processors must also avoid external
side effects during preview. Confirmed imports run atomically on that database:
exceptions or returned errors roll back the processor's writes. Flow retains
ownership of the uploaded file and audit row, and a relaunch reuses the saved
file and filter payload with the current definition. Imports without a
processor keep the standard pipeline and its partial-import behavior for
errors that occur during persistence. The preview validates the
whole file before confirmation; confirmation repeats validation against the
current definition. Custom processors replace generic validation and must
implement their own field checks.

### Combined imports

Enable the input format on an import definition and add ordered **Import
steps** in its admin page. A definition with steps is a combined import; one
without steps runs as a normal import. Each step references an existing import
definition. Positions and definitions must be unique within the combined
import. Nested combined imports are not supported. The import definitions
admin list displays and allows sorting by the number of steps.
Use the step lookup to select an existing import definition by ID; excluded
relation types can be selected with the dual-list widget.

The same file, user and filter payload are passed to each step in order.
The combined import accepts both standard imports and business processors;
each step must accept the same file format and headers. The parent definition
reads the file for the single preview. Each step is validated independently
without writes, so this preview cannot simulate dependencies on earlier steps.
For example, a later step cannot preview an object that an earlier step would
create during confirmation.

Confirmation executes all steps sequentially in one transaction on the
default database. An error or exception stops execution and rolls back all
database writes from the steps. External side effects and writes to other
databases cannot be rolled back; processors must defer side effects until
commit. Asynchronous processing queues the combined request as a whole, not
individual steps. Its audit row records the total imported count or the failing
step and error. Relaunch uses the current step configuration.

The `Step` model stores ordered definition references. Currently, only import
definitions may use steps; export orchestration is not implemented.
Definitions fetched through the standard managers have an annotated
`step_count`: a count greater than zero indicates a combined import. Like any
query annotation, it is a snapshot; execution checks the current count again.

The JSON configuration for a combined import includes its ordered step
references by import `named_id`; referenced definitions must already exist when
the configuration is imported. Importing that JSON in admin requires add,
change and delete permissions for import steps.

### Custom import templates

Set these optional keys on the spreadsheet **`CategoryConfig.configuration`**:

```json
{
  "template_columns": ["holder", "quantity"],
  "template_labels": ["Titulaire", "Quantité"],
  "template_labels_by_language": {"en": ["Holder", "Quantity"]},
  "template_filename": {"fr": "Modèle de registre", "en": "Register template"}
}
```

`template_columns` overrides the example file's technical headers without changing
which columns the import engine accepts. A processor can define its own keys.
CSV and Excel templates keep those keys on the first row, followed by the labels
and an empty row. JSON examples use only the technical keys. Each label list must
contain one entry per column. Without an explicit column list, Flow derives the
headers from the target model as before.

Flow uses the active Django language (including regional and project-default
fallbacks) for localized values. Without a matching label list it uses
`template_labels`, then `ColumnTranslation` for the definition's target and each
column path (including custom processor keys), then model verbose names or the
technical keys. Explicit label lists keep priority over the catalog.
Use `import_example_download_response`
from `django_importexport_flow.utils.process` in your own views to share the
admin's template generator and filename resolution. Without a matching filename,
it uses the caller's fallback or the definition name.

For a custom processor, set `"template_header_mode": "localized"` to generate
CSV and Excel templates with only the translated header row. The processor
must call `normalize_template_headers(definition, dataframe)` from
`django_importexport_flow.utils.process` after reading the file. It maps labels
from all configured languages and the `ColumnTranslation` catalog back to the
technical keys, regardless of the active language or column order. Technical
headers remain valid, and unrelated
headers are left unchanged. Ambiguous aliases and multiple headers mapping to
the same key are rejected. JSON still uses technical keys.

#### Simple and combined template hooks

Template generation has two native hooks, separate from the business import
processor:

- `django_importexport_flow.engine.hooks.native_import_template` builds the
  existing simple template schema.
- `django_importexport_flow.engine.hooks.native_combined_import_template` calls
  each child's effective template hook in `(position, pk)` order and merges its
  schema. A shared **technical path** appears only once, with the first child's
  label retained even if later children use another label. Identical labels on
  different paths do not merge the columns.

The choice uses the current database steps, not a cached `step_count`.
Child labels use their own targets and `ColumnTranslation` catalogs; the parent
does not replace them with labels derived from its own model. Parent
`template_columns` retains its existing behavior and replaces the automatic
merge with an explicit simple schema. Without it, parent label lists may override
the merged labels if they provide one label per merged column.
The parent still controls the CSV delimiter, filename and header mode.
`template_header_mode: "localized"` works for an automatically merged schema
without parent `template_columns`. Duplicate or ambiguous localized headers
are rejected; the default technical headers can retain identical display labels.

Set `template_hook` on the spreadsheet `CategoryConfig.configuration` to replace
the selected hook for either a child or the parent:

```json
{
  "template_hook": "myapp.import_templates.custom_combined_template"
}
```

Hooks receive `(definition, context)` and must return an `ImportTemplateDataset`
from `django_importexport_flow.engine.core.dataset`. Its `columns` are unique,
non-empty technical paths and its `labels` contains one string per column.
During file generation, `context["example_format"]` is `csv`, `excel`, or `json`;
header normalization calls hooks with an empty context. A custom hook can delegate
to either native hook and modify the returned schema:

```python
from django_importexport_flow.engine.core.dataset import ImportTemplateDataset
from django_importexport_flow.engine.hooks import native_combined_import_template
from django_importexport_flow.models import Definition


def custom_combined_template(
    definition: Definition, context: dict[str, object]
) -> ImportTemplateDataset:
    template = native_combined_import_template(definition, context)
    template.columns.append("comment")
    template.labels.append("Comment")
    return template
```

Flow renders this schema into CSV, Excel or JSON using the existing layouts.
For localized custom labels, provide catalog entries or
`template_labels_by_language` when headers must be recognized in other languages.
Template generation never runs business processors or creates import requests.
Nested combined imports remain unsupported. Native hooks are always allowed;
custom paths follow `ALLOWED_HOOK_MODULE_PREFIXES`. Invalid hook results and hook
exceptions propagate rather than falling back to another template.

#### Export-prefilled templates

Set the optional **Template export** (`Definition.template_export`) on an import
definition to prefill its template with existing records. The admin uses a raw-ID
lookup restricted to export definitions. Deleting a referenced export is
protected: remove the link explicitly first.

The export supplies rows using its native tabular dataset: manager, static
filters, request filters, ordering and technical column paths. Configure the
export for the requested format (CSV, Excel or JSON). Flow does not parse a
rendered export file or run export format/filename hooks. Import template hooks
are also bypassed, including child template hooks for a combined import.
Business import processors never run during template generation.

The import's **native template configuration remains the schema**:
`template_columns`, labels, `ColumnTranslation`, header mode, delimiter and
filename retain their normal behavior. Without explicit parent columns, a
combined import uses the ordered union of its children's native schemas. Link
the export on the combined parent; Flow does not join child exports.

Configure both definitions with compatible **technical keys**, not merely equal
display labels. Each exported key must occur exactly once and belong to the
import schema. Missing import columns are filled with empty values. Unknown,
duplicate or reverse-expanded export columns are rejected; there is no implicit
column renaming. For example, an export of only `company_siren` can prefill:

```csv
company_siren,meeting_date,meeting_time
000123456,,
987654321,,
```

This example assumes localized-only headers whose labels equal those keys.
With the default technical header mode, the descriptive labels row is retained.
An empty export produces no data rows. Spreadsheet formula protection applies
to exported values in CSV/Excel; JSON retains the values without that escaping.
Generation creates neither import nor export audit requests.

For editing contacts, include a stable identifier and configure the import's
`match_fields` (and `exclude_primary_key=False` when using the primary key).
The export/template link does **not** change create/update or blank-cell policies.

Custom views pass trusted scope/filter values through the normal export payload:

```python
response = import_example_download_response(
    import_definition,
    example_format="csv",
    filter_payload={"fr_kw_company_id": str(company.pk)},
)
```

`generate_example_file` accepts the same optional `filter_payload`. Configure
mandatory filters on the **export** to prevent an unscoped download; missing
filters raise an error instead of returning an empty template or all records.
API callers must enforce permissions and build this scope from trusted context;
Flow does not infer a user's row permissions. The admin checks view/change
permission on the associated export and displays its filter fields before
download. The CLI accepts `--filter-json` or `--filter-json-file`, using the same
`fr_*`, `mg_*` and `mm_*` keys as exports.

JSON configuration serialization stores this link by the export's `named_id`;
UUID references are also accepted on import. The referenced export must already
exist. Definitions without a template export keep their existing hooks and
empty-template behavior unchanged.

### Partial import

Imports use batches of up to **`TABULAR_IMPORT_BATCH_SIZE`** (default **500**, from
`django_importexport_flow.apps.DjangoImportExportFlowConfig.default_settings` or
`settings.DJANGO_IMPORTEXPORT_FLOW`). Rows that only need scalar / FK columns share a
 **`bulk_create`** in one transaction per batch. Rows with M2M or reverse-O2M **slot**
 paths still use **`create`** + relation hooks per row.

Set **`TABULAR_IMPORT_BATCH_SIZE`** to **`1`** to match the old behaviour (one
transaction per row, always).

If a **batch** fails (for example a bad value mid-file), that batch is **retried row by
row**, so earlier rows can still commit and **`ImportRequest`** error traces stay
 **per line**—same partial-success semantics as before. See **`_execute_rows`** in
 **`engine/core/run.py`**.

Batched **`bulk_create`** does not invoke **`save()`** per instance (no per-row
**`pre_save`** / **`post_save`** signals). Use **`TABULAR_IMPORT_BATCH_SIZE: 1`** if you
rely on those for every row.

### `ImportRequest` (admin)

- **Related scope** (optional): rows on **`ImportRequestRelatedObject`** (content type + object id + generic FK + snapshot string), editable as an **inline** on the import request admin. Programmatic: **`create_import_request(..., related_object=instance)`** or **`process_import(..., related_object=…)`** creates one link. Query in-flight imports with **`ImportRequest.active_imports_for_object(obj)`** (`pending` / `processing`). **Relaunch** duplicates all links.

- **Export audit**: same pattern with **`ExportRequestRelatedObject`** and an inline on **`ExportRequest`** (optional links only; export code can be extended to attach scope when needed).

- **List / change**: read-only trace (status, file, filters, related scope summary, errors).
- **Add**: select the import or export definition using its raw-ID lookup.
- **Relaunch** (admin action): creates a **new** pending **`ImportRequest`** with the same file and `filter_payload`, linked via **`relaunched_from`**. Each attempt is kept in history.

Manual creation of **`ImportRequest`** and **`ExportRequest`** in the admin is
restricted to superusers. Requests can also come from the wizard or **Relaunch**.

### Code layout

- **Paths & headers**: `engine/core/paths.py` (`effective_import_column_paths`, `resolve_import_column_paths`, …).
- **Normalize / validate**: `engine/core/preview.py`.
- **Per-row persist**: `engine/core/items.py` and `engine/core/run.py`.

Public imports should keep using **`django_importexport_flow.engine.core.import_`** (stable facade).

### Upload checks (tabular)

Before parsing, **`utils.upload_validation.validate_tabular_upload_bytes`** checks that content matches the type implied by the filename (ZIP header for ``.xlsx``, OLE header for ``.xls``, UTF-8 text for ``.csv``) and rejects obvious extension/content mismatches. The reader stops once the file exceeds ``MAX_TABULAR_IMPORT_BYTES`` (default 10 MiB) instead of buffering the whole upload first. An ``.xlsx`` archive is also rejected when it is not a valid ZIP, contains more than ``MAX_XLSX_ARCHIVE_MEMBERS`` entries (default 1000), declares more than ``MAX_XLSX_UNCOMPRESSED_BYTES`` uncompressed bytes (default 50 MiB), exceeds ``MAX_XLSX_COMPRESSION_RATIO`` (default 100), or names an entry with an absolute path or ``..``. Nothing is extracted to disk. ``.xls`` stays an OLE check plus the raw byte limit. This complements (does not replace) safe operational practices (staff-only admin, size limits).

### Configuration JSON (export / import definitions)

Uploaded definition JSON is structurally validated (**`validate_configuration_json_payload`**: top-level object, ``objects`` array, ``model`` strings, etc.) before ``django.core.deserializers`` runs. Only import files from **trusted** sources—same risk profile as ``loaddata``.

Back to [documentation index](README.md).

