---
name: tableau-fields-inventory
description: Inventory every Tableau field across all datasources on a site, including calc-field formulas, upstream-column mappings, and a usage_count joined from sheet-fields. Outputs {site}_inventory_fields_verbose_<utc>.csv, {site}_inventory_fields_deduped_<utc>.csv, and {site}_upstream_field-columns_verbose_<utc>.csv. Invoke when the user wants the field/calc-field layer of the inventory, dead-code analysis (which calc fields are unused), formula audit, or "if column X gets renamed, which fields break". Pairs with tableau-sheets-inventory — run that first so the usage_count column gets populated.
---

# Tableau Fields Inventory

Top-level paginated `fieldsConnection` walk that pulls every field on the
site — column-backed fields, calculated fields, and the 9 other Field
subtypes. Each row carries the field's formula (if calc), data type and
role (for ColumnField + CalculatedField), parent datasource info, and a
**`usage_count`** computed from how many sheets reference the field's id
(joined from the sheet-fields CSV produced by `tableau-sheets-inventory`).

## Prerequisite

**Run `tableau-sheets-inventory` first** to produce
`output/{site}_usage_sheet-fields_verbose_<utc>.csv`. Without it,
`usage_count` is 0 on every row and `is_used` is False — the
formula/column data is still correct, but you lose the
dead-code-detection signal.

## When invoked, do this

### 1. Verify config + venv
- `config.json` exists at the project root with the requested site.
- `.venv/` ready: `python -m venv .venv`, activate it
  (`source .venv/bin/activate` on macOS/Linux, `.venv\Scripts\activate` on
  Windows), then `pip install -r requirements.txt`.
- Check `output/` for the latest sheet-fields CSV. If absent, note that
  usage stats will be empty and offer to run sheets-inventory first.

### 2. Run
(With the venv active.)
```
python -m src.fields_inventory --site <SITE> [options]
```

Options:
- `--sheet-fields-csv PATH` — path to the sheet-fields CSV from
  `tableau-sheets-inventory` (`{site}_usage_sheet-fields_verbose_*.csv`).
  If omitted, the tool auto-picks the latest `tableau_sheet_fields_*.csv`
  in `output/`, so pass this explicitly to point at the current
  sheets-inventory output.
- `--no-resume` — ignore any existing checkpoint and start fresh.
- `--initial-page-size N` — pagination size (default 100; auto-halves on
  node-limit errors).

### 3. Report
- Total field count, count of fields that appeared in at least one sheet
  (`usage_count > 0`).
- Counts by `field_type` (`CalculatedField` is the audit target).
- Calc-field rows with `usage_count = 0` — strongest "safe to drop"
  signal.
- Output paths for all three CSVs (verbose + deduped fields, plus
  field-columns).

## CSV schemas

**`{site}_inventory_fields_verbose_<utc>.csv`** — one row per field:

| Column | Notes |
|---|---|
| site_name, extracted_at | Run metadata |
| field_id, field_name, fully_qualified_name | Identity |
| field_type | `ColumnField`, `CalculatedField`, `GroupField`, `BinField`, `CombinedField`, `CombinedSetField`, `HierarchyField`, `SetField`, `DatasourceField`, `AnalyticsField`, `LensField` |
| data_type, role | Populated only for ColumnField + CalculatedField |
| is_hidden, description | Author-set metadata |
| formula | Raw text — populated only for CalculatedField |
| datasource_kind | `embedded` or `published` |
| embedded_datasource_id, embedded_datasource_name | When `datasource_kind=embedded` |
| containing_workbook_luid, containing_workbook_name | When `datasource_kind=embedded` |
| published_datasource_luid, published_datasource_name | When `datasource_kind=published` |
| usage_count | Number of sheets that include this field_id (from sheet_fields) |
| is_used | `True` if usage_count > 0 |

A deduped companion, `{site}_inventory_fields_deduped_<utc>.csv`, collapses
to one row per `field_id` with the containing-workbook list aggregated.

**`{site}_upstream_field-columns_verbose_<utc>.csv`** — field × upstream column:

| Column |
|---|
| site_name, extracted_at, field_id |
| column_id, column_name |
| table_id, table_kind (`DatabaseTable` or `CustomSQLTable`) |
| schema, database_id, database_name, connection_type |

Join on `field_id` to traverse: "field X → which columns → which tables
→ which databases".

## Checkpoint / resume

Every 5 pages (~500 fields), rows append to `<final>.partial` and a
checkpoint records the latest cursor. If the run dies (auth timeout,
network glitch, Ctrl+C), re-running the same command resumes from the
saved cursor — no duplicate API calls and no lost work. `--no-resume`
forces a fresh start.

## Run-time

- ~91 000 fields on oldSite (probed). At 100/page, ~900 pages, ~1-2 s/page,
  so 15-30 min total. The checkpoint flush happens every 5 pages.
- `auth-refresh` is wired in: when Tableau Cloud's session times out
  mid-run, `query_with_retry` re-signs in once and continues. The 401
  that killed the earlier `--xml-fallback` run won't happen here.

## Audit patterns

- **Unused calc fields:** filter `field_type=CalculatedField AND
  usage_count=0`. These are calculations defined in a datasource that no
  sheet references — candidates for removal.
- **Formulas referencing a soon-renamed column:** grep / SQL the
  `formula` column for the column name. The matching calc fields are at
  risk when the underlying column gets renamed in the migration.
- **Impact of renaming column X:** join
  `{site}_upstream_field-columns_verbose_*.csv` on `column_name = 'X'` →
  `field_id` → `{site}_inventory_fields_verbose_*.csv` → `field_name` /
  `formula`. Then `{site}_usage_sheet-fields_verbose_*.csv` on `field_id` →
  `{site}_inventory_sheets_deduped_*.csv` for the sheets/dashboards affected.

## When NOT to invoke

- For asset/datasource/table lineage → `tableau-inventory-run`.
- For sheets / dashboards / visibility → `tableau-sheets-inventory`
  (which feeds usage_count here — run it first).
- For a single-table downstream check → `tableau-table-downstream`.
