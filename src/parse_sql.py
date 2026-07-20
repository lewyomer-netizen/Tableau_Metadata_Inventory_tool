"""CLI: parse a SQL query and print the base tables it references.

Usage:
  python -m src.parse_sql --dialect snowflake "SELECT * FROM db.schema.t WHERE x=1"
  python -m src.parse_sql --dialect redshift --file query.sql
  cat query.sql | python -m src.parse_sql --dialect bigquery

Output:
  one resolved table per line as `catalog.schema.table` (parts may be empty),
  or a line on stderr starting with `FAILED:` plus exit code 1.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from src.sql_parser import DIALECT_MAP, parse_custom_sql


def main() -> int:
    dialects = sorted(set(DIALECT_MAP.keys()))
    parser = argparse.ArgumentParser(description="Extract base tables from a SQL query.")
    parser.add_argument("query", nargs="?", help="SQL query (or use --file or pipe via stdin)")
    parser.add_argument(
        "--dialect",
        default="",
        help=f"SQL dialect (one of: {', '.join(dialects)}). Empty = generic.",
    )
    parser.add_argument("--file", type=Path, help="Read query from file")
    args = parser.parse_args()

    if args.file:
        query = args.file.read_text()
    elif args.query:
        query = args.query
    elif not sys.stdin.isatty():
        query = sys.stdin.read()
    else:
        parser.error("provide a query, --file, or pipe via stdin")
        return 2

    status, value = parse_custom_sql(query, args.dialect)
    if status == "parsed":
        for catalog, schema, table in value:  # type: ignore[union-attr]
            name_parts = [part for part in (catalog, schema, table) if part]
            print(".".join(name_parts))
        return 0
    print(f"FAILED: {value}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
