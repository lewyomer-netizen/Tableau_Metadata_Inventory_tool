# Copilot instructions — Tableau Metadata Inventory

Workspace-specific guidance for AI coding assistants. Keep suggestions consistent
with the README and the skills under `.claude/skills/`.

## What this project is

A Python toolkit that inventories a Tableau Cloud site for a migration from one
site (`oldSite`) to another (`OMERLE`). It extracts upstream lineage
(workbooks → datasources → tables), downstream impact (tables → consumers),
fields/calculations, sheets, dashboards, filters, and parameters — using a mix
of the Tableau Metadata API (GraphQL) and direct workbook XML parsing. Output is
flat CSVs written to `output/`.

## Layout

- `src/` — one module per tool, each runnable as `python -m src.<module>`.
  Key entrypoints: `main` (upstream lineage), `downstream`, `sheets_inventory`,
  `fields_inventory`, `field_lineage`, `parse_workbook_xml`,
  `parameters_inventory`, `connection_inventory` / `connection_inventory_api`,
  `parse_sql`, `probe`, `viewer_server`.
- `.claude/skills/` — task-oriented skill docs; consult the matching skill before
  changing a tool's behavior or documentation.
- `config.json` — per-site credentials and settings (gitignored; template is
  `config.example.json`).
- `output/` — generated CSVs. `temp/` — cached workbook downloads (gitignored).

## Setup

Requires Python 3.8+. Only two third-party dependencies:
`tableauserverclient` and `sqlglot` (see `requirements.txt`). Cross-platform
(Windows and macOS/Linux):

```
python -m venv .venv
# macOS/Linux:  source .venv/bin/activate
# Windows:      .venv\Scripts\activate
pip install -r requirements.txt
```

Copy `config.example.json` to `config.json` and fill in `pat_name` /
`pat_secret` for each site before running anything that hits Tableau.

## Conventions

- **Always run tools as modules** (`python -m src.main`), never
  `python src/main.py` — the package-relative imports depend on it.
- **Output filenames** follow `{site}_{intent}_{layer}_{variant}[_{qualifier}]_{timestamp}.csv`
  (e.g. `oldSite_upstream_workbooks_verbose_<utc>.csv`). Match this pattern when
  adding new outputs; see the README's "CSV naming convention" table.
- **Site keys** (`oldSite`, `OMERLE`) come from the `sites` map in `config.json`
  and appear verbatim in the `site_name` column and output filenames.
- **Secrets** live only in `config.json`. Never echo `pat_secret`, never commit
  `config.json`, and don't hard-code credentials.
- **SQL parsing** goes through `sqlglot` (`src/sql_parser.py` / `src/parse_sql.py`):
  CTEs are excluded and aliases unwrap. Prefer reusing it over ad-hoc parsing.
- Standard library elsewhere; avoid adding dependencies beyond the two above
  without a clear need.
