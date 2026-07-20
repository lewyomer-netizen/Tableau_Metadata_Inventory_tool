---
name: tableau-parse-workbook-xml
description: Download a Tableau workbook (.twb/.twbx) or published datasource (.tds/.tdsx) and parse the inner XML to extract every upstream table reference, including those Tableau's Metadata API failed to index. Invoke when a workbook's lineage is missing from the Metadata API ("upstreamTables came back empty"), or when the user wants ground-truth dependencies straight from the file. Custom SQL inside the XML goes through sqlglot the same way as the Metadata-API CSQL path.
---

# Tableau Parse Workbook XML

Fallback / ground-truth tool for asset lineage. The Tableau Metadata API often
returns empty `upstreamTables` for workbooks/datasources whose extracts haven't
been re-indexed since publication, or whose connector type isn't fully
resolved. The workbook XML inside the downloaded file always has the actual
table references the asset uses — we walk it directly.

## When invoked, do this

### 1. Identify the inputs
- **`--site`** (required unless `--file`) — site key from `config.json`.
- **One of:**
  - `--names-csv PATH` — CSV with columns `kind, name, project_path[, link]`.
    `kind` is `workbook` or `published_datasource` (or `auto` to try both).
    Both kinds are downloaded + parsed in one run.
  - `--workbook-luid LUID` (repeatable) — ad-hoc workbook lookup.
  - `--datasource-luid LUID` (repeatable) — ad-hoc published-datasource lookup.
  - `--file PATH` — local `.twb` / `.twbx` / `.tds` / `.tdsx` (extension auto-detected).
    Skips Tableau sign-in entirely.

### 2. Verify config + venv (only when not using --file)
- `config.json` must have the requested `--site` under `sites`.
- `.venv/` ready: `python -m venv .venv`, activate it
  (`source .venv/bin/activate` on macOS/Linux, `.venv\Scripts\activate` on
  Windows), then `pip install -r requirements.txt`.

Other options:
- `--no-filters` — skip filter extraction (by default the run also writes the
  two filter CSVs described below alongside the lineage output).

### 3. Run
(With the venv active.)
```
python -m src.parse_workbook_xml \
  --site <SITE> --names-csv <PATH>
```

Stream stdout. The script prints per-target download + parse progress, then a
`Summary` block (rows, by-kind counts) and the output CSV path.

### 4. Report
- Output CSV path (in `output/{site}_upstream_workbooks-xml_verbose_<utc>.csv`).
  Unless `--no-filters` was passed, also
  `{site}_inventory_filters_verbose_<utc>.csv` and
  `{site}_inventory_filters_deduped_<utc>.csv` (see the README's "Filter
  Extraction" section).
- Number of targets resolved + downloaded; any download/parse failures.
- Per-asset table count + the connection classes detected (snowflake, redshift, etc.).
- Any rows where `kind=custom_sql_unparsed` — sqlglot couldn't parse the Custom SQL;
  flag them so the user can review the raw `custom_sql` text manually.

## What gets written to disk

- **`temp/`** at the repo root holds the downloaded `.twbx` / `.tdsx` files.
  Gitignored. Inspect them by hand if needed; they accumulate across runs (no
  auto-cleanup). Safe to delete the directory whenever you want.
- **`output/{site}_upstream_workbooks-xml_verbose_<utc>.csv`** — flat row per
  (asset, datasource, resolved table).

## Output schema notes

Each row carries:
- `asset_kind` (`workbook` | `published_datasource`), `asset_luid`, `asset_name`,
  `asset_project_path` — the target.
- `datasource_name`, `connection_class` — the inner datasource and its connector.
- `kind` — `table` (direct ref), `custom_sql_parsed` (one row per resolved base
  table from a Custom SQL block), `custom_sql_unparsed` (one fallback row when
  sqlglot can't parse — preserves raw `custom_sql` and `parse_error`).
- `database`, `schema`, `table`, `table_full_name` — fully qualified ref.
- `raw_table_attr` — Tableau's bracket-quoted form (`[db].[schema].[table]`) when relevant.
- `matched_input_name`, `matched_input_link` — which CSV row pulled this asset in.

## How parsing works (so you can answer follow-ups)

1. **Download** via TSC: `server.workbooks.download` or `server.datasources.download`
   with `include_extract=False` so we skip the bulky extract data and just get
   the metadata XML.
2. **Unpack** if `.twbx` / `.tdsx` (zipfile → inner `.twb` / `.tds`).
3. **Walk every `<datasource>`** element in the XML. Each has zero or more
   `<named-connection>` blocks (federated datasource → multiple inner
   connections, each with a `class` and `dbname`).
4. **Walk every `<relation>`** element under each datasource:
   - `type="table"` → parse `table="[db].[schema].[table]"` (bracket-aware
     splitter that tolerates dots inside identifiers). If the table attr only
     gives `[schema].[table]`, fall back to the connection's `dbname`.
   - `type="text"` → run the SQL through `sql_parser.parse_custom_sql` (sqlglot)
     using the connection class as dialect. Each resolved (catalog, schema,
     table) triple becomes one row; CTEs are excluded; aliases unwrap.
   - `type="join"` / `type="union"` → ET.iter() visits their nested `<relation>`
     children automatically, so they get walked too without us writing a
     recursion.

## Limits

- **Names with trailing whitespace** in the workbook list won't match — the
  loader strips both sides. Tableau itself sometimes has trailing spaces in
  asset names (we saw it on `Chargebacks Dashboard - New `).
- **Federated datasources** with a relation pointing at a non-listed
  named-connection fall back to no connection class — sqlglot will use generic
  parsing, which may fail on dialect-specific constructs.
- **Tableau parameter syntax** (`<Parameters.X>`) inside Custom SQL frequently
  defeats sqlglot. Such rows surface as `kind=custom_sql_unparsed` rather than
  being dropped — manual review of the raw `custom_sql` is the workaround.
- **The script does NOT verify the table actually exists** in the target
  database. It only reads what the workbook XML says.

## When to use this vs. the inventory tool

- **`tableau-inventory-run`** — the fast path. Uses Metadata API. Use when
  lineage indexing on the Tableau side is healthy.
- **This skill** — when Metadata API returns empty lineage for specific assets,
  or when you need ground truth from the file rather than the indexed view.
- **`tableau-inventory-run --xml-fallback`** — runs the full inventory and
  automatically downloads + parses the XML for any asset that came back empty
  from Metadata API. Best of both, at the cost of extra time per gap.
