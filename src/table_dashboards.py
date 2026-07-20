"""Given a specific table (database / schema / name), query the Metadata API
for the workbooks, dashboards, and sheets downstream of it.

Uses `databaseTables(filter: ...).downstreamDashboards / downstreamSheets /
downstreamWorkbooks` directly — no inventory CSVs needed.

Usage:
    python -m src.table_dashboards --site oldSite \\
        --schema reports_braze \\
        --table rpt_braze_pp__referrals_campaigns_results

    # Optional: filter by database name + connection type for precision
    python -m src.table_dashboards --site oldSite \\
        --database dwh --schema reports_braze \\
        --table rpt_braze_pp__referrals_campaigns_results \\
        --connection-type redshift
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


TABLE_QUERY = """
query($name: String!) {
  databaseTables(filter: {name: $name}) {
    id
    name
    fullName
    schema
    database { name connectionType }
    downstreamWorkbooks { id luid name projectName owner { name email } }
    downstreamSheets    { id name workbook { luid name projectName } }
    downstreamDashboards{ id name workbook { luid name projectName } }
  }
}
"""


COLUMNS = [
    "site_name", "extracted_at",
    "connection_type", "database_name", "schema", "table_name", "table_full_name",
    "downstream_kind",          # workbook | sheet | dashboard
    "downstream_id",
    "downstream_luid",
    "downstream_name",
    "containing_workbook_luid", # for sheet/dashboard rows, the parent workbook
    "containing_workbook_name",
    "containing_workbook_project_path",
    "owner_name", "owner_email",
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--site", required=True)
    parser.add_argument("--table", required=True, help="Table name (without database/schema).")
    parser.add_argument("--schema", help="Optional schema filter for disambiguation.")
    parser.add_argument("--database", help="Optional database filter for disambiguation.")
    parser.add_argument("--connection-type", dest="connection_type",
                        help="Optional connection_type filter (redshift, snowflake, …).")
    args = parser.parse_args()

    cfg = json.loads(CONFIG_PATH.read_text())
    extracted_at = datetime.now(timezone.utc).isoformat()

    server, auth = signin_for_site(cfg, args.site)
    with safe_signin(server, auth):
        print(f"[{args.site}] querying databaseTables(filter: {{name: {args.table!r}}})...",
              flush=True)
        result = query_with_retry(server, auth, TABLE_QUERY, {"name": args.table})
        if result.get("errors"):
            print(f"errors: {result['errors']}", file=sys.stderr)
            return 2
        tables = (result.get("data") or {}).get("databaseTables") or []
        # Client-side filter for schema/database/connection_type — Tableau's
        # `databaseTables` filter only supports `name` by itself.
        matching_tables = []
        for table in tables:
            database = table.get("database") or {}
            if args.schema and (table.get("schema") or "") != args.schema:
                continue
            if args.database and (database.get("name") or "") != args.database:
                continue
            if args.connection_type and (database.get("connectionType") or "").lower() != args.connection_type.lower():
                continue
            matching_tables.append(table)
        print(f"  {len(tables)} matching table(s) by name; {len(matching_tables)} after schema/db/connection filters",
              flush=True)
        if not matching_tables:
            print("nothing matched — try widening the filters or omitting --schema/--database/--connection-type",
                  file=sys.stderr)
            return 1

        rows: list[dict] = []
        for table in matching_tables:
            database = table.get("database") or {}
            base_row = {
                "site_name": args.site,
                "extracted_at": extracted_at,
                "connection_type": (database.get("connectionType") or "").lower(),
                "database_name": database.get("name") or "",
                "schema": table.get("schema") or "",
                "table_name": table.get("name") or "",
                "table_full_name": table.get("fullName") or "",
            }
            # downstreamWorkbooks
            for downstream_workbook in (table.get("downstreamWorkbooks") or []):
                owner = downstream_workbook.get("owner") or {}
                rows.append({
                    **base_row,
                    "downstream_kind": "workbook",
                    "downstream_id": downstream_workbook.get("id") or "",
                    "downstream_luid": downstream_workbook.get("luid") or "",
                    "downstream_name": downstream_workbook.get("name") or "",
                    "containing_workbook_luid": downstream_workbook.get("luid") or "",
                    "containing_workbook_name": downstream_workbook.get("name") or "",
                    "containing_workbook_project_path": downstream_workbook.get("projectName") or "",
                    "owner_name": owner.get("name") or "",
                    "owner_email": owner.get("email") or "",
                })
            for downstream_sheet in (table.get("downstreamSheets") or []):
                workbook = downstream_sheet.get("workbook") or {}
                rows.append({
                    **base_row,
                    "downstream_kind": "sheet",
                    "downstream_id": downstream_sheet.get("id") or "",
                    "downstream_luid": "",
                    "downstream_name": downstream_sheet.get("name") or "",
                    "containing_workbook_luid": workbook.get("luid") or "",
                    "containing_workbook_name": workbook.get("name") or "",
                    "containing_workbook_project_path": workbook.get("projectName") or "",
                    "owner_name": "",
                    "owner_email": "",
                })
            for downstream_dashboard in (table.get("downstreamDashboards") or []):
                workbook = downstream_dashboard.get("workbook") or {}
                rows.append({
                    **base_row,
                    "downstream_kind": "dashboard",
                    "downstream_id": downstream_dashboard.get("id") or "",
                    "downstream_luid": "",
                    "downstream_name": downstream_dashboard.get("name") or "",
                    "containing_workbook_luid": workbook.get("luid") or "",
                    "containing_workbook_name": workbook.get("name") or "",
                    "containing_workbook_project_path": workbook.get("projectName") or "",
                    "owner_name": "",
                    "owner_email": "",
                })

    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    slug = args.table.lower().replace(" ", "_").replace("/", "_")
    out_path = OUTPUT_DIR / f"{args.site}_downstream_table-{slug}_verbose_{stamp}.csv"
    with out_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print(f"\nwrote {len(rows):,} rows -> {out_path.name}", flush=True)

    # Summary breakdown
    from collections import Counter
    counts_by_kind = Counter(row["downstream_kind"] for row in rows)
    print(f"  by kind: {dict(counts_by_kind)}")
    dashboard_rows = [row for row in rows if row["downstream_kind"] == "dashboard"]
    if dashboard_rows:
        print(f"\n  dashboards downstream of {args.table}:")
        for dashboard_row in dashboard_rows:
            print(f"    · {dashboard_row['downstream_name']:55s}  workbook: {dashboard_row['containing_workbook_name']!r} ({dashboard_row['containing_workbook_project_path']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
