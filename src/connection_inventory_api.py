"""API-first connection-scoped inventory.

Given a site + connection type (athena, redshift, snowflake, bigquery, …),
query the Metadata API directly to find every database / table /
datasource / workbook that touches that connection. Much faster and
fresher than scanning pre-existing inventory CSVs.

Pipeline:

  PASS 1 — databasesConnection(filter: {connectionTypeWithin: [conn]})
    Returns DatabaseServer nodes (id, name, connectionType). For each:
      tables             — every DatabaseTable on this server
      downstreamWorkbooks — direct workbook references (via embedded DS)
      downstreamDatasources — direct PublishedDatasources on the server
      downstreamSheets / downstreamDashboards — optional

  PASS 2 — PDS chain resolution
    The PDSes from Pass 1 may be referenced (via sqlproxy.X) by additional
    workbooks. For each PDS, query its downstreamWorkbooks so we can
    surface the indirect workbooks too.

  PASS 3 — Owner / project_path enrichment
    Pass 1 may not return full project_path (only projectName). Walk
    server.projects via REST once to build the path map, then resolve.

Outputs (same shape as src/connection_inventory.py for parity):

  {site}_downstream_connection-{conn}_tables_deduped_*.csv
  {site}_downstream_connection-{conn}_workbooks_deduped_*.csv
  {site}_downstream_connection-{conn}_datasources_deduped_*.csv
  {site}_downstream_connection-{conn}_edges_verbose_*.csv

CLI:
  python -m src.connection_inventory_api --site oldSite --connection athena
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import tableauserverclient as TSC

from src.main import build_project_paths
from src.tableau_client import query_with_retry, safe_signin, signin_for_site

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"
OUTPUT_DIR = ROOT / "output"


# --------------------------------------------------------------------------- #
# GraphQL queries
# --------------------------------------------------------------------------- #

DATABASES_QUERY = """
query DBs($first: Int!, $after: String, $conn: [String!]) {
  databasesConnection(filter: {connectionTypeWithin: $conn}, first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    totalCount
    nodes {
      __typename
      id
      name
      connectionType
      tables {
        id
        name
        schema
        fullName
        downstreamWorkbooksConnection { totalCount }
      }
      downstreamWorkbooks {
        id
        luid
        name
        projectName
        owner { id name email }
      }
      downstreamDatasources {
        __typename
        id
        luid
        name
      }
    }
  }
}
"""

PDS_DOWNSTREAM_QUERY = """
query PDS($luid: String!) {
  publishedDatasources(filter: {luid: $luid}) {
    id
    luid
    name
    projectName
    owner { id name email }
    downstreamWorkbooks {
      id
      luid
      name
      projectName
      owner { id name email }
    }
  }
}
"""


# --------------------------------------------------------------------------- #
# Output schemas (mirrors src/connection_inventory.py so CSVs are
# drop-in compatible with the viewer's TOOL_OUTPUT_PREFIX entry)
# --------------------------------------------------------------------------- #

EDGES_COLUMNS = [
    "site_name", "extracted_at",
    "connection_type", "database_name", "schema", "table_name", "table_full_name",
    "table_kind", "table_id",
    "workbook_luid", "workbook_name", "workbook_project_path",
    "workbook_owner_name", "workbook_owner_email",
    "datasource_kind", "datasource_luid", "datasource_name", "datasource_project_path",
    "is_custom_sql",
    "lineage_source",
]

TABLES_COLUMNS = [
    "site_name", "extracted_at",
    "connection_type", "database_name", "schema", "table_name", "table_full_name",
    "table_kind", "table_id",
    "workbook_count", "workbook_names",
    "datasource_count", "datasource_names",
]

WORKBOOKS_COLUMNS = [
    "site_name", "extracted_at",
    "workbook_luid", "workbook_name", "workbook_project_path",
    "workbook_owner_name", "workbook_owner_email",
    "connection_type",
    "table_count", "tables",
    "datasource_count", "datasources",
]

DATASOURCES_COLUMNS = [
    "site_name", "extracted_at",
    "datasource_kind", "datasource_luid", "datasource_name", "datasource_project_path",
    "connection_type",
    "table_count", "tables",
    "workbook_count", "workbook_names",
]


# --------------------------------------------------------------------------- #
# Asset enrichment via REST
# --------------------------------------------------------------------------- #

def _build_workbook_index(server) -> dict[str, dict]:
    """Map each workbook LUID to {project_id, project_name, owner_id} via
    TSC.Pager. Used to enrich GraphQL results with the full project_path that
    REST exposes but the Metadata API does not.
    """
    index: dict[str, dict] = {}
    for workbook in TSC.Pager(server.workbooks):
        index[workbook.id] = {
            "project_id": workbook.project_id,
            "project_name": workbook.project_name,
            "owner_id": getattr(workbook, "owner_id", ""),
        }
    return index


def _build_datasource_index(server) -> dict[str, dict]:
    """Map each datasource LUID to {project_id, project_name, owner_id}."""
    index: dict[str, dict] = {}
    for datasource in TSC.Pager(server.datasources):
        index[datasource.id] = {
            "project_id": datasource.project_id,
            "project_name": datasource.project_name,
            "owner_id": getattr(datasource, "owner_id", ""),
        }
    return index


def _resolve_project_path(luid: str, idx: dict[str, dict],
                          path_by_project_id: dict[str, str]) -> str:
    """Return the full project path for an asset LUID, falling back to its
    bare project name when the hierarchy path is unknown."""
    entry = idx.get(luid)
    if not entry:
        return ""
    return path_by_project_id.get(entry.get("project_id", ""), entry.get("project_name") or "")


# --------------------------------------------------------------------------- #
# Edge construction helpers
# --------------------------------------------------------------------------- #

def _edge_from_db_workbook(site, extracted_at, conn, db_name, table, wb, wb_idx,
                           path_by_pid, lineage_source) -> dict:
    """One verbose edge for a direct Database -> Workbook lineage reference."""
    workbook_luid = wb.get("luid") or ""
    owner = wb.get("owner") or {}
    return {
        "site_name": site,
        "extracted_at": extracted_at,
        "connection_type": conn,
        "database_name": db_name,
        "schema": (table or {}).get("schema", ""),
        "table_name": (table or {}).get("name", ""),
        "table_full_name": (table or {}).get("fullName", ""),
        "table_kind": "DatabaseTable" if table else "",
        "table_id": (table or {}).get("id", ""),
        "workbook_luid": workbook_luid,
        "workbook_name": wb.get("name") or "",
        "workbook_project_path": _resolve_project_path(workbook_luid, wb_idx, path_by_pid)
                                  or wb.get("projectName") or "",
        "workbook_owner_name": owner.get("name") or "",
        "workbook_owner_email": owner.get("email") or "",
        "datasource_kind": "",
        "datasource_luid": "",
        "datasource_name": "",
        "datasource_project_path": "",
        "is_custom_sql": "False",
        "lineage_source": lineage_source,
    }


def _edge_from_db_datasource(site, extracted_at, conn, db_name, ds, ds_idx,
                             path_by_pid) -> dict:
    """One verbose edge for a direct Database -> Datasource lineage reference."""
    is_pds = ds.get("__typename") == "PublishedDatasource"
    datasource_luid = ds.get("luid") or ""
    return {
        "site_name": site,
        "extracted_at": extracted_at,
        "connection_type": conn,
        "database_name": db_name,
        "schema": "",
        "table_name": "",
        "table_full_name": "",
        "table_kind": "",
        "table_id": "",
        "workbook_luid": "",
        "workbook_name": "",
        "workbook_project_path": "",
        "workbook_owner_name": "",
        "workbook_owner_email": "",
        "datasource_kind": "published" if is_pds else "embedded",
        "datasource_luid": datasource_luid,
        "datasource_name": ds.get("name") or "",
        "datasource_project_path": _resolve_project_path(datasource_luid, ds_idx, path_by_pid),
        "is_custom_sql": "False",
        "lineage_source": "metadata_api:database->datasource",
    }


def _edge_pds_chain(site, extracted_at, conn, pds, wb, wb_idx, ds_idx, path_by_pid) -> dict:
    """Inferred edge: workbook -> PDS -> connection. The table info is empty
    because we don't drill back to specific tables; the user knows the PDS
    name and can cross-ref the tables list.
    """
    workbook_luid = wb.get("luid") or ""
    owner = wb.get("owner") or {}
    pds_luid = pds.get("luid") or ""
    return {
        "site_name": site,
        "extracted_at": extracted_at,
        "connection_type": conn,
        "database_name": "",
        "schema": "",
        "table_name": "",
        "table_full_name": "",
        "table_kind": "",
        "table_id": "",
        "workbook_luid": workbook_luid,
        "workbook_name": wb.get("name") or "",
        "workbook_project_path": _resolve_project_path(workbook_luid, wb_idx, path_by_pid)
                                  or wb.get("projectName") or "",
        "workbook_owner_name": owner.get("name") or "",
        "workbook_owner_email": owner.get("email") or "",
        "datasource_kind": "published",
        "datasource_luid": pds_luid,
        "datasource_name": pds.get("name") or "",
        "datasource_project_path": _resolve_project_path(pds_luid, ds_idx, path_by_pid)
                                    or pds.get("projectName") or "",
        "is_custom_sql": "False",
        "lineage_source": "metadata_api:pds->workbook (chain)",
    }


# --------------------------------------------------------------------------- #
# Pass 1 + 2 walk
# --------------------------------------------------------------------------- #

def walk_databases(server, auth, conn_type: str, site: str, extracted_at: str,
                   wb_idx: dict, ds_idx: dict, path_by_pid: dict):
    """Pass 1: paginate databasesConnection filtered by connectionType.

    Returns (database_nodes, edges, pds_luids, tables_seen), where `edges`
    holds one record per (database, table, downstream consumer).
    """
    edges: list[dict] = []
    database_nodes: list[dict] = []
    pds_luids: set[str] = set()
    tables_seen: list[dict] = []  # one entry per (database, table) for tables CSV

    # Inline pagination (paginate_adaptive only passes first/after, but our
    # query needs $conn too). Halve page size on node-limit errors.
    cursor: str | None = None
    page_size = 25
    while True:
        response = query_with_retry(server, auth, DATABASES_QUERY,
                                    {"first": page_size, "after": cursor, "conn": [conn_type]})
        errors = response.get("errors") or []
        if errors:
            error_text = json.dumps(errors).lower()
            if any(token in error_text for token in ("nodelimit", "node limit", "exceeded")) and page_size > 1:
                page_size = max(1, page_size // 2)
                print(f"  databasesConnection: node limit; retrying at page_size={page_size}",
                      file=sys.stderr)
                continue
            raise RuntimeError(f"databasesConnection errors: {errors}")
        connection_page = (response.get("data") or {}).get("databasesConnection") or {}
        page_nodes = connection_page.get("nodes") or []
        page_info = connection_page.get("pageInfo") or {}
        for database in page_nodes:
            database_nodes.append(database)
            db_name = database.get("name") or ""
            connection = (database.get("connectionType") or conn_type).lower()
            # Collect tables for the per-table CSV. We only have the totalCount
            # of downstream workbooks per table (a full list would need an
            # extra per-table query); the database-level workbook list still
            # tells you which workbooks touch the connection.
            for table in (database.get("tables") or []):
                tables_seen.append({
                    "site_name": site,
                    "extracted_at": extracted_at,
                    "connection_type": connection,
                    "database_name": db_name,
                    "schema": table.get("schema", ""),
                    "table_name": table.get("name", ""),
                    "table_full_name": table.get("fullName", ""),
                    "table_kind": "DatabaseTable",
                    "table_id": table.get("id", ""),
                    "downstream_workbook_count": (table.get("downstreamWorkbooksConnection") or {}).get("totalCount", 0),
                })
            # Edges from Database → downstreamWorkbooks (direct, no specific table)
            for workbook in (database.get("downstreamWorkbooks") or []):
                edges.append(_edge_from_db_workbook(
                    site, extracted_at, connection, db_name, None, workbook, wb_idx, path_by_pid,
                    lineage_source="metadata_api:database->workbook",
                ))
            # Edges from Database → downstreamDatasources (PDSes)
            for datasource in (database.get("downstreamDatasources") or []):
                if datasource.get("__typename") == "PublishedDatasource" and datasource.get("luid"):
                    pds_luids.add(datasource["luid"])
                edges.append(_edge_from_db_datasource(
                    site, extracted_at, connection, db_name, datasource, ds_idx, path_by_pid,
                ))
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")

    return database_nodes, edges, pds_luids, tables_seen


def walk_pds_chain(server, auth, pds_luids: set[str], site: str, extracted_at: str,
                   conn_type: str, wb_idx: dict, ds_idx: dict, path_by_pid: dict) -> list[dict]:
    """Pass 2: for each PDS the database walk found, query its
    downstreamWorkbooks so the sqlproxy chain is captured.
    """
    edges: list[dict] = []
    for pds_luid in sorted(pds_luids):
        response = query_with_retry(server, auth, PDS_DOWNSTREAM_QUERY, {"luid": pds_luid})
        datasource_nodes = (response.get("data") or {}).get("publishedDatasources") or []
        if not datasource_nodes:
            continue
        pds = datasource_nodes[0]
        for workbook in (pds.get("downstreamWorkbooks") or []):
            edges.append(_edge_pds_chain(
                site, extracted_at, conn_type, pds, workbook, wb_idx, ds_idx, path_by_pid,
            ))
    return edges


# --------------------------------------------------------------------------- #
# Aggregation (same shape as src/connection_inventory.py)
# --------------------------------------------------------------------------- #

def aggregate(edges: list[dict], tables_seen: list[dict]
              ) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Build the four deduped views.

    `tables_seen` is the per-table inventory from databasesConnection (one
    entry per (database, table)). `edges` is the verbose edge list for
    workbook/datasource downstream walks.
    """
    # Tables CSV is built from tables_seen directly — we have every table on
    # every database, regardless of whether it has downstream consumers.
    table_key = lambda row: (row["database_name"], row["schema"], row["table_name"])
    tables_acc: dict[tuple, dict] = {}
    for table_entry in tables_seen:
        key = table_key(table_entry)
        if key in tables_acc:
            continue
        tables_acc[key] = {
            "site_name": table_entry["site_name"],
            "extracted_at": table_entry["extracted_at"],
            "connection_type": table_entry["connection_type"],
            "database_name": table_entry["database_name"],
            "schema": table_entry["schema"],
            "table_name": table_entry["table_name"],
            "table_full_name": table_entry["table_full_name"],
            "table_kind": table_entry["table_kind"],
            "table_id": table_entry["table_id"],
            "workbook_count": table_entry["downstream_workbook_count"],
            "workbook_names": "",       # not available without per-table walk
            "datasource_count": 0,      # filled in below if any edge connects
            "datasource_names": "",
        }
    tables_rows = list(tables_acc.values())

    wb_acc: dict[str, dict] = {}
    wb_tables: dict[str, set[str]] = defaultdict(set)
    wb_dss: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        key = edge["workbook_luid"] or edge["workbook_name"]
        if not key:
            continue
        if key not in wb_acc:
            wb_acc[key] = {column: edge.get(column, "") for column in WORKBOOKS_COLUMNS
                           if column not in ("table_count","tables","datasource_count","datasources")}
        if edge["table_name"]:
            wb_tables[key].add(edge["table_full_name"]
                               or f"{edge['database_name']}.{edge['schema']}.{edge['table_name']}")
        if edge["datasource_name"]:
            wb_dss[key].add(edge["datasource_name"])
    workbooks_rows = []
    for key, base in wb_acc.items():
        base["table_count"] = len(wb_tables[key])
        base["tables"] = "; ".join(sorted(wb_tables[key]))
        base["datasource_count"] = len(wb_dss[key])
        base["datasources"] = "; ".join(sorted(wb_dss[key]))
        workbooks_rows.append(base)

    ds_acc: dict[tuple, dict] = {}
    ds_tables: dict[tuple, set[str]] = defaultdict(set)
    ds_wbs: dict[tuple, set[str]] = defaultdict(set)
    for edge in edges:
        key = (edge["datasource_kind"], edge["datasource_luid"] or edge["datasource_name"])
        if not key[1]:
            continue
        if key not in ds_acc:
            ds_acc[key] = {column: edge.get(column, "") for column in DATASOURCES_COLUMNS
                           if column not in ("table_count","tables","workbook_count","workbook_names")}
        if edge["table_name"]:
            ds_tables[key].add(edge["table_full_name"]
                               or f"{edge['database_name']}.{edge['schema']}.{edge['table_name']}")
        if edge["workbook_name"]:
            ds_wbs[key].add(edge["workbook_name"])
    datasources_rows = []
    for key, base in ds_acc.items():
        base["table_count"] = len(ds_tables[key])
        base["tables"] = "; ".join(sorted(ds_tables[key]))
        base["workbook_count"] = len(ds_wbs[key])
        base["workbook_names"] = "; ".join(sorted(ds_wbs[key]))
        datasources_rows.append(base)

    # Dedupe edges by (workbook, datasource, table_full_name) so we don't
    # double-emit when both Pass 1 and Pass 2 reach the same edge.
    edge_key = lambda row: (row["workbook_luid"], row["datasource_luid"] or row["datasource_name"],
                            row["table_full_name"] or f"{row['database_name']}.{row['schema']}.{row['table_name']}")
    deduped: dict[tuple, dict] = {}
    for edge in edges:
        key = edge_key(edge)
        if key not in deduped:
            deduped[key] = edge
    return list(deduped.values()), tables_rows, workbooks_rows, datasources_rows


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--site", required=True, help="Site key from config.json")
    parser.add_argument("--connection", "--connection-type", required=True,
                        dest="connection",
                        help="Connection type (athena, redshift, snowflake, bigquery, mysql, ...). "
                             "Case-insensitive; must match Tableau's exact connectionType string.")
    args = parser.parse_args()

    cfg = json.loads(CONFIG_PATH.read_text())
    extracted_at = datetime.now(timezone.utc).isoformat()

    server, auth = signin_for_site(cfg, args.site)
    with safe_signin(server, auth):
        print(f"[{args.site}] resolving asset metadata via REST...", flush=True)
        projects = list(TSC.Pager(server.projects))
        path_by_pid = build_project_paths(projects)
        wb_idx = _build_workbook_index(server)
        ds_idx = _build_datasource_index(server)
        print(f"  {len(projects)} projects, {len(wb_idx)} workbooks, "
              f"{len(ds_idx)} datasources indexed", flush=True)

        print(f"[{args.site}] Pass 1: querying databasesConnection "
              f"filter=connectionTypeWithin=[{args.connection.lower()!r}]...", flush=True)
        databases, edges, pds_luids, tables_seen = walk_databases(
            server, auth, args.connection.lower(), args.site, extracted_at,
            wb_idx, ds_idx, path_by_pid,
        )
        print(f"  {len(databases)} database(s), {len(edges)} edges, "
              f"{len(pds_luids)} PDS(es) to chain-resolve", flush=True)

        if pds_luids:
            print(f"[{args.site}] Pass 2: PDS chain resolution "
                  f"({len(pds_luids)} PDSes)...", flush=True)
            chain_edges = walk_pds_chain(
                server, auth, pds_luids, args.site, extracted_at, args.connection.lower(),
                wb_idx, ds_idx, path_by_pid,
            )
            print(f"  {len(chain_edges)} chain edges added", flush=True)
            edges.extend(chain_edges)

    if not edges:
        print("nothing matched — no databases on this connection type", file=sys.stderr)
        return 1

    edges_rows, tables_rows, workbooks_rows, datasources_rows = aggregate(edges, tables_seen)

    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    conn_slug = "".join(char if char.isalnum() else "-" for char in args.connection).strip("-").lower()

    def write(name: str, rows: list[dict], columns: list[str]) -> None:
        path = OUTPUT_DIR / f"{args.site}_downstream_connection-{conn_slug}_{name}_{stamp}.csv"
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        print(f"wrote {len(rows):,} rows -> {path.name}", flush=True)

    write("edges_verbose", edges_rows, EDGES_COLUMNS)
    write("tables_deduped", tables_rows, TABLES_COLUMNS)
    write("workbooks_deduped", workbooks_rows, WORKBOOKS_COLUMNS)
    write("datasources_deduped", datasources_rows, DATASOURCES_COLUMNS)
    return 0


if __name__ == "__main__":
    sys.exit(main())
