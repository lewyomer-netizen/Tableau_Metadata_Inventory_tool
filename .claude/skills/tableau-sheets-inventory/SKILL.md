---
name: tableau-sheets-inventory
description: Inventory all Tableau sheets (worksheets + dashboards) across a site, with their parent workbook, contained-in-dashboards, parent datasources, upstream-field/table counts, and an is_visible flag derived from the workbook XML's <windows> element. Outputs {site}_inventory_sheets_deduped_<utc>.csv and {site}_usage_sheet-fields_verbose_<utc>.csv. Invoke when the user wants the worksheet/dashboard layer of the inventory, "which sheets are hidden", "which dashboards exist per workbook", or sheet-level dependency analysis (paired with tableau-inventory-run for the asset/datasource/table layer).
---

# Tableau Sheets Inventory

Two paginated Metadata API passes (worksheets via `sheetsConnection`,
dashboards via `dashboardsConnection`) plus an optional XML pass per
workbook that derives `is_visible` from `<windows>`.

## When invoked, do this

### 1. Verify config + venv
- `config.json` exists at project root with the requested site.
- `.venv/` ready: `python -m venv .venv`, activate it
  (`source .venv/bin/activate` on macOS/Linux, `.venv\Scripts\activate` on
  Windows), then `pip install -r requirements.txt`.

### 2. Run
(With the venv active.)
```
python -m src.sheets_inventory --site <SITE> [options]
```

Options:
- `--names-csv PATH` — scope to a list of workbooks (same CSV shape as
  `tableau-inventory-run` accepts: kind/name/project_path).
- `--no-visibility` — skip the workbook XML download pass. Much faster
  (no 600+ downloads), but `is_visible` stays empty.

### 3. Report
- Row counts for both CSVs (worksheets + dashboards combined in
  `{site}_inventory_sheets_deduped_*.csv`; per-field rows in
  `{site}_usage_sheet-fields_verbose_*.csv`).
- Count of `is_visible=False` (hidden) entries — typically a useful audit
  signal for "which sheets did the workbook author hide in nav?".
- Path to both files.

## CSV schemas

**`{site}_inventory_sheets_deduped_<utc>.csv`** — one row per worksheet OR dashboard:

| Column | Notes |
|---|---|
| site_name, extracted_at | Run metadata |
| workbook_luid, workbook_name, workbook_project_path | Parent workbook |
| sheet_kind | `worksheet` or `dashboard` |
| sheet_id, sheet_luid, sheet_name, sheet_path | Sheet identity |
| sheet_created_at, sheet_updated_at | Timestamps (ISO 8601) |
| contained_in_dashboards | Worksheets only; `;`-joined dashboard names |
| contains_sheets | Dashboards only; `;`-joined member sheet names |
| parent_embedded_datasource_ids | Worksheets only; `;`-joined EDS ids |
| upstream_field_count, upstream_table_count | Worksheets only |
| is_visible | `True` / `False` / empty (when `--no-visibility`) |

**`{site}_usage_sheet-fields_verbose_<utc>.csv`** — sheet × field join (slim):

| Column |
|---|
| site_name, extracted_at, workbook_luid |
| sheet_id, sheet_name |
| field_id, field_name, field_type |

Join to `{site}_inventory_fields_verbose_*.csv` (from
`tableau-fields-inventory`) on `field_id` to get formulas / data types /
usage counts.

## How `is_visible` is derived

Tableau Metadata API doesn't expose worksheet/dashboard visibility
directly. We download each workbook's `.twb`/`.twbx`, parse the
`<windows>` element — every window listed there is visible in the
workbook navigation. Sheets/dashboards defined in the workbook but absent
from `<windows>` have been hidden by the author (the "Hide Sheet" UI
action). The flag is the result of that membership check.

Caveat: hidden worksheets that are referenced by a dashboard are still
reachable from the dashboard view; "hidden" here means "not in the tab
list at the bottom of the workbook", not "unreachable".

## Run-time

| Workload | Time |
|---|---|
| sheetsConnection paginated (~13k on oldSite) | ~5 min |
| dashboardsConnection (~3k on oldSite) | ~1 min |
| Workbook XML pass (660 downloads × ~2s each) | ~20 min |
| **Total with `--no-visibility`** | **~6 min** |
| **Total with default visibility ON** | **~26 min** |

## When NOT to invoke

- For asset/datasource/table lineage → `tableau-inventory-run`.
- For field-level details (formulas, calc fields, usage counts) →
  `tableau-fields-inventory`.
- For a specific table's downstream consumers → `tableau-table-downstream`.
