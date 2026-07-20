"""Find all Tableau assets downstream of a specific database table.

Given a target (database, schema, table[, connection_type]) and a site, returns
workbooks and datasources (embedded + published) that reference the table either:

  * directly via Tableau's DatabaseTable -> downstreamWorkbooks / downstreamDatasources, or
  * indirectly through a Custom SQL block whose query (parsed by sqlglot, with CTEs and
    aliases handled) resolves to the target table.

Output: structured stdout summary + flat CSV at output/downstream_<table>_<utc>.csv.

Usage:
    python -m src.downstream \
        --site oldSite \
        --database dwh \
        --schema staging_subscriptions \
        --table report_fp_and_a__daily_summary_for_consolidation \
        --connection-type redshift
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import tableauserverclient as TSC

from src.main import paginate_adaptive, query_with_retry
from src.sql_parser import parse_custom_sql

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"
OUTPUT_DIR = ROOT / "output"


# --------------------------------------------------------------------------- #
# GraphQL queries
# --------------------------------------------------------------------------- #

# downstreamDatasources is [PublishedDatasource] (concrete) in API 3.21, NOT the
# polymorphic Datasource interface. For embedded-DS coverage, downstreamWorkbooks
# already traces through embedded DSes transitively, so workbook-level coverage is complete.
DB_TABLE_QUERY = """
query($name: String!, $schema: String) {
  databaseTables(filter: {name: $name, schema: $schema}) {
    id
    name
    fullName
    schema
    database { id name connectionType }
    downstreamWorkbooks {
      luid
      name
      projectName
      owner { name email }
    }
    downstreamDatasources {
      luid
      name
      projectName
      owner { name email }
    }
  }
}
"""

CSQL_LIST_QUERY = """
query($first: Int!, $after: String) {
  customSQLTablesConnection(first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      name
      query
      database { id name connectionType }
      downstreamWorkbooks {
        luid
        name
        projectName
        owner { name email }
      }
      downstreamDatasources {
        luid
        name
        projectName
        owner { name email }
      }
    }
  }
}
"""


# --------------------------------------------------------------------------- #
# Output schema
# --------------------------------------------------------------------------- #

COLUMNS = [
    "site_name",
    "match_type",
    "target_database",
    "target_schema",
    "target_table",
    "target_connection_type",
    "via_table_id",
    "via_csql_id",
    "via_csql_name",
    "via_csql_query",
    "downstream_type",
    "downstream_luid",
    "downstream_id",
    "downstream_name",
    "downstream_project",
    "downstream_owner_name",
    "downstream_owner_email",
    "containing_workbook_luid",
    "containing_workbook_name",
    "containing_workbook_project",
    "extracted_at",
]


# --------------------------------------------------------------------------- #
# Match helpers
# --------------------------------------------------------------------------- #

def _matches_target(
    catalog: str,
    schema: str,
    table: str,
    target_db: str,
    target_schema: str,
    target_table: str,
) -> bool:
    """Case-insensitive match. Empty parsed-catalog is treated as wildcard."""
    if (table or "").lower() != target_table.lower():
        return False
    if (schema or "").lower() != target_schema.lower():
        return False
    if catalog and catalog.lower() != target_db.lower():
        return False
    return True


# --------------------------------------------------------------------------- #
# Row construction
# --------------------------------------------------------------------------- #

def _empty_row(site_name: str, match_type: str, target: dict, extracted_at: str) -> dict:
    row = {col: "" for col in COLUMNS}
    row["site_name"] = site_name
    row["match_type"] = match_type
    row["target_database"] = target["database"]
    row["target_schema"] = target["schema"]
    row["target_table"] = target["table"]
    row["target_connection_type"] = target.get("connection_type") or ""
    row["extracted_at"] = extracted_at
    return row


def _emit_workbook(rows: list[dict], base: dict, wb: dict) -> None:
    if not wb:
        return
    owner = wb.get("owner") or {}
    row = dict(base)
    row["downstream_type"] = "workbook"
    row["downstream_luid"] = wb.get("luid") or ""
    row["downstream_name"] = wb.get("name") or ""
    row["downstream_project"] = wb.get("projectName") or ""
    row["downstream_owner_name"] = owner.get("name") or ""
    row["downstream_owner_email"] = owner.get("email") or ""
    rows.append(row)


def _emit_datasource(rows: list[dict], base: dict, ds: dict) -> None:
    if not ds:
        return
    owner = ds.get("owner") or {}
    row = dict(base)
    row["downstream_type"] = "published_datasource"
    row["downstream_luid"] = ds.get("luid") or ""
    row["downstream_name"] = ds.get("name") or ""
    row["downstream_project"] = ds.get("projectName") or ""
    row["downstream_owner_name"] = owner.get("name") or ""
    row["downstream_owner_email"] = owner.get("email") or ""
    rows.append(row)


# --------------------------------------------------------------------------- #
# Direct DatabaseTable lookup
# --------------------------------------------------------------------------- #

def lookup_direct(server, target: dict) -> list[dict]:
    """Run databaseTables(filter:) and post-filter by database name + connection type."""
    response = query_with_retry(
        server,
        DB_TABLE_QUERY,
        {"name": target["table"], "schema": target["schema"]},
    )
    if response.get("errors"):
        print(f"  [direct] errors: {response['errors']}", file=sys.stderr)
    table_nodes = (response.get("data") or {}).get("databaseTables") or []

    target_db_name = target["database"].lower()
    target_conn_type = (target.get("connection_type") or "").lower()
    matched_tables = []
    for table_node in table_nodes:
        database_info = table_node.get("database") or {}
        database_name = (database_info.get("name") or "").lower()
        connection_type = (database_info.get("connectionType") or "").lower()
        if database_name and database_name != target_db_name:
            continue
        if target_conn_type and connection_type and connection_type != target_conn_type:
            continue
        matched_tables.append(table_node)
    return matched_tables


# --------------------------------------------------------------------------- #
# CSQL lookup (paginated with substring pre-filter, then sqlglot confirmation)
# --------------------------------------------------------------------------- #

def find_csql_matches(server, target: dict) -> list[dict]:
    target_table = target["table"]
    target_schema = target["schema"]
    target_db = target["database"]
    target_conn_type = (target.get("connection_type") or "").lower()
    target_table_pattern = re.compile(re.escape(target_table), re.IGNORECASE)

    matched_csql: list[dict] = []
    scanned_count = 0
    print("  [csql] paginating customSQLTablesConnection...", flush=True)
    for csql_node in paginate_adaptive(server, CSQL_LIST_QUERY, "customSQLTablesConnection", 50):
        scanned_count += 1
        sql_text = csql_node.get("query") or ""
        if not target_table_pattern.search(sql_text):
            continue
        # Connection-type filter: skip CSQLs that don't match the target connection.
        database_info = csql_node.get("database") or {}
        connection_type = (database_info.get("connectionType") or "").lower()
        if target_conn_type and connection_type and connection_type != target_conn_type:
            continue
        # Confirm with sqlglot parse — avoids substring-only false positives.
        parse_status, parsed_tables = parse_custom_sql(sql_text, connection_type or target_conn_type)
        if parse_status != "parsed":
            # Substring matched but parsing failed; keep it as a probable match for review.
            csql_node["_match_via"] = "substring_unparsed"
            csql_node["_parse_status"] = parse_status
            csql_node["_parse_error"] = parsed_tables if isinstance(parsed_tables, str) else ""
            matched_csql.append(csql_node)
            continue
        if any(
            _matches_target(catalog, schema, table, target_db, target_schema, target_table)
            for catalog, schema, table in parsed_tables
        ):
            csql_node["_match_via"] = "parsed"
            matched_csql.append(csql_node)
        if scanned_count % 50 == 0:
            print(f"  [csql] scanned {scanned_count}, matches so far: {len(matched_csql)}", flush=True)
    print(f"  [csql] scanned {scanned_count} total, {len(matched_csql)} matched", flush=True)
    return matched_csql


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def slugify(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_")[:80] or "out"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--site", required=True, help="Site key from config.json (e.g. oldSite)")
    parser.add_argument("--database", required=True, help="Target database name (e.g. dwh)")
    parser.add_argument("--schema", required=True, help="Target schema (e.g. staging_subscriptions)")
    parser.add_argument("--table", required=True, help="Target table or view name")
    parser.add_argument(
        "--connection-type",
        default="",
        help="Connection type (redshift, snowflake, bigquery, ...). Used for CSQL filtering and SQL parsing dialect.",
    )
    args = parser.parse_args()

    cfg = json.loads(CONFIG_PATH.read_text())
    sites = cfg.get("sites") or {}
    if args.site not in sites:
        print(
            f"site '{args.site}' not in config.json (known: {sorted(sites.keys())})",
            file=sys.stderr,
        )
        return 2

    site_cfg = sites[args.site]
    api_version = cfg.get("api_version", "3.21")

    target = {
        "database": args.database,
        "schema": args.schema,
        "table": args.table,
        "connection_type": args.connection_type,
    }
    extracted_at = datetime.now(timezone.utc).isoformat()
    rows: list[dict] = []

    auth = TSC.PersonalAccessTokenAuth(
        site_cfg["pat_name"], site_cfg["pat_secret"], site_cfg["site_content_url"]
    )
    server = TSC.Server(site_cfg["server_url"])
    server.version = api_version

    print(
        f"=== Downstream of {target['database']}.{target['schema']}.{target['table']} "
        f"({target['connection_type'] or 'any'}) on {args.site} ===",
        flush=True,
    )
    with server.auth.sign_in(auth):
        # Direct DatabaseTable matches
        print("Phase 1: direct DatabaseTable lookup...", flush=True)
        direct_matches = lookup_direct(server, target)
        print(f"  found {len(direct_matches)} direct table match(es)", flush=True)

        for table_match in direct_matches:
            base = _empty_row(args.site, "direct_table", target, extracted_at)
            base["via_table_id"] = table_match.get("id") or ""
            for workbook in table_match.get("downstreamWorkbooks") or []:
                _emit_workbook(rows, base, workbook)
            for datasource in table_match.get("downstreamDatasources") or []:
                _emit_datasource(rows, base, datasource)

        # CSQL-mediated matches
        print("Phase 2: scanning Custom SQL queries...", flush=True)
        csql_matches = find_csql_matches(server, target)

        for csql_match in csql_matches:
            base = _empty_row(args.site, "custom_sql", target, extracted_at)
            base["via_csql_id"] = csql_match.get("id") or ""
            base["via_csql_name"] = csql_match.get("name") or ""
            base["via_csql_query"] = csql_match.get("query") or ""
            for workbook in csql_match.get("downstreamWorkbooks") or []:
                _emit_workbook(rows, base, workbook)
            for datasource in csql_match.get("downstreamDatasources") or []:
                _emit_datasource(rows, base, datasource)

    # Summary
    by_kind: dict[str, int] = {}
    by_match: dict[str, int] = {}
    for row in rows:
        by_kind[row["downstream_type"]] = by_kind.get(row["downstream_type"], 0) + 1
        by_match[row["match_type"]] = by_match.get(row["match_type"], 0) + 1

    print("\n--- Summary ---")
    print(f"Total downstream rows: {len(rows)}")
    print(f"By match type: {dict(sorted(by_match.items()))}")
    print(f"By downstream kind: {dict(sorted(by_kind.items()))}")

    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    # Convention: {site}_{intent}_{layer}_{qualifier}_{variant}_{ts}.csv
    # Qualifier carries the specific table being analyzed.
    site = args.site
    out_path = OUTPUT_DIR / f"{site}_downstream_table_{slugify(args.table)}_verbose_{stamp}.csv"
    with out_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {len(rows)} rows -> {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
