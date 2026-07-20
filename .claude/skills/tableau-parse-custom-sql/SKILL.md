---
name: tableau-parse-custom-sql
description: Parse a SQL query (typically Tableau Custom SQL) and extract the base table names it references — CTEs and aliases excluded, subquery-derived tables ignored. Invoke when the user pastes a SQL query and asks "what tables does this hit", "extract the underlying tables", "parse this Custom SQL", or wants to audit Custom SQL dependencies without running the whole inventory.
---

# Tableau Parse Custom SQL

Standalone wrapper around the sqlglot-based parser at [src/sql_parser.py](../../../src/sql_parser.py).
Useful for one-off "what tables does this Custom SQL block actually depend on?" questions
without needing to run the full multi-pass inventory.

## When invoked, do this

### 1. Identify the inputs
- **Query**: from the user's message, a file they referenced, or stdin if piped in.
- **Dialect**: from the connection type (snowflake / redshift / bigquery / postgres / mysql /
  tsql / athena / presto / trino / oracle / databricks / spark). If the user doesn't say,
  ask — wrong dialect can cause spurious parse failures (e.g., Snowflake's `QUALIFY` won't
  parse as standard postgres).

### 2. Run the CLI
The CLI is a Python module — run it as `python -m src.parse_sql`, never `python src/parse_sql.py`.

Run with the virtualenv active. For short queries, pass inline:
```
python -m src.parse_sql --dialect <dialect> "<query>"
```

For multi-line queries with quotes, use `--file`:
```
python -m src.parse_sql --dialect <dialect> --file query.sql
```

Or stdin:
```
cat query.sql | python -m src.parse_sql --dialect <dialect>
```

(If `.venv/` doesn't exist yet, set it up: `python -m venv .venv`, activate it
— `source .venv/bin/activate` on macOS/Linux, `.venv\Scripts\activate` on
Windows — then `pip install -r requirements.txt`.)

### 3. Interpret output
- **Success** (exit 0): one line per resolved table, formatted as `catalog.schema.table`.
  Empty parts are dropped, so `db.schema.t` and `schema.t` and `t` all show up cleanly.
- **Failure** (exit 1): a line on stderr starting with `FAILED:` and the reason
  (`parse error: ...`, `no base tables found`, `empty query`, etc.).

Report results to the user as a clean list of tables (or the failure reason). Don't echo the
raw CLI noise unless they ask.

## What the parser handles

- **CTEs are excluded**: a `WITH foo AS (SELECT * FROM real_table) SELECT * FROM foo` returns
  `real_table`, not `foo`.
- **Aliases unwrap**: `FROM real_table AS t` returns `real_table`, not `t`.
- **Subquery aliases ignored**: `FROM (SELECT * FROM x) AS sub` returns `x` only.
- **Multi-statement queries**: parsed as a list; tables from each are merged and deduped.
- **Multiple dialects**: see DIALECT_MAP in [src/sql_parser.py](../../../src/sql_parser.py)
  for the full list.

## Limits

- The parser only knows what's in the SQL text. It can't tell you which Tableau workbook /
  datasource the SQL came from — for that, run the full `tableau-inventory-run` skill.
- It doesn't validate that the tables actually exist in the target database; only that they
  are referenced syntactically.
- Tableau-specific parameter syntax (`<Parameters.X>`) may cause parse failures depending on
  the dialect. If you hit one, strip parameters and retry, or report the failure verbatim.
