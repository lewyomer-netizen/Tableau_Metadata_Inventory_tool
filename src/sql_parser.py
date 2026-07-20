"""sqlglot wrapper: extract the base tables referenced by a SQL query.

Used by both the inventory extractor (src/main.py) and the standalone
parse_sql CLI (src/parse_sql.py).
"""
from __future__ import annotations

import re

import sqlglot
from sqlglot import exp


# sqlglot's Snowflake dialect treats certain words as reserved keywords even
# though Snowflake itself accepts them as identifiers. Real-world Tableau
# Custom SQL on Snowflake uses these as table names freely. We pre-quote each
# bare occurrence so sqlglot parses them as identifiers. Keep the list narrow
# (only words confirmed to fail with the parser-but-not-Snowflake mismatch);
# wrong-listing here would silently mangle a legit keyword usage.
_SNOWFLAKE_RESCUE_IDENTIFIERS = {
    "RETURNING",
}

# Maps a Tableau connection type to the dialect name sqlglot expects.
DIALECT_MAP = {
    "snowflake": "snowflake",
    "redshift": "redshift",
    "bigquery": "bigquery",
    "postgres": "postgres",
    "postgresql": "postgres",
    "mysql": "mysql",
    "sqlserver": "tsql",
    "mssql": "tsql",
    "athena": "athena",
    "presto": "presto",
    "trino": "trino",
    "oracle": "oracle",
    "databricks": "databricks",
    "spark": "spark",
}


def _preprocess_for_dialect(query: str, dialect: str | None) -> str:
    """Apply dialect-specific lexical workarounds before parsing."""
    if dialect == "snowflake" and query:
        for keyword in _SNOWFLAKE_RESCUE_IDENTIFIERS:
            # Match the bare identifier (case-insensitive). Skip when already
            # quoted (preceded by ", surrounded by word chars, or qualified
            # with following word chars). Preserve original casing inside the
            # added quotes.
            pattern = r'(?<!["\w])\b(' + keyword + r')\b(?![\w"])'
            query = re.sub(pattern, lambda match: f'"{match.group(1)}"', query, flags=re.IGNORECASE)
    return query


def parse_custom_sql(
    query: str, connection_type: str
) -> tuple[str, list[tuple[str, str, str]] | str]:
    """Return ('parsed', [(catalog, schema, table), ...]) or ('failed', error_msg).

    CTE names are excluded. Aliases unwrap to their underlying tables. Subquery-derived
    tables (e.g. `FROM (SELECT ...) sub`) don't appear in the output — only base tables do.
    """
    if not query or not query.strip():
        return "failed", "empty query"
    dialect = DIALECT_MAP.get((connection_type or "").lower())
    query = _preprocess_for_dialect(query, dialect)
    try:
        statements = sqlglot.parse(query, read=dialect)
    except sqlglot.errors.ParseError as exc:
        return "failed", f"parse error: {exc}"
    except Exception as exc:
        return "failed", f"unexpected parser error: {exc}"

    if not statements:
        return "failed", "no parse output"

    # Collect CTE names first so we can exclude them from the base-table list.
    cte_names: set[str] = set()
    for statement in statements:
        if statement is None:
            continue
        for cte in statement.find_all(exp.CTE):
            cte_name = cte.alias_or_name
            if cte_name:
                cte_names.add(cte_name.lower())

    seen_keys: set[tuple[str, str, str]] = set()
    tables: list[tuple[str, str, str]] = []
    for statement in statements:
        if statement is None:
            continue
        for table in statement.find_all(exp.Table):
            table_name = table.name
            if not table_name or table_name.lower() in cte_names:
                continue
            catalog = table.catalog or ""
            schema = table.db or ""
            dedupe_key = (catalog.lower(), schema.lower(), table_name.lower())
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)
            tables.append((catalog, schema, table_name))

    if not tables:
        return "failed", "no base tables found"
    return "parsed", tables
