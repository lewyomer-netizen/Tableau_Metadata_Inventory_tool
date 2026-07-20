"""One-shot backfill: resolve table_id → table_name + table_full_name via the
Metadata API and patch an existing tableau_field_columns_*.csv (or its
newer name `{site}_upstream_field-columns_verbose_*.csv`) in place.

Why: the original fields_inventory query only requested `id` on
DatabaseTable, so the field_columns CSV has table_id (UUID) but no
human-readable table name. Downstream consumers (field_lineage.py's
`table_downstream` view) inherited the gap. The source query has been
fixed; this script backfills CSVs from the pre-fix runs.

Usage:
    python -m src.enrich_table_names --site oldSite
        (auto-picks the freshest field_columns CSV in output/, queries the
         distinct table_ids in batches of 200, writes a sibling CSV with
         `_enriched_<ts>.csv` suffix)
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from src.tableau_client import query_with_retry, safe_signin, signin_for_site

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"
OUTPUT_DIR = ROOT / "output"

BATCH_SIZE = 200

TABLES_QUERY = """
query($ids: [ID]) {
  databaseTables(filter: {idWithin: $ids}) {
    id
    name
    fullName
    schema
    database { name connectionType }
  }
}
"""

# CustomSQLTable IDs aren't returned by databaseTables — different concrete type
# in the Tableau API. Same idWithin filter syntax though.
CSQL_QUERY = """
query($ids: [ID]) {
  customSQLTables(filter: {idWithin: $ids}) {
    id
    name
    database { name connectionType }
  }
}
"""


def _pick_freshest(patterns: list[str]) -> Path | None:
    """Return the most recently modified file matching the first pattern that
    matches anything in OUTPUT_DIR, or None when no pattern matches."""
    for pattern in patterns:
        candidates = sorted(OUTPUT_DIR.glob(pattern),
                            key=lambda path: path.stat().st_mtime, reverse=True)
        if candidates:
            return candidates[0]
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--site", required=True, help="Site key from config.json")
    parser.add_argument("--input", type=Path,
                        help="Path to field_columns CSV (default: freshest in output/).")
    args = parser.parse_args()

    config = json.loads(CONFIG_PATH.read_text())
    input_path = args.input or _pick_freshest([
        f"{args.site}_upstream_field-columns_verbose_*.csv",
        "tableau_field_columns_*.csv",
    ])
    if not input_path or not input_path.exists():
        print("no field_columns CSV found in output/", file=sys.stderr)
        return 2
    print(f"input: {input_path.name}", flush=True)

    # Load every row and collect the distinct table_ids that lack a name.
    rows: list[dict] = []
    need_resolution: set[str] = set()
    with input_path.open(newline="", encoding="utf-8") as csv_file:
        reader = csv.DictReader(csv_file)
        input_fieldnames = list(reader.fieldnames or [])
        for row in reader:
            rows.append(row)
            table_id = row.get("table_id") or ""
            existing_name = row.get("table_name") or ""
            if table_id and not existing_name:
                need_resolution.add(table_id)
    print(f"{len(rows):,} rows; {len(need_resolution):,} distinct table_ids "
          f"missing a name", flush=True)

    output_fieldnames = list(input_fieldnames)
    for column in ("table_name", "table_full_name"):
        if column not in output_fieldnames:
            output_fieldnames.append(column)

    if not need_resolution:
        # Already enriched — copy + add empty columns just for schema parity.
        print("nothing to resolve; CSV already has table_name populated", flush=True)
        return 0

    # Resolve via batched API calls. Two passes: DatabaseTable first, then
    # CustomSQLTable for whatever IDs the first pass didn't match (different
    # GraphQL type, different root field).
    name_by_id: dict[str, dict] = {}
    server, auth = signin_for_site(config, args.site)
    ids = sorted(need_resolution)
    print(f"resolving {len(ids):,} table_ids in batches of {BATCH_SIZE}...", flush=True)
    with safe_signin(server, auth):
        # ----- Pass 1: DatabaseTable -----
        for batch_start in range(0, len(ids), BATCH_SIZE):
            batch = ids[batch_start:batch_start + BATCH_SIZE]
            result = query_with_retry(server, auth, TABLES_QUERY, {"ids": batch})
            if result.get("errors"):
                print(f"  databaseTables batch {batch_start // BATCH_SIZE + 1} errors: "
                      f"{result['errors']}", file=sys.stderr)
                continue
            tables = (result.get("data") or {}).get("databaseTables") or []
            for table in tables:
                name_by_id[table["id"]] = {
                    "table_name": table.get("name") or "",
                    "table_full_name": table.get("fullName") or "",
                }
            print(f"  databaseTables batch {batch_start // BATCH_SIZE + 1}: "
                  f"{len(tables)} resolved / {len(batch)} requested "
                  f"(running total: {len(name_by_id):,})", flush=True)

        # ----- Pass 2: CustomSQLTable for the leftovers -----
        unresolved_ids = [table_id for table_id in ids if table_id not in name_by_id]
        if unresolved_ids:
            print(f"\npass 2: {len(unresolved_ids):,} ids unresolved by databaseTables — "
                  f"trying customSQLTables...", flush=True)
            for batch_start in range(0, len(unresolved_ids), BATCH_SIZE):
                batch = unresolved_ids[batch_start:batch_start + BATCH_SIZE]
                result = query_with_retry(server, auth, CSQL_QUERY, {"ids": batch})
                if result.get("errors"):
                    print(f"  customSQLTables batch {batch_start // BATCH_SIZE + 1} errors: "
                          f"{result['errors']}", file=sys.stderr)
                    continue
                tables = (result.get("data") or {}).get("customSQLTables") or []
                for table in tables:
                    # CustomSQLTable has no `fullName` — synthesize a label so
                    # the downstream CSVs are uniform. Format mirrors what XML
                    # parsers use: `<db>.<custom-sql-name>`.
                    database = table.get("database") or {}
                    full_name = f"{database.get('name','')}.{table.get('name','')}".strip(".")
                    name_by_id[table["id"]] = {
                        "table_name": table.get("name") or "",
                        "table_full_name": full_name,
                    }
                print(f"  customSQLTables batch {batch_start // BATCH_SIZE + 1}: "
                      f"{len(tables)} resolved / {len(batch)} requested "
                      f"(running total: {len(name_by_id):,})", flush=True)

    print(f"\nresolved {len(name_by_id):,} of {len(need_resolution):,} table_ids "
          f"({100 * len(name_by_id) / max(1, len(need_resolution)):.1f}%)", flush=True)

    # Write the enriched CSV.
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    output_path = OUTPUT_DIR / f"{args.site}_upstream_field-columns_verbose_enriched_{timestamp}.csv"
    with output_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=output_fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            table_id = row.get("table_id") or ""
            resolved = name_by_id.get(table_id, {})
            row["table_name"] = row.get("table_name") or resolved.get("table_name", "")
            row["table_full_name"] = row.get("table_full_name") or resolved.get("table_full_name", "")
            writer.writerow(row)
    print(f"wrote {len(rows):,} rows -> {output_path.name}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
