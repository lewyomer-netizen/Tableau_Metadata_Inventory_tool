---
name: tableau-table-downstream
description: Given a specific database table (database/schema/name + connection type) and a Tableau site, find every workbook and datasource downstream of it — both direct references and Custom-SQL-mediated references (parsed via sqlglot so aliases and CTEs are handled). Invoke when the user wants impact analysis — "what breaks if I drop X", "which workbooks query Y", "downstream consumers of view Z" — typical questions during data-warehouse migrations or table deprecations.
---

# Tableau Table Downstream

Targeted impact-analysis CLI. Faster than the full inventory — answers a single
"who depends on this table?" question in seconds-to-a-minute. Pairs with the
broader `tableau-inventory-run` skill (which gives the upstream view: per-asset
dependencies).

## When invoked, do this

### 1. Identify the inputs from the user's message
- **`--site`** (required) — must be a key under `sites:` in `config.json`. Ask if unclear.
- **`--database`** — target database name (e.g. `dwh` for Redshift).
- **`--schema`** — target schema (e.g. `staging_subscriptions`).
- **`--table`** — target table or view name.
- **`--connection-type`** (recommended) — `redshift`, `snowflake`, `bigquery`, `postgres`,
  `mysql`, `tsql`, etc. Improves SQL-parsing accuracy and prunes unrelated CSQLs.

If the user gives a fully qualified name like `dwh.staging_subscriptions.my_view`, split it.

### 2. Verify config + venv
- Check `config.json` exists and the requested site is in it.
- Check `.venv/` exists. If not: `python -m venv .venv`, activate it
  (`source .venv/bin/activate` on macOS/Linux, `.venv\Scripts\activate` on
  Windows), then `pip install -r requirements.txt`.

### 3. Run
(With the venv active.)
```
python -m src.downstream \
  --site <SITE> \
  --database <DB> \
  --schema <SCHEMA> \
  --table <TABLE> \
  --connection-type <TYPE>
```

Stream stdout. The script prints:
- Phase 1 — direct DatabaseTable matches (count + per-table downstream).
- Phase 2 — CSQLs scanned, plus how many matched after parse-confirmation.
- Summary — totals by `match_type` and `downstream_kind`.
- Output CSV path.

### 4. Report to the user
- The CSV path (`output/{site}_downstream_table_<table-slug>_verbose_<utc>.csv`)
  and total downstream row count.
- Counts by **match_type** (`direct_table` vs `custom_sql`).
- Counts by **downstream_kind** (`workbook`, `embedded_datasource`, `published_datasource`).
- The most prominent affected workbooks (top 5 by name) so the user can spot-check.
- If any CSQL match shows `_match_via=substring_unparsed` (parser failed but text mentioned the
  table) — flag those for manual review; they're suggestive but not confirmed.

## How matching works (so you can answer follow-ups)

- **Direct match**: `databaseTables(filter: {name, schema})` -> post-filtered by
  `database.name` and `database.connectionType`. Then read each match's
  `downstreamWorkbooks` and `downstreamDatasources`.
- **Custom SQL match**:
  1. Paginate `customSQLTablesConnection` (entire site, but cheap — `query` text only).
  2. Substring pre-filter on the query text (case-insensitive) — skips CSQLs that obviously
     don't mention the table.
  3. Parse the survivors with `sqlglot` using the connection-type dialect.
  4. Confirm a (catalog, schema, table) tuple matches the target — CTEs are excluded,
     aliases unwrap. Empty parsed-catalog is treated as wildcard (Redshift commonly omits
     the database qualifier).
  5. Read the matched CSQL's `downstreamWorkbooks` and `downstreamDatasources`.

## Limits

- **Names are case-insensitive** in matching, but the GraphQL `databaseTables` filter is
  exact — if your target uses unusual casing, the direct phase may miss it. Try lowercased
  if a hit is expected but not found.
- **Empty CSQLs / DDL-only queries** parse-fail; if their text mentions the target they're
  flagged `_match_via=substring_unparsed` rather than dropped — review manually.
- The skill does NOT verify the table actually exists in the target database; it only checks
  Tableau's metadata graph. A typo'd table name will simply return zero results.
