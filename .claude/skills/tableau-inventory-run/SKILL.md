---
name: tableau-inventory-run
description: Run the multi-pass Tableau metadata extractor against the configured sites and emit a flat (site x asset x upstream_table) CSV. Invoke when the user asks to "run the Tableau inventory", "refresh the metadata dump", "extract Tableau metadata", or otherwise wants the inventory CSV regenerated.
---

# Tableau Inventory Run

Orchestrates the five-pass extractor in [src/main.py](../../../src/main.py). Defensive against
Metadata API node limits (adaptive page size, retries, per-item skip) and writes one row per
`(site x workbook|published_datasource x datasource x upstream_table)` to `output/`.

## When invoked, do this

### 1. Verify config
- Check that `config.json` exists at the project root.
- If missing: copy `config.example.json` to `config.json`, tell the user they need to fill in
  `pat_name` and `pat_secret` for each site, and **stop**. Do not proceed without real PATs.
- If present: confirm it has at least one entry under `sites` with non-empty `pat_secret`.

### 2. Verify the venv + deps
- If `.venv/` is missing at the project root, create it: `python -m venv .venv`
- Activate it: `source .venv/bin/activate` (macOS/Linux) or
  `.venv\Scripts\activate` (Windows).
- Install deps: `pip install -r requirements.txt` (the two dependencies are
  `tableauserverclient` and `sqlglot`).
- (If `python -c "import tableauserverclient, sqlglot"` fails, re-run install.)

### 3. Run the extractor
Always run as a module (not `python src/main.py`) so the package imports
resolve, with the venv active:

```
python -m src.main [--site SITE] [--names-csv PATH] [--xml-fallback]
```

- `--site SITE` — process only one site from `config.json` (default: all sites).
- `--names-csv PATH` — scope the run to a list of named assets. CSV columns:
  - `kind`: `workbook`, `published_datasource`, or `auto` (matches both)
  - `name`: required, case-insensitive
  - `project_path`: optional disambiguator. Prefix-from-root with subfolder match (same
    semantics as `project_filter`). Use full path (e.g. `Marketing / Q4 / 2025`) for
    precision; just the top folder works if names are unique within that subtree; leave
    blank if globally unique. **Last folder alone won't match** — must start at the root.
  - `link` (any header containing "link") — optional, passed through to a
    `matched_input_link` output column for human cross-reference.

  Composes with `project_filter`: an asset must pass both. With `--names-csv`, the
  output filenames gain a `_targeted` qualifier
  (`{site}_upstream_workbooks_verbose_targeted_<utc>.csv` and its `_deduped`
  companion) and rows gain `matched_input_name` + `matched_input_link`.

- `--xml-fallback` — for assets whose Metadata API lineage is empty (no upstream
  DBTables AND no upstream CSQLs), download the workbook (.twbx) or published
  datasource (.tdsx) and parse the inner XML to recover the table refs. Recovered
  rows get `lineage_source=xml_fallback`; everything else stays `metadata_api`.
  Adds significant per-gap latency (one download + parse per affected asset);
  best paired with `--names-csv` to bound the work. See the
  `tableau-parse-workbook-xml` skill for the standalone version.

The extractor prints per-pass progress to stdout. Stream it; don't suppress.

### 4. Report
After it exits, tell the user:
- Paths to the new CSVs — a verbose and a deduped file in `output/`
  (`{site}_upstream_workbooks_verbose_<utc>.csv` and
  `{site}_upstream_workbooks_deduped_<utc>.csv`; find the most recent). When
  `--site` is omitted the prefix is `multisite`.
- Total row count and per-site row counts (parse the `[<site>] emitted N rows` lines).
- Any GraphQL `errors:` lines that appeared on stderr — these usually indicate a per-item skip.
- Count of rows where `parse_status == failed` (custom-SQL queries the parser couldn't handle).

## Things to know (so you can answer follow-ups)

- **Five passes**: workbook list (paginated), per-embedded-DS, published-DS list (paginated) +
  per-published-DS tables, paginated top-level customSQLTablesConnection, in-memory sqlglot parse.
- **Project filter (optional, per-site)**: each site in `config.json` may include
  `project_filter: {include: [...], exclude: [...]}`. Patterns match by project path with
  implicit subfolder inclusion (`"Marketing"` matches `Marketing`, `Marketing/Q4`, etc.),
  case-insensitive. `include` is the allow-list; `exclude` is applied after. Empty/missing
  means "no filter." Filtering happens AFTER the cheap list passes so the heavy per-DS work
  only runs for kept assets.
- **Defensive**: page size halves on `nodeLimitExceeded`; transient errors retry 3x with
  exponential backoff; per-item failures log + skip; paginated-list failures abort.
- **Row grain**: denormalized. A workbook with N embedded DSes hitting M tables produces N*M
  rows for that workbook. Standalone published-DS rows are emitted for every published DS
  (regardless of workbook usage) so the inventory is complete.
- **Custom SQL**: parsed via [src/sql_parser.py](../../../src/sql_parser.py). Successful parses
  fan out into one row per resolved base table; failures keep the raw query in
  `custom_sql_query` and set `parse_status=failed` + `parse_error`.
- **Site name** (`site_name` column) is whichever key was used in `config.json` under `sites`
  — make sure that matches how the user refers to the site (oldSite vs OMERLE during the migration).
- **Secrets** live in `config.json`, which is gitignored. Never echo `pat_secret` back to the
  user, never commit `config.json`, never paste it into a tool result message you didn't author.

## When NOT to invoke this skill

- User wants to parse a single SQL query without running the full extractor → use the
  `tableau-parse-custom-sql` skill instead.
- User wants to compare two existing CSVs (oldSite vs OMERLE diff) → that's a separate analysis task,
  not this skill.
