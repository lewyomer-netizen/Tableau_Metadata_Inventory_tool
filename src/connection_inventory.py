"""Connection-scoped inventory — given a site + connection type (athena,
redshift, snowflake, bigquery, etc.), emit four CSVs that answer "what does
this connection power":

  * tables       — every table the inventory has on this connection
  * workbooks    — every workbook with at least one upstream from this conn
  * datasources  — every embedded / published datasource on this conn
  * edges        — verbose (table × consumer) view (matches the canonical
                   inventory schema, just filtered by connection_type)

Reads existing inventory CSVs from output/ — no API calls. Falls back to
legacy filenames (`tableau_inventory_targeted_*`, `workbook_xml_*`) when the
new convention names aren't present.

Usage:
    python -m src.connection_inventory --site oldSite --connection athena
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_DIR = ROOT / "output"


# --------------------------------------------------------------------------- #
# Source CSV discovery
# --------------------------------------------------------------------------- #

def _pick_freshest(patterns: list[str]) -> Path | None:
    """First match wins (priority order); within a pattern, freshest by mtime."""
    for pattern in patterns:
        candidates = sorted(OUTPUT_DIR.glob(pattern), key=lambda path: path.stat().st_mtime, reverse=True)
        if candidates:
            return candidates[0]
    return None


def _read(path: Path | None) -> list[dict]:
    """Read a CSV into a list of dict rows; empty list when the path is missing."""
    if not path or not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _load_inventory_csvs(site: str) -> tuple[list[dict], list[dict]]:
    """Returns (canonical_rows, xml_rows). Either may be empty if the
    corresponding CSV doesn't exist.

    canonical = main.py output (API + XML fallback). Has full owner/project
    metadata.
    xml = parse_workbook_xml output. Covers tables the API missed; fewer
    metadata columns.
    """
    canonical_path = _pick_freshest([
        f"{site}_upstream_workbooks_verbose_*.csv",
        "tableau_inventory_targeted_*.csv",
        "tableau_inventory_*.csv",
    ])
    xml_path = _pick_freshest([
        f"{site}_upstream_workbooks-xml_verbose_*.csv",
        "workbook_xml_*.csv",
    ])

    canonical_rows = _read(canonical_path)
    xml_rows = _read(xml_path)
    if canonical_path:
        print(f"canonical lineage: {canonical_path.name} ({len(canonical_rows):,} rows)", flush=True)
    if xml_path:
        print(f"XML lineage:       {xml_path.name} ({len(xml_rows):,} rows)", flush=True)
    if not canonical_rows and not xml_rows:
        print("error: no inventory CSVs found in output/ — run main.py and/or "
              "parse_workbook_xml first.", file=sys.stderr)
    return canonical_rows, xml_rows


# --------------------------------------------------------------------------- #
# Filtering + normalization
# --------------------------------------------------------------------------- #

def _infer_workbook_via_pds(xml_rows: list[dict]) -> list[dict]:
    """Synthesize workbook→table rows by following the published-DS chain.

    parse_workbook_xml emits two row shapes in the same CSV:
      (a) workbook rows with `datasource_kind='published_reference'` and
          `datasource_luid=X` — the workbook just references the PDS; its
          XML carries no table info.
      (b) `asset_kind='published_datasource'`, `asset_luid=X` rows with
          actual `connection_class` and table info.

    For each (a) row we look up matching (b) rows and emit a fan-out:
    one row per (workbook × PDS table) so a connection_type filter
    surfaces the workbook even though its own XML never mentioned the
    underlying engine.
    """
    # Build PDS luid -> list of pds-self rows
    pds_by_luid: dict[str, list[dict]] = defaultdict(list)
    for row in xml_rows:
        if row.get("asset_kind") == "published_datasource" and row.get("asset_luid"):
            pds_by_luid[row["asset_luid"]].append(row)

    inferred_rows: list[dict] = []
    seen: set[tuple] = set()  # dedupe (workbook_luid, table_full_name)
    for row in xml_rows:
        if row.get("asset_kind") != "workbook":
            continue
        if row.get("datasource_kind") != "published_reference":
            continue
        pds_luid = row.get("datasource_luid") or ""
        if not pds_luid:
            continue
        wb_luid = row.get("asset_luid") or ""
        wb_name = row.get("asset_name") or ""
        wb_path = row.get("asset_project_path") or ""
        for pds in pds_by_luid.get(pds_luid, []):
            table_full = pds.get("table_full_name") or ""
            key = (wb_luid, table_full or f"{pds.get('database','')}.{pds.get('schema','')}.{pds.get('table','')}")
            if not key[1] or key in seen:
                continue
            seen.add(key)
            inferred_rows.append({
                "source": "xml-via-pds",
                "site_name": row.get("site_name", ""),
                "connection_type": (pds.get("connection_class") or "").lower(),
                "database_name": pds.get("database", ""),
                "schema": pds.get("schema", ""),
                "table_name": pds.get("table", ""),
                "table_full_name": table_full,
                "table_id": "",
                "table_kind": ("CustomSQLTable" if pds.get("kind", "").startswith("custom_sql")
                               else "DatabaseTable"),
                "workbook_luid": wb_luid,
                "workbook_name": wb_name,
                "workbook_project_path": wb_path,
                "workbook_owner_name": "",
                "workbook_owner_email": "",
                "datasource_kind": "published",
                "datasource_luid": pds_luid,
                "datasource_name": row.get("datasource_name", "") or pds.get("asset_name", ""),
                "datasource_project_path": pds.get("asset_project_path", ""),
                "is_custom_sql": ("True" if pds.get("kind", "").startswith("custom_sql") else "False"),
                "lineage_source": "xml_pds_chain",
                "extracted_at": row.get("extracted_at", ""),
            })
    return inferred_rows


def _matches_connection(value: str, target: str) -> bool:
    """Case-insensitive substring match. `value` may be a full connector class
    like 'cloudfile:googledrive-excel-direct'; matching on substring lets the
    user type either 'googledrive' or 'cloudfile'."""
    if not value or not target:
        return False
    return target.lower() in value.lower()


def _normalize_canonical(row: dict) -> dict:
    """Project main.py's columns to a shared shape so canonical + xml rows can
    be merged."""
    return {
        "source": "canonical",
        "site_name": row.get("site_name", ""),
        "connection_type": (row.get("connection_type") or "").lower(),
        "database_name": row.get("database_name", "") or row.get("database", ""),
        "schema": row.get("schema", ""),
        "table_name": row.get("table_name", "") or row.get("table", ""),
        "table_full_name": row.get("table_full_name", ""),
        "table_id": row.get("table_id", ""),
        "table_kind": ("CustomSQLTable" if (row.get("is_custom_sql") or "").lower() == "true"
                       else ("DatabaseTable" if (row.get("table_id") or "") else "")),
        "workbook_luid": row.get("workbook_luid", ""),
        "workbook_name": row.get("workbook_name", ""),
        "workbook_project_path": row.get("workbook_project_path", ""),
        "workbook_owner_name": row.get("workbook_owner_name", ""),
        "workbook_owner_email": row.get("workbook_owner_email", ""),
        "datasource_kind": ("published" if (row.get("published_datasource_name") or "")
                            else "embedded"),
        "datasource_luid": row.get("published_datasource_luid", ""),
        "datasource_name": (row.get("published_datasource_name")
                            or row.get("embedded_datasource_name") or ""),
        "datasource_project_path": row.get("published_datasource_project_path", ""),
        "is_custom_sql": row.get("is_custom_sql", ""),
        "lineage_source": row.get("lineage_source", ""),
        "extracted_at": row.get("extracted_at", ""),
    }


def _normalize_xml(row: dict) -> dict:
    """parse_workbook_xml uses slightly different column names."""
    return {
        "source": "xml",
        "site_name": row.get("site_name", ""),
        "connection_type": (row.get("connection_class") or row.get("connection_type") or "").lower(),
        "database_name": row.get("database", "") or row.get("database_name", ""),
        "schema": row.get("schema", ""),
        "table_name": row.get("table", "") or row.get("table_name", ""),
        "table_full_name": row.get("table_full_name", ""),
        "table_id": "",                  # XML doesn't have the API's table_id
        "table_kind": ("CustomSQLTable" if row.get("kind", "").startswith("custom_sql")
                       else "DatabaseTable"),
        "workbook_luid": row.get("asset_luid", ""),
        "workbook_name": row.get("asset_name", ""),
        "workbook_project_path": row.get("asset_project_path", ""),
        "workbook_owner_name": "",
        "workbook_owner_email": "",
        "datasource_kind": (row.get("datasource_kind") or ""),
        "datasource_luid": row.get("datasource_luid", ""),
        "datasource_name": row.get("datasource_name", ""),
        "datasource_project_path": "",
        "is_custom_sql": ("True" if row.get("kind", "").startswith("custom_sql") else "False"),
        "lineage_source": "xml_only",
        "extracted_at": row.get("extracted_at", ""),
    }


# --------------------------------------------------------------------------- #
# Output schemas
# --------------------------------------------------------------------------- #

EDGES_COLUMNS = [
    "site_name", "extracted_at",
    "connection_type", "database_name", "schema", "table_name", "table_full_name",
    "table_kind", "table_id",
    "workbook_luid", "workbook_name", "workbook_project_path",
    "workbook_owner_name", "workbook_owner_email",
    "datasource_kind", "datasource_luid", "datasource_name", "datasource_project_path",
    "is_custom_sql",
    "lineage_source",   # metadata_api | xml_fallback | xml_only
    "row_sources",      # semicolon-joined: canonical;xml — which CSVs the edge appeared in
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
# Aggregation
# --------------------------------------------------------------------------- #

def aggregate(filtered: list[dict]) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Returns (edges_rows, tables_rows, workbooks_rows, datasources_rows)."""
    extracted_at = filtered[0]["extracted_at"] if filtered else ""
    site = filtered[0]["site_name"] if filtered else ""

    # ---- edges: dedupe by (table_full_name, workbook_luid, datasource_name).
    # `row_sources` records whether the edge came from the canonical CSV, the
    # XML CSV, or both.
    edge_key = lambda row: (row["table_full_name"] or f"{row['database_name']}.{row['schema']}.{row['table_name']}",
                            row["workbook_luid"], row["datasource_name"], row["is_custom_sql"])
    edges_map: dict[tuple, dict] = {}
    edges_sources: dict[tuple, set[str]] = defaultdict(set)
    for row in filtered:
        key = edge_key(row)
        if key not in edges_map:
            edges_map[key] = {column: row.get(column, "") for column in EDGES_COLUMNS if column != "row_sources"}
        edges_sources[key].add(row["source"])
    edges_rows = []
    for key, base in edges_map.items():
        base["row_sources"] = "; ".join(sorted(edges_sources[key]))
        edges_rows.append(base)

    # ---- tables: one row per table_full_name (or db.schema.table fallback).
    table_key = lambda row: (
        row["table_full_name"] or f"{row['database_name']}.{row['schema']}.{row['table_name']}"
    )
    tables_acc: dict[str, dict] = {}
    table_wbs: dict[str, set[str]] = defaultdict(set)
    table_dss: dict[str, set[str]] = defaultdict(set)
    for row in filtered:
        key = table_key(row)
        if not key:
            continue
        if key not in tables_acc:
            tables_acc[key] = {
                "site_name": row["site_name"],
                "extracted_at": row["extracted_at"],
                "connection_type": row["connection_type"],
                "database_name": row["database_name"],
                "schema": row["schema"],
                "table_name": row["table_name"],
                "table_full_name": row["table_full_name"] or key,
                "table_kind": row["table_kind"],
                "table_id": row["table_id"],
            }
        if row["workbook_name"]:
            table_wbs[key].add(row["workbook_name"])
        if row["datasource_name"]:
            table_dss[key].add(row["datasource_name"])
    tables_rows = []
    for key, base in tables_acc.items():
        base["workbook_count"] = len(table_wbs[key])
        base["workbook_names"] = "; ".join(sorted(table_wbs[key]))
        base["datasource_count"] = len(table_dss[key])
        base["datasource_names"] = "; ".join(sorted(table_dss[key]))
        tables_rows.append(base)

    # ---- workbooks: one row per workbook_luid.
    wb_acc: dict[str, dict] = {}
    wb_tables: dict[str, set[str]] = defaultdict(set)
    wb_dss: dict[str, set[str]] = defaultdict(set)
    for row in filtered:
        key = row["workbook_luid"] or row["workbook_name"]
        if not key:
            continue
        if key not in wb_acc:
            wb_acc[key] = {
                "site_name": row["site_name"],
                "extracted_at": row["extracted_at"],
                "workbook_luid": row["workbook_luid"],
                "workbook_name": row["workbook_name"],
                "workbook_project_path": row["workbook_project_path"],
                "workbook_owner_name": row["workbook_owner_name"],
                "workbook_owner_email": row["workbook_owner_email"],
                "connection_type": row["connection_type"],
            }
        table_full = row["table_full_name"] or f"{row['database_name']}.{row['schema']}.{row['table_name']}"
        if table_full:
            wb_tables[key].add(table_full)
        if row["datasource_name"]:
            wb_dss[key].add(row["datasource_name"])
    workbooks_rows = []
    for key, base in wb_acc.items():
        base["table_count"] = len(wb_tables[key])
        base["tables"] = "; ".join(sorted(wb_tables[key]))
        base["datasource_count"] = len(wb_dss[key])
        base["datasources"] = "; ".join(sorted(wb_dss[key]))
        workbooks_rows.append(base)

    # ---- datasources: one row per (datasource_kind, datasource_luid OR name).
    ds_acc: dict[tuple, dict] = {}
    ds_tables: dict[tuple, set[str]] = defaultdict(set)
    ds_wbs: dict[tuple, set[str]] = defaultdict(set)
    for row in filtered:
        # Key published DSes by LUID (stable across workbooks) and embedded
        # ones by name (LUID is N/A for embedded).
        key = (row["datasource_kind"],
               row["datasource_luid"] or row["datasource_name"])
        if not key[1]:
            continue
        if key not in ds_acc:
            ds_acc[key] = {
                "site_name": row["site_name"],
                "extracted_at": row["extracted_at"],
                "datasource_kind": row["datasource_kind"],
                "datasource_luid": row["datasource_luid"],
                "datasource_name": row["datasource_name"],
                "datasource_project_path": row["datasource_project_path"],
                "connection_type": row["connection_type"],
            }
        table_full = row["table_full_name"] or f"{row['database_name']}.{row['schema']}.{row['table_name']}"
        if table_full:
            ds_tables[key].add(table_full)
        if row["workbook_name"]:
            ds_wbs[key].add(row["workbook_name"])
    datasources_rows = []
    for key, base in ds_acc.items():
        base["table_count"] = len(ds_tables[key])
        base["tables"] = "; ".join(sorted(ds_tables[key]))
        base["workbook_count"] = len(ds_wbs[key])
        base["workbook_names"] = "; ".join(sorted(ds_wbs[key]))
        datasources_rows.append(base)

    return edges_rows, tables_rows, workbooks_rows, datasources_rows


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--site", required=True, help="Site label used in output filenames (e.g. oldSite)")
    parser.add_argument("--connection", "--connection-type", required=True,
                        dest="connection",
                        help="Connection type to filter by (case-insensitive substring). "
                             "Examples: athena, redshift, snowflake, bigquery, mysql.")
    args = parser.parse_args()

    canonical_rows, xml_rows = _load_inventory_csvs(args.site)
    if not canonical_rows and not xml_rows:
        return 2

    merged: list[dict] = []
    for row in canonical_rows:
        merged.append(_normalize_canonical(row))
    for row in xml_rows:
        merged.append(_normalize_xml(row))

    # PDS chain resolution: a workbook that only references a published
    # datasource (sqlproxy.X / federated.X) has no upstream table info in its
    # own XML — the actual `connection_class=athena` lives on the PDS row.
    # Synthesize workbook→table rows for these indirect references so a
    # filter on "athena" still surfaces those workbooks.
    inferred = _infer_workbook_via_pds(xml_rows)
    merged.extend(inferred)
    if inferred:
        print(f"inferred {len(inferred):,} workbook→PDS→table rows via published-DS chain",
              flush=True)

    filtered = [row for row in merged if _matches_connection(row["connection_type"], args.connection)]
    print(f"filtered: {len(filtered):,} rows match connection_type ~ {args.connection!r}", flush=True)
    if not filtered:
        print("(nothing to write — the lineage CSVs don't have any rows on this connection)",
              file=sys.stderr)
        return 1

    edges_rows, tables_rows, workbooks_rows, datasources_rows = aggregate(filtered)

    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    # Convention: {site}_downstream_connection-{conn}_{layer}_{ts}.csv
    # The {conn} slug must be filename-safe — replace any non-alnum with '-'.
    conn_slug = "".join(char if char.isalnum() else "-" for char in args.connection).strip("-").lower()

    def write(name: str, rows: list[dict], columns: list[str]) -> Path:
        path = OUTPUT_DIR / f"{args.site}_downstream_connection-{conn_slug}_{name}_{stamp}.csv"
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        print(f"wrote {len(rows):,} rows -> {path.name}", flush=True)
        return path

    write("edges_verbose", edges_rows, EDGES_COLUMNS)
    write("tables_deduped", tables_rows, TABLES_COLUMNS)
    write("workbooks_deduped", workbooks_rows, WORKBOOKS_COLUMNS)
    write("datasources_deduped", datasources_rows, DATASOURCES_COLUMNS)
    return 0


if __name__ == "__main__":
    sys.exit(main())
