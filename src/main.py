"""Tableau metadata inventory across configured sites, flattened to one CSV.

Five-pass extraction (defensive against Metadata API node limits):
  1. Paginated workbook list -> workbook metadata + embedded-DS ids + upstream published-DS luids.
  2. One query per embedded datasource -> upstream DatabaseTables.
  3a. Paginated published-datasource list -> per-DS metadata.
  3b. One query per published datasource -> upstream DatabaseTables.
  4. Paginated top-level customSQLTablesConnection -> id, name, query, database, and the
     downstream embedded/published datasources each CSQL feeds.
  5. Parse each custom SQL query with sqlglot -> resolved (catalog, schema, table) tuples,
     CTE names excluded, aliases unwrapped.

Pagination is adaptive: page size halves on nodeLimitExceeded; transient errors retry
with exponential backoff. Per-item failures are logged and skipped (one bad DS doesn't
abort the run); paginated-list failures abort to avoid silent data loss.

Per-site `project_filter.include` / `project_filter.exclude` (optional in config.json)
filters workbooks and standalone published datasources by project path. Subfolder match
is implicit ("Marketing" includes "Marketing / Q4 / 2025"). Filtering is applied AFTER
the lightweight list passes (1 and 3a) and BEFORE the heavy per-item passes (2, 3b).

CLI flags:
  --site SITE       process only the named site from config.json (default: all)
  --names-csv PATH  scope to assets named in the CSV. Columns: kind (workbook |
                    published_datasource | auto), name, project_path (optional disambiguator,
                    prefix-from-root with subfolder match). Composes with project_filter
                    (intersection). Output gains a `matched_input_name` column showing
                    which input row pulled each row in.
  --xml-fallback    supplement Metadata API lineage by downloading each targeted asset's
                    TWB/TDSX and parsing table refs out of the XML.

Two CSVs are written per run: a verbose (workbook x datasource x table) view and a
deduped (workbook x table) view.

Row grain (verbose, denormalized): one row per (site x asset x datasource_chain x resolved_table).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import tableauserverclient as TSC

from src.sql_parser import parse_custom_sql
from src.tableau_client import paginate_adaptive, query_one, query_with_retry, safe_signin, signin_for_site

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"
OUTPUT_DIR = ROOT / "output"


# --------------------------------------------------------------------------- #
# GraphQL queries
# --------------------------------------------------------------------------- #

WB_LIST_QUERY = """
query($first: Int!, $after: String) {
  workbooksConnection(first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      luid
      name
      projectName
      createdAt
      updatedAt
      owner { name email }
      embeddedDatasources { id name }
      upstreamDatasources { luid name }
    }
  }
}
"""

# upstreamTables on EmbeddedDatasource is [DatabaseTable!]!  (concrete, not the Table
# interface), so no inline fragments — custom SQL is fetched separately via
# customSQLTablesConnection in Pass 4.
# upstreamCustomSQLTables turned out NOT to exist on EmbeddedDatasource in API 3.21
# (same as PublishedDatasource), so this query is now DBTables-only. CSQL coverage
# at the embedded level via Metadata API isn't available in this version; the
# eds_to_csqls map is therefore unpopulated and embedded CSQLs are surfaced only via
# CustomSQLTable.downstreamDatasources (which only references PublishedDatasources)
# OR via the --xml-fallback path which reads them from the workbook XML directly.
EMBEDDED_DS_QUERY = """
query($id: ID!) {
  embeddedDatasources(filter: {id: $id}) {
    id
    name
    hasExtracts
    extractLastUpdateTime
    upstreamTables {
      id
      name
      fullName
      schema
      database { id name connectionType }
    }
  }
}
"""

PDS_LIST_QUERY = """
query($first: Int!, $after: String) {
  publishedDatasourcesConnection(first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      luid
      name
      projectName
      isCertified
      hasExtracts
      createdAt
      updatedAt
      extractLastUpdateTime
      owner { name email }
    }
  }
}
"""

PDS_TABLES_QUERY = """
query($luid: String) {
  publishedDatasources(filter: {luid: $luid}) {
    luid
    upstreamTables {
      id
      name
      fullName
      schema
      database { id name connectionType }
    }
  }
}
"""

# downstreamDatasources is [PublishedDatasource] (concrete) in API 3.21. We use it here
# to map CSQLs back to PublishedDatasources (since PublishedDatasource has no
# upstreamCustomSQLTables field in this API version). Embedded-DS coverage comes from
# EmbeddedDatasource.upstreamCustomSQLTables in pass 2.
CSQL_LIST_QUERY = """
query($first: Int!, $after: String) {
  customSQLTablesConnection(first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      name
      query
      database { id name connectionType }
      downstreamDatasources {
        luid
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
    "matched_input_name",
    "matched_input_link",
    "workbook_luid",
    "workbook_name",
    "workbook_project_path",
    "workbook_owner_name",
    "workbook_owner_email",
    "workbook_created_at",
    "workbook_updated_at",
    "datasource_type",
    "is_embedded",
    "embedded_datasource_id",
    "embedded_datasource_name",
    "embedded_datasource_has_extracts",
    "embedded_datasource_extract_last_update",
    "published_datasource_luid",
    "published_datasource_name",
    "published_datasource_project_path",
    "published_datasource_owner_name",
    "published_datasource_owner_email",
    "published_datasource_is_certified",
    "published_datasource_has_extracts",
    "published_datasource_created_at",
    "published_datasource_updated_at",
    "published_datasource_extract_last_update",
    "custom_sql_table_id",
    "custom_sql_table_name",
    "is_custom_sql",
    "custom_sql_query",
    "parse_status",
    "parse_error",
    "table_id",
    "database_id",
    "connection_type",
    "database_name",
    "schema",
    "table_name",
    "table_full_name",
    "lineage_source",
    "extracted_at",
]

# Columns for the collapsed (workbook × table) view, written alongside the verbose CSV.
DEDUPED_COLUMNS = [
    "site_name",
    "workbook_luid",
    "workbook_name",
    "workbook_project_path",
    "table_full_name",
    "connection_type",
    "database_name",
    "schema",
    "table_name",
    "datasource_count",
    "datasources",              # semicolon-joined: embedded names + PDS names
    "lineage_sources",          # semicolon-joined unique values: metadata_api / xml_fallback
    "is_custom_sql_any",        # "True" if ANY of the collapsed rows is custom_sql
    "extracted_at",
]


# --------------------------------------------------------------------------- #
# Project filter
# --------------------------------------------------------------------------- #

def _normalize_path(p: str) -> str:
    """Normalize a project path: strips spaces around / separators, drops empty
    segments (so leading/trailing / are tolerated), strips whitespace and newlines
    in each segment (multi-line CSV cells), lowercases the result.
    """
    if not p:
        return ""
    p = p.replace(" / ", "/").replace("\\", "/")
    segments = [segment.strip() for segment in p.split("/")]
    segments = [segment for segment in segments if segment]
    return "/".join(segments).lower()


def _passes_filter(project_path: str, filter_cfg: dict | None) -> bool:
    """Apply include/exclude project-path patterns. Subfolder match is implicit."""
    if not filter_cfg:
        return True
    normalized_project_path = _normalize_path(project_path)
    include = filter_cfg.get("include") or []
    exclude = filter_cfg.get("exclude") or []

    def matches(pattern: str) -> bool:
        normalized_pattern = _normalize_path(pattern)
        if not normalized_pattern:
            return False
        return (
            normalized_project_path == normalized_pattern
            or normalized_project_path.startswith(normalized_pattern + "/")
        )

    if include and not any(matches(pattern) for pattern in include):
        return False
    if exclude and any(matches(pattern) for pattern in exclude):
        return False
    return True


# --------------------------------------------------------------------------- #
# Names-CSV filter
# --------------------------------------------------------------------------- #

def load_names_csv(path: Path) -> dict[str, list[tuple[str, str, str]]]:
    """Read (kind, name, project_path, [link]) rows. Returns one list per kind.

    kind values: workbook | published_datasource | auto (counts in both) | empty (=auto).
    The link column is optional and matched fuzzily — any header containing "link" is used.
    Rows with empty `name` are skipped.
    """
    entries_by_kind: dict[str, list[tuple[str, str, str]]] = {"workbook": [], "published_datasource": []}
    with path.open(newline="", encoding="utf-8-sig") as csv_file:
        reader = csv.DictReader(csv_file)
        link_column = next(
            (header for header in (reader.fieldnames or []) if "link" in header.lower()),
            None,
        )
        for row in reader:
            kind = (row.get("kind") or "").strip().lower()
            name = (row.get("name") or "").strip()
            if not name:
                continue
            normalized_project_path = _normalize_path(row.get("project_path") or "")
            link = (row.get(link_column) or "").strip() if link_column else ""
            entry = (name, normalized_project_path, link)
            if kind == "workbook":
                entries_by_kind["workbook"].append(entry)
            elif kind == "published_datasource":
                entries_by_kind["published_datasource"].append(entry)
            elif kind in ("", "auto"):
                entries_by_kind["workbook"].append(entry)
                entries_by_kind["published_datasource"].append(entry)
            else:
                print(
                    f"  warning: unknown kind '{kind}' for '{name}'; skipping",
                    file=sys.stderr,
                )
    return entries_by_kind


def _matches_input_entry(
    asset_name: str,
    asset_path: str,
    entries: list[tuple[str, str, str]],
) -> tuple[str, str] | None:
    """Return (input_name, input_link) when matched (case-insensitive name + optional
    leading-prefix path), else None.
    """
    asset_name_lower = (asset_name or "").strip().lower()
    normalized_asset_path = _normalize_path(asset_path or "")
    for input_name, input_path, input_link in entries:
        if asset_name_lower != input_name.strip().lower():
            continue
        if input_path:
            if normalized_asset_path != input_path and not normalized_asset_path.startswith(input_path + "/"):
                continue
        return (input_name, input_link)
    return None


# --------------------------------------------------------------------------- #
# REST helpers
# --------------------------------------------------------------------------- #

def build_project_paths(projects) -> dict[str, str]:
    """Map each project id to its full " / "-joined path from the root project down."""
    project_by_id = {p.id: p for p in projects}
    path_cache: dict[str, str] = {}

    def resolve_path(p) -> str:
        if p.id in path_cache:
            return path_cache[p.id]
        parent = project_by_id.get(p.parent_id) if p.parent_id else None
        path_cache[p.id] = f"{resolve_path(parent)} / {p.name}" if parent else p.name
        return path_cache[p.id]

    return {p.id: resolve_path(p) for p in projects}


def project_id_by_luid(endpoint) -> dict[str, str]:
    """Map each content-item luid to its project id, paging the given REST endpoint."""
    return {item.id: item.project_id for item in TSC.Pager(endpoint)}


# Defensive query helpers (query_with_retry, query_one, paginate_adaptive)
# now live in src/tableau_client.py — they're shared with sheets_inventory,
# fields_inventory, probe, etc. Auth refresh on 401 is built into
# query_with_retry there.


# --------------------------------------------------------------------------- #
# Row construction
# --------------------------------------------------------------------------- #

def _empty_row(site_name: str, extracted_at: str) -> dict:
    """Build a fully-keyed output row seeded with the site and run-level defaults."""
    row = {col: "" for col in COLUMNS}
    row["site_name"] = site_name
    row["extracted_at"] = extracted_at
    row["is_embedded"] = ""
    row["is_custom_sql"] = False
    row["parse_status"] = "not_attempted"
    row["lineage_source"] = "metadata_api"
    return row


def _set_workbook(row: dict, wb: dict) -> None:
    """Populate the workbook_* columns from a Pass-1 workbook node."""
    owner = wb.get("owner") or {}
    row["workbook_luid"] = wb.get("luid") or ""
    row["workbook_name"] = wb.get("name") or ""
    row["workbook_project_path"] = wb.get("project_path") or ""
    row["workbook_owner_name"] = owner.get("name") or ""
    row["workbook_owner_email"] = owner.get("email") or ""
    row["workbook_created_at"] = wb.get("createdAt") or ""
    row["workbook_updated_at"] = wb.get("updatedAt") or ""


def _set_embedded_ds(row: dict, eds_ref: dict, eds_full: dict | None) -> None:
    """Populate the embedded_datasource_* columns. Extract fields come from the
    fully-hydrated node (Pass 2); the lightweight ref supplies id/name fallback.
    """
    source = eds_full or eds_ref
    row["datasource_type"] = "embedded"
    row["is_embedded"] = True
    row["embedded_datasource_id"] = source.get("id") or ""
    row["embedded_datasource_name"] = source.get("name") or ""
    if eds_full and eds_full.get("hasExtracts") is not None:
        row["embedded_datasource_has_extracts"] = bool(eds_full.get("hasExtracts"))
    if eds_full:
        row["embedded_datasource_extract_last_update"] = eds_full.get("extractLastUpdateTime") or ""


def _set_published_ds(row: dict, pds_ref: dict | None, pds_full: dict | None) -> None:
    """Populate the published_datasource_* columns. Owner/cert/extract fields come
    from the fully-hydrated node (Pass 3a); the ref supplies luid/name fallback.
    """
    source = pds_full or pds_ref or {}
    row["datasource_type"] = "published"
    row["is_embedded"] = False
    row["published_datasource_luid"] = source.get("luid") or ""
    row["published_datasource_name"] = source.get("name") or ""
    if pds_full:
        owner = pds_full.get("owner") or {}
        row["published_datasource_project_path"] = pds_full.get("project_path") or ""
        row["published_datasource_owner_name"] = owner.get("name") or ""
        row["published_datasource_owner_email"] = owner.get("email") or ""
        if pds_full.get("isCertified") is not None:
            row["published_datasource_is_certified"] = bool(pds_full.get("isCertified"))
        if pds_full.get("hasExtracts") is not None:
            row["published_datasource_has_extracts"] = bool(pds_full.get("hasExtracts"))
        row["published_datasource_created_at"] = pds_full.get("createdAt") or ""
        row["published_datasource_updated_at"] = pds_full.get("updatedAt") or ""
        row["published_datasource_extract_last_update"] = pds_full.get("extractLastUpdateTime") or ""


def _set_database_table(row: dict, t: dict) -> None:
    """Populate the table_*/database_*/schema columns from an upstreamTable node.

    XML-fallback tables carry `_xml_*` hints: those flip lineage_source and, for
    tables recovered from a <relation type="text"> Custom SQL block, populate the
    custom_sql_* columns (see below).
    """
    db = t.get("database") or {}
    row["table_id"] = t.get("id") or ""
    row["database_id"] = db.get("id") or ""
    row["connection_type"] = db.get("connectionType") or ""
    row["database_name"] = db.get("name") or ""
    row["schema"] = t.get("schema") or ""
    row["table_name"] = t.get("name") or ""
    row["table_full_name"] = t.get("fullName") or ""
    if t.get("_xml_fallback"):
        row["lineage_source"] = "xml_fallback"
    # XML-fallback row that originated from a <relation type="text"> Custom SQL
    # block. We don't have a Tableau-side CustomSQLTable id (Metadata API didn't
    # expose this CSQL), so synthesize a stable id from the query hash — every
    # resolved table from the same Custom SQL block then shares the same
    # custom_sql_table_id, which lets the lineage viewer group them under one
    # CSQL node.
    csql_query = t.get("_xml_csql_query")
    if csql_query:
        row["is_custom_sql"] = True
        row["custom_sql_query"] = csql_query
        row["custom_sql_table_id"] = (
            "xml_csql_" + hashlib.md5(csql_query.encode("utf-8")).hexdigest()[:12]
        )
        parent = t.get("_xml_csql_parent_ds") or ""
        row["custom_sql_table_name"] = (
            f"Custom SQL — {parent}" if parent else "Custom SQL (XML)"
        )
        row["parse_status"] = "parsed"


def _set_csql_meta(row: dict, csql: dict) -> None:
    """Populate the custom_sql_* and connection/database columns from a CSQL node."""
    db = csql.get("database") or {}
    row["custom_sql_table_id"] = csql.get("id") or ""
    row["custom_sql_table_name"] = csql.get("name") or ""
    row["is_custom_sql"] = True
    row["custom_sql_query"] = csql.get("query") or ""
    row["connection_type"] = db.get("connectionType") or ""
    row["database_name"] = db.get("name") or ""
    row["database_id"] = db.get("id") or ""


def _emit_db_table_row(rows: list[dict], base: dict, t: dict) -> None:
    """Append one row for a resolved database table."""
    row = dict(base)
    _set_database_table(row, t)
    rows.append(row)


def _emit_no_table_row(rows: list[dict], base: dict) -> None:
    """Append a datasource row that has no resolved upstream table."""
    rows.append(dict(base))


def _emit_csql_rows(
    rows: list[dict],
    base: dict,
    csql: dict,
    parsed_status: str,
    parsed_value,
) -> None:
    """Emit N rows for a parsed CSQL or 1 fallback row on failure."""
    if parsed_status == "parsed":
        for catalog, schema, table in parsed_value:
            row = dict(base)
            _set_csql_meta(row, csql)
            fallback_database_name = row["database_name"]
            database_name = catalog or fallback_database_name
            row["database_name"] = database_name
            row["schema"] = schema
            row["table_name"] = table
            row["table_full_name"] = ".".join(part for part in [database_name, schema, table] if part)
            row["parse_status"] = "parsed"
            rows.append(row)
        return

    row = dict(base)
    _set_csql_meta(row, csql)
    row["parse_status"] = parsed_status
    row["parse_error"] = parsed_value if isinstance(parsed_value, str) else ""
    rows.append(row)


# --------------------------------------------------------------------------- #
# XML fallback (for assets where Metadata API lineage is empty)
# --------------------------------------------------------------------------- #

def _xml_finding_to_table_dict(ef: dict) -> dict:
    """Convert a parse_workbook_xml finding to an upstreamTables-shaped dict.
    For findings derived from a Custom SQL block (kind=custom_sql_parsed), preserve
    the original raw query + parent datasource name so the row emitter can mark
    is_custom_sql=True and synthesize a stable CSQL id from the query hash.
    """
    database_name = ef.get("database") or ""
    schema = ef.get("schema") or ""
    table = ef.get("table") or ""
    is_custom_sql = ef.get("kind") == "custom_sql_parsed"
    table_dict = {
        "id": "",
        "name": table,
        "fullName": ".".join(part for part in [database_name, schema, table] if part),
        "schema": schema,
        "database": {
            "id": "",
            "name": database_name,
            "connectionType": ef.get("connection_class") or "",
        },
        "_xml_fallback": True,
    }
    if is_custom_sql:
        table_dict["_xml_csql_query"] = ef.get("custom_sql") or ""
        table_dict["_xml_csql_parent_ds"] = ef.get("datasource_name") or ""
    return table_dict


def _table_key(t: dict) -> tuple[str, str, str]:
    """Stable comparison key for upstreamTable entries."""
    database_name = ((t.get("database") or {}).get("name") or "").lower()
    schema = (t.get("schema") or "").lower()
    table_name = (t.get("name") or "").lower()
    return (database_name, schema, table_name)


def _apply_xml_fallback(
    site_name: str,
    server,
    workbooks: list,
    embedded_by_id: dict,
    eds_to_csqls: dict,
    all_pds_by_luid: dict,
    pds_tables_by_luid: dict,
    pds_to_csqls: dict,
    standalone_pds_by_luid: dict,
) -> None:
    """For every targeted asset, download its TWB/TDSX and merge the XML's table
    references with whatever the Metadata API returned. Tables present only in XML
    are appended to upstreamTables with `_xml_fallback=True`; existing Metadata-API
    rows are left untouched. Dedup is by (database, schema, table) lower-cased.

    This is "supplement" semantics — runs for every asset in scope (not only empties)
    because Metadata API lineage is often partial, not all-or-nothing.
    """
    from src.parse_workbook_xml import (
        TEMP_DIR,
        expand_custom_sql,
        open_tableau_xml,
        open_workbook_xml,
        parse_workbook_xml,
    )

    TEMP_DIR.mkdir(exist_ok=True)

    # ----- Workbook side: per-workbook supplement (decoupled from per-DS matching) ----- #
    # XML's datasource captions don't reliably match the Metadata API's embedded DS
    # names (MD API often appends a " (SCHEMA)" annotation that the XML lacks). To
    # avoid that brittle name match, we treat the workbook as the supplement unit:
    # collect every XML-found table for the workbook, dedupe against the union of all
    # MD-API tables for the workbook's embedded DSes, and stash the extras on a
    # synthetic embedded DS entry "(xml_supplement)" so the existing emit pipeline
    # picks them up with embedded_datasource_name="(xml_supplement)" + lineage_source
    # =xml_fallback.
    XML_SUPPLEMENT_NAME = "(xml_supplement)"
    workbooks_with_luid = [wb for wb in workbooks if wb.get("luid")]
    if workbooks_with_luid:
        print(
            f"[{site_name}] xml-fallback: downloading {len(workbooks_with_luid)} workbooks "
            f"to supplement Metadata API lineage...",
            flush=True,
        )
        for wb in workbooks_with_luid:
            wb_luid = wb["luid"]
            try:
                download_path = server.workbooks.download(
                    wb_luid, filepath=str(TEMP_DIR), include_extract=False
                )
            except Exception as exc:
                print(f"  download failed for wb {wb_luid[:8]}: {exc}", file=sys.stderr)
                continue
            try:
                xml = open_workbook_xml(Path(download_path))
                findings = parse_workbook_xml(xml)
            except Exception as exc:
                print(f"  parse failed for wb {wb_luid[:8]}: {exc}", file=sys.stderr)
                continue

            expanded: list[dict] = []
            for finding in findings:
                expanded.extend(expand_custom_sql(finding))
            xml_tables_raw = [
                _xml_finding_to_table_dict(finding)
                for finding in expanded
                if finding.get("kind") in ("table", "custom_sql_parsed")
            ]
            # Dedupe within XML.
            xml_tables: list[dict] = []
            xml_keys: set = set()
            for table in xml_tables_raw:
                key = _table_key(table)
                if key in xml_keys:
                    continue
                xml_keys.add(key)
                xml_tables.append(table)

            # Union of MD-API table keys across the workbook's embedded DSes.
            md_api_keys: set = set()
            for ds_ref in wb.get("embeddedDatasources") or []:
                ds_id = ds_ref.get("id") or ""
                if not ds_id:
                    continue
                for t in (embedded_by_id.get(ds_id, {}).get("upstreamTables") or []):
                    md_api_keys.add(_table_key(t))

            extras = [table for table in xml_tables if _table_key(table) not in md_api_keys]
            if not extras:
                continue

            synth_ds_id = f"_xml_supplement_{wb_luid}"
            wb.setdefault("embeddedDatasources", []).append(
                {"id": synth_ds_id, "name": XML_SUPPLEMENT_NAME}
            )
            embedded_by_id[synth_ds_id] = {
                "id": synth_ds_id,
                "name": XML_SUPPLEMENT_NAME,
                "hasExtracts": False,
                "upstreamTables": extras,
            }
            print(
                f"  +{len(extras)} table(s) from XML for workbook '{wb.get('name', '?')}'",
                flush=True,
            )

    # ----- PDS side: every PDS whose tables we'll emit (standalone or workbook-referenced) ----- #
    target_pds_luids = set(standalone_pds_by_luid.keys()) | {
        pds["luid"]
        for wb in workbooks
        for pds in (wb.get("upstreamDatasources") or [])
        if pds.get("luid")
    }
    if target_pds_luids:
        print(
            f"[{site_name}] xml-fallback: downloading {len(target_pds_luids)} published datasources...",
            flush=True,
        )
        for pds_luid in target_pds_luids:
            try:
                download_path = server.datasources.download(
                    pds_luid, filepath=str(TEMP_DIR), include_extract=False
                )
            except Exception as exc:
                print(f"  download failed for pds {pds_luid[:8]}: {exc}", file=sys.stderr)
                continue
            try:
                xml = open_tableau_xml(Path(download_path))
                findings = parse_workbook_xml(xml)
            except Exception as exc:
                print(f"  parse failed for pds {pds_luid[:8]}: {exc}", file=sys.stderr)
                continue

            expanded: list[dict] = []
            for finding in findings:
                expanded.extend(expand_custom_sql(finding))
            xml_tables = [
                _xml_finding_to_table_dict(finding)
                for finding in expanded
                if finding.get("kind") in ("table", "custom_sql_parsed")
            ]
            if not xml_tables:
                continue

            existing = pds_tables_by_luid.get(pds_luid) or []
            existing_keys = {_table_key(t) for t in existing}
            added = 0
            for table in xml_tables:
                if _table_key(table) in existing_keys:
                    continue
                existing.append(table)
                existing_keys.add(_table_key(table))
                added += 1
            pds_tables_by_luid[pds_luid] = existing
            if added:
                pds_name = (all_pds_by_luid.get(pds_luid) or {}).get("name") or "?"
                print(
                    f"  +{added} table(s) from XML for PDS '{pds_name}' "
                    f"(luid {pds_luid[:8]})",
                    flush=True,
                )


# --------------------------------------------------------------------------- #
# Per-site extraction
# --------------------------------------------------------------------------- #

def extract_site(
    site_name: str,
    cfg: dict,
    api_version: str,
    names_filter: dict[str, list[tuple[str, str]]] | None = None,
    xml_fallback: bool = False,
) -> list[dict]:
    """Run the five-pass extraction against one site and return its flattened rows."""
    auth = TSC.PersonalAccessTokenAuth(
        cfg["pat_name"], cfg["pat_secret"], cfg["site_content_url"]
    )
    server = TSC.Server(cfg["server_url"])
    server.version = api_version
    filter_cfg = cfg.get("project_filter")

    extracted_at = datetime.now(timezone.utc).isoformat()
    rows: list[dict] = []

    with safe_signin(server, auth):
        # REST: project hierarchy + asset->project mapping
        projects = list(TSC.Pager(server.projects))
        path_by_luid = build_project_paths(projects)
        wb_proj = project_id_by_luid(server.workbooks)
        ds_proj = project_id_by_luid(server.datasources)

        # ----- Pass 1: workbooks ----- #
        print(f"[{site_name}] Pass 1: listing workbooks...", flush=True)
        workbooks: list[dict] = []
        for wb in paginate_adaptive(server, auth, WB_LIST_QUERY, "workbooksConnection", 50):
            wb["project_path"] = path_by_luid.get(
                wb_proj.get(wb.get("luid") or ""), wb.get("projectName") or ""
            )
            workbooks.append(wb)
            print(
                f"[{site_name}]   wb: {wb['project_path']} / {wb.get('name', '?')}",
                flush=True,
            )
        total_workbooks = len(workbooks)
        if filter_cfg:
            workbooks = [
                wb for wb in workbooks
                if _passes_filter(wb.get("project_path") or "", filter_cfg)
            ]
            print(
                f"[{site_name}]   project_filter: kept {len(workbooks)}/{total_workbooks} workbooks",
                flush=True,
            )
        # Sort depth-first by project path so the heavy passes traverse the project
        # tree in a stable, human-trackable order. The user can read the per-item log
        # lines to estimate progress (e.g., "we're already past Marketing/").
        workbooks.sort(key=lambda wb: (
            _normalize_path(wb.get("project_path") or ""),
            (wb.get("name") or "").lower(),
        ))
        if names_filter is not None:
            wb_entries = names_filter.get("workbook") or []
            count_before = len(workbooks)
            kept_workbooks: list[dict] = []
            for wb in workbooks:
                matched = _matches_input_entry(
                    wb.get("name") or "", wb.get("project_path") or "", wb_entries
                )
                if matched is not None:
                    wb["_matched_input_name"], wb["_matched_input_link"] = matched
                    kept_workbooks.append(wb)
            workbooks = kept_workbooks
            seen = {wb["_matched_input_name"] for wb in workbooks}
            unmatched = [(input_name, input_link) for input_name, _, input_link in wb_entries if input_name not in seen]
            print(
                f"[{site_name}]   names-csv: kept {len(workbooks)}/{count_before} workbooks "
                f"(unmatched inputs: {len(unmatched)})",
                flush=True,
            )
            for input_name, input_link in unmatched:
                link_suffix = f"   (link: {input_link})" if input_link else ""
                print(f"[{site_name}]     no workbook match for: '{input_name}'{link_suffix}", file=sys.stderr)
        if filter_cfg is None and names_filter is None:
            print(f"[{site_name}]   total: {total_workbooks} workbooks", flush=True)

        eds_name_by_id: dict[str, str] = {}
        embedded_ds_ids: set[str] = set()
        for wb in workbooks:
            for ds in wb.get("embeddedDatasources") or []:
                if ds.get("id"):
                    embedded_ds_ids.add(ds["id"])
                    eds_name_by_id[ds["id"]] = ds.get("name") or ""

        wb_upstream_pds_luids: set[str] = {
            pds["luid"]
            for wb in workbooks
            for pds in (wb.get("upstreamDatasources") or [])
            if pds.get("luid")
        }

        # ----- Pass 2: per-embedded-DS upstream tables + CSQLs ----- #
        print(
            f"[{site_name}] Pass 2: {len(embedded_ds_ids)} embedded datasources...",
            flush=True,
        )
        embedded_by_id: dict[str, dict] = {}
        # eds_to_csqls is reserved for future use (Field-traversal or another API path);
        # for now it stays empty since EmbeddedDatasource doesn't expose upstreamCustomSQLTables.
        eds_to_csqls: dict[str, list[str]] = defaultdict(list)
        embedded_ok = embedded_skipped = 0
        eds_total = len(embedded_ds_ids)
        for i, ds_id in enumerate(sorted(embedded_ds_ids), 1):
            response = query_one(server, auth, EMBEDDED_DS_QUERY, {"id": ds_id}, label="embeddedDS")
            if response and response.get("embeddedDatasources"):
                embedded_ds = response["embeddedDatasources"][0]
                embedded_by_id[ds_id] = embedded_ds
                embedded_ok += 1
            else:
                embedded_skipped += 1
            if i % 25 == 0 or i == eds_total:
                latest_name = eds_name_by_id.get(ds_id, "?")
                print(
                    f"[{site_name}]   pass2 {i}/{eds_total} (ok={embedded_ok}, skipped={embedded_skipped}) latest: {latest_name}",
                    flush=True,
                )

        # ----- Pass 3a: published-DS list ----- #
        print(f"[{site_name}] Pass 3a: listing published datasources...", flush=True)
        all_pds: list[dict] = []
        for pds in paginate_adaptive(server, auth, PDS_LIST_QUERY, "publishedDatasourcesConnection", 100):
            pds["project_path"] = path_by_luid.get(
                ds_proj.get(pds.get("luid") or ""), pds.get("projectName") or ""
            )
            all_pds.append(pds)
            print(
                f"[{site_name}]   pds: {pds['project_path']} / {pds.get('name', '?')}",
                flush=True,
            )
        all_pds_by_luid: dict[str, dict] = {p["luid"]: p for p in all_pds if p.get("luid")}
        total_pds = len(all_pds_by_luid)
        if filter_cfg:
            standalone_pds_by_luid = {
                luid: pds
                for luid, pds in all_pds_by_luid.items()
                if _passes_filter(pds.get("project_path") or "", filter_cfg)
            }
            print(
                f"[{site_name}]   project_filter: kept {len(standalone_pds_by_luid)}/{total_pds} published datasources for standalone rows",
                flush=True,
            )
        else:
            standalone_pds_by_luid = dict(all_pds_by_luid)
        # Re-build the dict in depth-first order for stable iteration.
        standalone_pds_by_luid = dict(sorted(
            standalone_pds_by_luid.items(),
            key=lambda kv: (
                _normalize_path(kv[1].get("project_path") or ""),
                (kv[1].get("name") or "").lower(),
            ),
        ))
        if names_filter is not None:
            pds_entries = names_filter.get("published_datasource") or []
            count_before = len(standalone_pds_by_luid)
            kept_pds: dict[str, dict] = {}
            for luid, pds in standalone_pds_by_luid.items():
                matched = _matches_input_entry(
                    pds.get("name") or "", pds.get("project_path") or "", pds_entries
                )
                if matched is not None:
                    pds["_matched_input_name"], pds["_matched_input_link"] = matched
                    kept_pds[luid] = pds
            standalone_pds_by_luid = kept_pds
            seen = {pds.get("_matched_input_name") for pds in kept_pds.values()}
            unmatched = [(input_name, input_link) for input_name, _, input_link in pds_entries if input_name not in seen]
            print(
                f"[{site_name}]   names-csv: kept {len(standalone_pds_by_luid)}/{count_before} published datasources "
                f"(unmatched inputs: {len(unmatched)})",
                flush=True,
            )
            for input_name, input_link in unmatched:
                link_suffix = f"   (link: {input_link})" if input_link else ""
                print(f"[{site_name}]     no published-DS match for: '{input_name}'{link_suffix}", file=sys.stderr)
        if filter_cfg is None and names_filter is None:
            print(f"[{site_name}]   total: {total_pds} published datasources", flush=True)

        # ----- Pass 3b: per-PDS upstream tables ----- #
        all_pds_luids_to_fetch = set(standalone_pds_by_luid.keys()) | wb_upstream_pds_luids
        print(
            f"[{site_name}] Pass 3b: tables for {len(all_pds_luids_to_fetch)} published datasources...",
            flush=True,
        )
        pds_tables_by_luid: dict[str, list[dict]] = {}
        pds_to_csqls: dict[str, list[str]] = defaultdict(list)  # populated in Pass 4
        pds_ok = pds_skipped = 0
        pds_name_by_luid = {luid: pds.get("name") or "" for luid, pds in all_pds_by_luid.items()}
        pds_total = len(all_pds_luids_to_fetch)
        for i, luid in enumerate(sorted(all_pds_luids_to_fetch), 1):
            response = query_one(server, auth, PDS_TABLES_QUERY, {"luid": luid}, label="pdsTables")
            if response and response.get("publishedDatasources"):
                pds_response = response["publishedDatasources"][0]
                pds_tables_by_luid[luid] = pds_response.get("upstreamTables") or []
                pds_ok += 1
            else:
                pds_tables_by_luid[luid] = []
                pds_skipped += 1
            if i % 25 == 0 or i == pds_total:
                latest_name = pds_name_by_luid.get(luid, "?")
                print(
                    f"[{site_name}]   pass3b {i}/{pds_total} (ok={pds_ok}, skipped={pds_skipped}) latest: {latest_name}",
                    flush=True,
                )

        # ----- Pass 4: paginated top-level CustomSQLTables (+ pds_to_csqls map) ----- #
        # eds_to_csqls comes from Pass 2 (EmbeddedDatasource.upstreamCustomSQLTables).
        # pds_to_csqls comes from CustomSQLTable.downstreamDatasources here, since
        # PublishedDatasource has no upstreamCustomSQLTables field in API 3.21.
        print(f"[{site_name}] Pass 4: listing custom SQL tables...", flush=True)
        csql_by_id: dict[str, dict] = {}
        csql_count = 0
        for csql in paginate_adaptive(server, auth, CSQL_LIST_QUERY, "customSQLTablesConnection", 50):
            cid = csql.get("id")
            if not cid:
                continue
            csql_by_id[cid] = csql
            for ds in csql.get("downstreamDatasources") or []:
                pds_luid = ds.get("luid")
                if pds_luid:
                    pds_to_csqls[pds_luid].append(cid)
            csql_count += 1
            if csql_count % 25 == 0:
                csql_name = (csql.get("name") or "?")[:60]
                print(f"[{site_name}]   pass4 {csql_count} csqls (latest: {csql_name})", flush=True)
        print(f"[{site_name}]   total: {len(csql_by_id)} custom SQL tables", flush=True)

        # ----- XML fallback (optional, supplement mode) ----- #
        if xml_fallback:
            _apply_xml_fallback(
                site_name=site_name,
                server=server,
                workbooks=workbooks,
                embedded_by_id=embedded_by_id,
                eds_to_csqls=eds_to_csqls,
                all_pds_by_luid=all_pds_by_luid,
                pds_tables_by_luid=pds_tables_by_luid,
                pds_to_csqls=pds_to_csqls,
                standalone_pds_by_luid=standalone_pds_by_luid,
            )

        # ----- Pass 5: parse all CSQL queries ----- #
        print(f"[{site_name}] Pass 5: parsing {len(csql_by_id)} custom SQL queries...", flush=True)
        parsed_by_id: dict[str, tuple[str, object]] = {}
        for cid, csql in csql_by_id.items():
            database = csql.get("database") or {}
            parsed_by_id[cid] = parse_custom_sql(
                csql.get("query") or "", database.get("connectionType") or ""
            )
        parsed_ok = sum(1 for parse_status, _ in parsed_by_id.values() if parse_status == "parsed")
        print(
            f"[{site_name}]   parsed {parsed_ok}/{len(parsed_by_id)} successfully",
            flush=True,
        )

        # ----- Emit rows ----- #
        for wb in workbooks:
            base_wb = _empty_row(site_name, extracted_at)
            _set_workbook(base_wb, wb)
            if wb.get("_matched_input_name"):
                base_wb["matched_input_name"] = wb["_matched_input_name"]
            if wb.get("_matched_input_link"):
                base_wb["matched_input_link"] = wb["_matched_input_link"]

            embedded_refs = wb.get("embeddedDatasources") or []
            upstream_pds_refs = wb.get("upstreamDatasources") or []

            if not embedded_refs and not upstream_pds_refs:
                rows.append(dict(base_wb))
                continue

            for eds_ref in embedded_refs:
                eds_id = eds_ref.get("id") or ""
                eds_full = embedded_by_id.get(eds_id)
                base = dict(base_wb)
                _set_embedded_ds(base, eds_ref, eds_full)

                db_tables = (eds_full or {}).get("upstreamTables") or []
                csql_ids_for_eds = eds_to_csqls.get(eds_id, [])

                for t in db_tables:
                    _emit_db_table_row(rows, base, t)
                if not db_tables and not csql_ids_for_eds:
                    _emit_no_table_row(rows, base)
                for cid in csql_ids_for_eds:
                    csql = csql_by_id.get(cid)
                    if not csql:
                        continue
                    parse_status, parsed_value = parsed_by_id.get(cid, ("not_attempted", ""))
                    _emit_csql_rows(rows, base, csql, parse_status, parsed_value)

            for pds_ref in upstream_pds_refs:
                pds_luid = pds_ref.get("luid") or ""
                pds_full = all_pds_by_luid.get(pds_luid)
                base = dict(base_wb)
                _set_published_ds(base, pds_ref, pds_full)

                db_tables = pds_tables_by_luid.get(pds_luid) or []
                csql_ids_for_pds = pds_to_csqls.get(pds_luid, [])

                for t in db_tables:
                    _emit_db_table_row(rows, base, t)
                if not db_tables and not csql_ids_for_pds:
                    _emit_no_table_row(rows, base)
                for cid in csql_ids_for_pds:
                    csql = csql_by_id.get(cid)
                    if not csql:
                        continue
                    parse_status, parsed_value = parsed_by_id.get(cid, ("not_attempted", ""))
                    _emit_csql_rows(rows, base, csql, parse_status, parsed_value)

        # Standalone published-DS rows: every filter-allowed PDS regardless of workbook usage.
        for pds_luid, pds_full in standalone_pds_by_luid.items():
            base = _empty_row(site_name, extracted_at)
            _set_published_ds(base, None, pds_full)
            if pds_full.get("_matched_input_name"):
                base["matched_input_name"] = pds_full["_matched_input_name"]
            if pds_full.get("_matched_input_link"):
                base["matched_input_link"] = pds_full["_matched_input_link"]

            db_tables = pds_tables_by_luid.get(pds_luid) or []
            csql_ids_for_pds = pds_to_csqls.get(pds_luid, [])

            for t in db_tables:
                _emit_db_table_row(rows, base, t)
            if not db_tables and not csql_ids_for_pds:
                _emit_no_table_row(rows, base)
            for cid in csql_ids_for_pds:
                csql = csql_by_id.get(cid)
                if not csql:
                    continue
                parse_status, parsed_value = parsed_by_id.get(cid, ("not_attempted", ""))
                _emit_csql_rows(rows, base, csql, parse_status, parsed_value)

    return rows


# --------------------------------------------------------------------------- #
# Deduped view + entry point
# --------------------------------------------------------------------------- #

def _deduped_workbook_table_rows(rows: list[dict]) -> list[dict]:
    """Collapse the verbose (workbook × datasource × table) view into one row
    per (workbook, table). For each table touched by a workbook, list every
    datasource (embedded + published) that brings it in, plus whether any
    instance came from custom SQL and which lineage_source(s) provided it.
    """
    from collections import defaultdict
    grouped: dict[tuple, dict] = {}
    datasource_names_by_key: dict[tuple, set[str]] = defaultdict(set)
    lineage_sources_by_key: dict[tuple, set[str]] = defaultdict(set)
    custom_sql_by_key: dict[tuple, bool] = defaultdict(bool)
    for row in rows:
        table = row.get("table_full_name") or ""
        if not table:
            continue
        key = (row.get("site_name", ""), row.get("workbook_luid", ""), table)
        if key not in grouped:
            grouped[key] = {
                "site_name": row.get("site_name", ""),
                "workbook_luid": row.get("workbook_luid", ""),
                "workbook_name": row.get("workbook_name", ""),
                "workbook_project_path": row.get("workbook_project_path", ""),
                "table_full_name": table,
                "connection_type": row.get("connection_type", ""),
                "database_name": row.get("database_name", ""),
                "schema": row.get("schema", ""),
                "table_name": row.get("table_name", ""),
                "extracted_at": row.get("extracted_at", ""),
            }
        datasource_name = (row.get("published_datasource_name")
                           or row.get("embedded_datasource_name") or "")
        if datasource_name:
            datasource_names_by_key[key].add(datasource_name)
        lineage_source = row.get("lineage_source") or ""
        if lineage_source:
            lineage_sources_by_key[key].add(lineage_source)
        if str(row.get("is_custom_sql") or "").lower() == "true":
            custom_sql_by_key[key] = True
    out: list[dict] = []
    for key, base in grouped.items():
        base["datasource_count"] = len(datasource_names_by_key[key])
        base["datasources"] = "; ".join(sorted(datasource_names_by_key[key]))
        base["lineage_sources"] = "; ".join(sorted(lineage_sources_by_key[key]))
        base["is_custom_sql_any"] = "True" if custom_sql_by_key[key] else "False"
        out.append(base)
    return out


def load_config() -> dict:
    """Load and return the parsed config.json."""
    with CONFIG_PATH.open() as config_file:
        return json.load(config_file)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--site", default="", help="process only the named site (default: all)")
    parser.add_argument(
        "--names-csv",
        type=Path,
        help="CSV with columns kind/name/project_path to scope the run to listed assets",
    )
    parser.add_argument(
        "--xml-fallback",
        action="store_true",
        help="When Metadata API returns empty upstream tables for an asset, download "
             "its TWB/TDS file and parse the XML to recover the table refs. Marks those "
             "rows with lineage_source=xml_fallback. Adds significant runtime — best "
             "paired with --names-csv to scope the work.",
    )
    args = parser.parse_args()

    cfg = load_config()
    api_version = cfg.get("api_version", "3.21")
    sites = cfg.get("sites") or {}
    if args.site:
        if args.site not in sites:
            print(
                f"site '{args.site}' not in config.json (known: {sorted(sites.keys())})",
                file=sys.stderr,
            )
            return 2
        sites = {args.site: sites[args.site]}

    names_filter = None
    if args.names_csv:
        names_filter = load_names_csv(args.names_csv)
        wb_total = len(names_filter.get("workbook") or [])
        pds_total = len(names_filter.get("published_datasource") or [])
        print(
            f"names-csv: {wb_total} workbook entries, {pds_total} published-DS entries",
            flush=True,
        )

    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    # New filename convention: {site}_{intent}_{layer}_{variant}[_{qualifier}]_{ts}.csv
    site_label = args.site or "multisite"
    qualifier = "_targeted" if names_filter is not None else ""
    out_path = OUTPUT_DIR / f"{site_label}_upstream_workbooks_verbose{qualifier}_{stamp}.csv"
    out_path_deduped = OUTPUT_DIR / f"{site_label}_upstream_workbooks_deduped{qualifier}_{stamp}.csv"

    all_rows: list[dict] = []
    for site_name, site_cfg in sites.items():
        print(f"=== {site_name} ({site_cfg['server_url']}) ===", flush=True)
        site_rows = extract_site(
            site_name, site_cfg, api_version, names_filter, xml_fallback=args.xml_fallback
        )
        print(f"[{site_name}] emitted {len(site_rows)} rows", flush=True)
        all_rows.extend(site_rows)

    with out_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(all_rows)
    print(f"Wrote {len(all_rows)} rows -> {out_path}")

    # Deduped view: one row per (site, workbook_luid, table_full_name). Datasources
    # and CSQL table refs that touch the same upstream table are collapsed into a
    # single row with the datasource list semicolon-joined.
    deduped = _deduped_workbook_table_rows(all_rows)
    with out_path_deduped.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=DEDUPED_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(deduped)
    print(f"Wrote {len(deduped)} deduped rows -> {out_path_deduped}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
