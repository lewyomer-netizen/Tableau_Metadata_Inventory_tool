# Tableau Metadata Inventory

Tooling for inventorying a Tableau Cloud site for migration from one site
(oldSite) to another (OMERLE). Extracts upstream lineage (workbooks →
datasources → tables), downstream impact (tables → consumers),
fields/calculations, sheets, dashboards, and filters via a mix of the
Tableau Metadata API (GraphQL) and direct workbook XML parsing.

## Setup

Requires Python 3.8+ and two third-party packages: `tableauserverclient`
(Tableau REST API sign-in / downloads) and `sqlglot` (Custom SQL parsing).
It runs on both Windows and macOS/Linux.

1. Create and activate a virtual environment, then install dependencies:

   ```
   python -m venv .venv
   # macOS/Linux:
   source .venv/bin/activate
   # Windows (PowerShell/cmd):
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```

2. Create `config.json` from the template and fill in real credentials:

   ```
   cp config.example.json config.json      # Windows: copy config.example.json config.json
   ```

   Each entry under `sites` needs `server_url`, `site_content_url`,
   `pat_name`, and `pat_secret` (a Tableau Personal Access Token). The
   optional `project_filter.include` / `project_filter.exclude` lists scope a
   run to specific project paths, and `api_version` pins the REST/Metadata API
   version. `config.json` is gitignored — never commit it.

3. Run any tool as a module from the repo root, with the venv active. All
   commands below assume `--site oldSite` (the source site):

   ```
   python -m src.main --site oldSite
   ```

## CSV naming convention

All tools emit CSVs using the same pattern:

```
{site}_{intent}_{layer}_{variant}[_{qualifier}]_{timestamp}.csv
```

| Slot | Values |
|---|---|
| `site` | `oldSite`, `OMERLE`, `LOCAL` (for `--file` runs), `multisite` |
| `intent` | `upstream` (toward sources) · `downstream` (toward consumers) · `inventory` (flat list, no direction) · `usage` (many-to-many edges) |
| `layer` | `workbooks` · `workbooks-xml` (XML-only variant of workbook lineage) · `fields` · `field-columns` · `tables` · `sheets` · `sheet-fields` · `filters` · `parameters` |
| `variant` | `verbose` (one row per occurrence) · `deduped` (one row per distinct entity, with aggregated lists) |
| `qualifier` | Optional. `_targeted` for `--names-csv` scoped runs; `_<table-slug>` for `downstream` (per-table impact) |
| `timestamp` | `YYYYMMDD_HHMMSS` (UTC) |

Many domains produce **both** variants. The viewer's auto-load prompts you to pick one when both exist for the same run.

| Domain | Verbose | Deduped |
|---|---|---|
| Workbook lineage (API + XML fallback) | `oldSite_upstream_workbooks_verbose_*.csv` | `oldSite_upstream_workbooks_deduped_*.csv` (one row per (workbook, table) with datasource list) |
| Workbook lineage (XML only) | `oldSite_upstream_workbooks-xml_verbose_*.csv` | — |
| Fields | `oldSite_inventory_fields_verbose_*.csv` (one row per (field, asset context)) | `oldSite_inventory_fields_deduped_*.csv` (one row per field_id, containing-workbook list aggregated) |
| Field upstream columns (raw API edges) | `oldSite_upstream_field-columns_verbose_*.csv` | — |
| Field upstream (joined view) | `oldSite_upstream_fields_verbose_*.csv` (one per (field, upstream column)) | `oldSite_upstream_fields_deduped_*.csv` (one per (field, table), columns semicolon-joined) |
| Table downstream (joined view) | `oldSite_downstream_tables_verbose_*.csv` | — (already aggregated via `sheets_using_field` lists) |
| Sheets | `oldSite_inventory_sheets_deduped_*.csv` | (single shape) |
| Sheet → field usage | `oldSite_usage_sheet-fields_verbose_*.csv` | — |
| Filters | `oldSite_inventory_filters_verbose_*.csv` (one per occurrence) | `oldSite_inventory_filters_deduped_*.csv` (one per distinct filter group) |
| Parameters | — (verbose not useful: would just be XML duplications) | `oldSite_inventory_parameters_deduped_*.csv` |
| Parameter usage | `oldSite_usage_parameters_verbose_*.csv` | — |
| Per-table downstream impact | `oldSite_downstream_table_<slug>_verbose_*.csv` | — |

## Tools

Each tool runs as `python -m src.<module>` from the repo root (venv active).

| Tool | What it does | Emits |
|---|---|---|
| `python -m src.main --site oldSite` | Upstream lineage walk via Metadata API. Add `--xml-fallback` to bridge gaps using workbook XML. | `oldSite_upstream_workbooks_verbose_*.csv` + `oldSite_upstream_workbooks_deduped_*.csv` |
| `python -m src.downstream --site oldSite --database ... --schema ... --table ...` | Downstream impact for one specific table. | `oldSite_downstream_table_<slug>_verbose_*.csv` |
| `python -m src.sheets_inventory --site oldSite` | Every sheet + dashboard, with field usage and visibility. | `oldSite_inventory_sheets_deduped_*.csv`, `oldSite_usage_sheet-fields_verbose_*.csv` |
| `python -m src.fields_inventory --site oldSite` | Every field across embedded + published datasources, with project/workbook/PDS context. | `oldSite_inventory_fields_verbose_*.csv`, `oldSite_inventory_fields_deduped_*.csv`, `oldSite_upstream_field-columns_verbose_*.csv` |
| `python -m src.parse_workbook_xml --site oldSite --all-workbooks --all-datasources` | XML walk: workbook lineage + filters + filter groups. | `oldSite_upstream_workbooks-xml_verbose_*.csv`, `oldSite_inventory_filters_verbose_*.csv`, `oldSite_inventory_filters_deduped_*.csv` |
| `python -m src.parameters_inventory --site oldSite` | Reads cached XMLs from `temp/`, extracts parameters + usage. | `oldSite_inventory_parameters_deduped_*.csv`, `oldSite_usage_parameters_verbose_*.csv` |
| `python -m src.field_lineage` | Joins fields × field_columns × sheets to materialize the field→table impact view. | `oldSite_upstream_fields_verbose_*.csv`, `oldSite_upstream_fields_deduped_*.csv`, `oldSite_downstream_tables_verbose_*.csv` |
| `python -m src.connection_inventory --site oldSite --connection athena` | **CSV-based.** Filter the existing lineage CSVs by connection type (athena, redshift, snowflake, …). Follows PDS chains via cached XML so a workbook referencing a published-DS that connects to athena counts. Best for offline / completeness audits. | `oldSite_downstream_connection-athena_*_{tables,workbooks,datasources,edges}*.csv` |
| `python -m src.connection_inventory_api --site oldSite --connection athena` | **API-first.** Queries `databasesConnection(filter: {connectionTypeWithin})` directly, then walks each PDS's `downstreamWorkbooks` for chain resolution. Faster and fresher; doesn't need prior inventory runs. May miss workbooks the API hasn't indexed (the CSV variant catches those). | same four-CSV shape — drop-in compatible |
| `python -m src.viewer_server` | Local HTML viewer (table / lineage / summary / run tabs). Prompts on auto-load when both variants exist. | http://127.0.0.1:8765/?token=... |
| `python -m src.probe --site oldSite --query '<graphql>'` | Ad-hoc Metadata API GraphQL probing. Use `--queries-file <json>` for a batch. | stdout |

## Filter Extraction

`parse_workbook_xml.py` walks each workbook's XML and emits filter rows
in two granularities. The walker covers three XML locations:

| XML location | `filter_scope` value | Tableau UI concept |
|---|---|---|
| `<workbook>/<shared-views>/<shared-view name=DS>/<filter>` | `datasource` | Data source filter (workbook-wide) |
| `<workbook>/<datasources>/<datasource>/<extract>/<filter>` | `extract` | Extract filter (baked into `.hyper` at refresh) |
| `<worksheet>/<table>/<view>/<filter>` | `sheet` | Sheet filter |

### `oldSite_inventory_filters_verbose_<utc>.csv` — granular, one row per occurrence

Use this when the question is **"what filters affect sheet X?"** —
filter by `sheet_name` and you get the exact list.

Columns:

```
site_name, extracted_at,
asset_kind, asset_luid, asset_name, asset_project_path,
datasource_name, datasource_internal_name, datasource_kind,
  datasource_content_url, datasource_luid,
sheet_name,
filter_scope,            # datasource | extract | sheet
filter_target,           # dimension | measure | date_dimension | parameter | calculated | lod | unknown
applies_to_scope,        # single_sheet | selected_sheets | all_on_dashboard:<name> | datasource | extract
dashboard_name,          # populated when applies_to_scope is dashboard-bound
applies_to_sheet_count,  # int — how many sheets this filter (filter-group) touches
filter_group_id,         # Tableau's internal int (joinable across linked sheet rows)
filter_class,            # categorical | quantitative | relative-date | ...
column_name,             # the column the filter is on (DS prefix stripped)
filter_summary,          # human-readable summary ("all values", "range 0 → 100", "2023-01..0 month", etc.)
is_context_filter,
is_exclude
```

### `oldSite_inventory_filters_deduped_<utc>.csv` — deduplicated, one row per distinct filter

Use this when the question is **"what filters does dashboard X
have?"** — filter by `dashboard_name` and you get one row per distinct
filter (collapsed by `filter_group_id`).

Same columns as the granular CSV, plus:

- `sheet_names` — semicolon-joined list of every sheet this filter
  occurrence covers (matches `applies_to_sheet_count`)

### Worked example

The `[SiteC] Active Subs v2` workbook has 11 distinct filters dropped
onto the "Active Subs Segmented" dashboard, each set to "Apply to →
All worksheets on this dashboard". The dashboard contains 8 sheets.

| CSV | Rows for this dashboard | What you see |
|---|---|---|
| `oldSite_inventory_filters_verbose_<utc>.csv` | 88 = 11 filters × 8 sheets | One row per (filter, sheet) — verbose, but lets you find filters per sheet |
| `oldSite_inventory_filters_deduped_<utc>.csv` | 11 | One row per distinct filter, with `sheet_names="Active Subs Title; Autorenewing Subscriptions; ..."` |

### Filter target classification

`filter_target` is derived from the column reference's prefix
(Tableau encodes aggregation and pivoting into the column id):

| Prefix on `[ds].[<prefix>:<name>:<suffix>]` | Classified as |
|---|---|
| `sum:` `avg:` `min:` `max:` `count:` `countd:` `stdev:` `var:` `median:` `attr:` | `measure` |
| `yr:` `qr:` `mn:` `my:` `dy:` `wk:` `hr:` `tmn:` `tdy:` `tmd:` | `date_dimension` |
| `usr:Calculation_X` with `{FIXED\|INCLUDE\|EXCLUDE …}` in its calc | `lod` |
| `usr:Calculation_X` (other) | `calculated` |
| `none:` or bare column name | `dimension` |
| datasource = `Parameters` | `parameter` |

### `applies_to_scope` derivation

`applies_to_scope` mirrors Tableau's "Apply to → ..." UI choice. It's
derived from `filter-group` analysis (same int on multiple sheets =
linked filter):

- **`single_sheet`** — filter appears on exactly one sheet
- **`selected_sheets`** — same `filter-group` on N>1 sheets, but the
  sheet set doesn't match any dashboard exactly
- **`all_on_dashboard:<name>`** — linked sheet set equals a
  dashboard's sheet set exactly
- **`datasource`** / **`extract`** — defined under `<shared-views>` /
  `<extract>`, not on a worksheet

### Known gaps in filter extraction

- **Table-calculation filters** — Tableau renders these as `<encodings>`
  hide operations, not `<filter>` elements. Detecting them would
  require a different walk over `<encodings>/<hide-members>` etc.
- **Dashboard filter actions** — under `<dashboard>/<actions>`. Not
  extracted (these are interaction filters, not data filters).

## Operational notes

- **Tableau Cloud PATs are single-session.** Running two CLIs against
  the same site with the same PAT will 401 the first one. Queue
  inventory runs sequentially.
- **No checkpointing in `parse_workbook_xml.py`.** A killed
  `--all-workbooks` run loses all in-progress data. The other tools
  use `CheckpointedCsvWriter` and can resume.
- **gpg signing flakes** — local commits sometimes fail with "signing
  failed: Timeout" because gpg-agent's pinentry doesn't reach the
  TTY. Re-running the commit usually works.
