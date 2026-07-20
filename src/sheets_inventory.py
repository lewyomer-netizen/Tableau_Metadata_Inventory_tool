"""Inventory Tableau sheets + dashboards across a site.

Outputs two CSVs:

  output/tableau_sheets_<utc>.csv         — one row per (worksheet | dashboard)
  output/tableau_sheet_fields_<utc>.csv   — sheet × field join (slim)

Pipeline:
  1. Paginated sheetsConnection      — worksheet master list (+ upstreamFields,
                                       upstreamTables, parentEmbeddedDatasources,
                                       containedInDashboards)
  2. Paginated dashboardsConnection  — dashboard master list (+ child sheets)
  3. Visibility XML pass (default ON): download each workbook's .twb/.twbx,
     parse the <windows> element. Sheets/dashboards present in <windows> are
     visible in the workbook navigation; those defined elsewhere but absent
     from <windows> are "hidden" by the workbook author. Adds is_visible
     column. Opt-out with --no-visibility (much faster but loses the flag).

Usage:
    python -m src.sheets_inventory --site oldSite
    python -m src.sheets_inventory --site oldSite --no-visibility
    python -m src.sheets_inventory --site oldSite --names-csv lists/scope.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import tableauserverclient as TSC

from src.main import (
    build_project_paths,
    load_names_csv,
    project_id_by_luid,
    _matches_input_entry,
)
from src.parse_workbook_xml import TEMP_DIR, open_workbook_xml
from src.tableau_client import paginate_adaptive, safe_signin, signin_for_site

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"
OUTPUT_DIR = ROOT / "output"


# --------------------------------------------------------------------------- #
# GraphQL queries
# --------------------------------------------------------------------------- #

SHEETS_QUERY = """
query($first: Int!, $after: String) {
  sheetsConnection(first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      luid
      name
      path
      createdAt
      updatedAt
      workbook { luid name }
      parentEmbeddedDatasources { id name }
      containedInDashboards { id name }
      upstreamFields { id name __typename }
      upstreamTables { id }
    }
  }
}
"""

DASHBOARDS_QUERY = """
query($first: Int!, $after: String) {
  dashboardsConnection(first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      luid
      name
      path
      createdAt
      updatedAt
      workbook { luid name }
      sheets { id name }
    }
  }
}
"""


# --------------------------------------------------------------------------- #
# Output schemas
# --------------------------------------------------------------------------- #

SHEETS_COLUMNS = [
    "site_name",
    "extracted_at",
    "workbook_luid",
    "workbook_name",
    "workbook_project_path",
    "sheet_kind",
    "sheet_id",
    "sheet_luid",
    "sheet_name",
    "sheet_path",
    "sheet_created_at",
    "sheet_updated_at",
    "contained_in_dashboards",
    "contains_sheets",
    "parent_embedded_datasource_ids",
    "upstream_field_count",
    "upstream_table_count",
    "is_visible",
]

SHEET_FIELDS_COLUMNS = [
    "site_name",
    "extracted_at",
    "workbook_luid",
    "workbook_name",
    "sheet_id",
    "sheet_name",
    "field_id",
    "field_name",
    "field_type",
]


# --------------------------------------------------------------------------- #
# Visibility (parsed from workbook .twb <windows>)
# --------------------------------------------------------------------------- #

def _windows_in_workbook_xml(xml_text: str) -> set[str]:
    """Return the set of window names (worksheets + dashboards) that appear in
    the workbook's <windows> element — these are the assets visible in the
    workbook navigation. Sheets/dashboards defined elsewhere in the .twb but
    absent from <windows> have been hidden by the author.
    """
    try:
        workbook_root = ET.fromstring(xml_text)
    except ET.ParseError:
        return set()
    window_names: set[str] = set()
    for window_el in workbook_root.iter("window"):
        window_name = window_el.get("name")
        if window_name:
            window_names.add(window_name)
    return window_names


def _compute_visibility(server, workbooks_to_check: list[dict]) -> dict[tuple[str, str], bool]:
    """For each workbook luid, download the .twbx, parse <windows>, return a
    map of (workbook_luid, sheet_or_dashboard_name) -> is_visible.

    Sequential: 1 download per workbook. Caller decides whether to invoke
    this — it's the slow part of the pipeline.
    """
    TEMP_DIR.mkdir(exist_ok=True)
    visibility_map: dict[tuple[str, str], bool] = {}
    total = len(workbooks_to_check)
    print(f"visibility: downloading {total} workbooks to parse <windows>...", flush=True)
    for position, workbook in enumerate(workbooks_to_check, 1):
        workbook_luid = workbook["luid"]
        try:
            downloaded_path = server.workbooks.download(
                workbook_luid, filepath=str(TEMP_DIR), include_extract=False
            )
        except Exception as download_error:
            print(f"  [{position}/{total}] download failed for {workbook.get('name', workbook_luid)}: {download_error}", file=sys.stderr)
            continue
        try:
            xml_text = open_workbook_xml(Path(downloaded_path))
        except Exception as read_error:
            print(f"  [{position}/{total}] xml read failed for {workbook.get('name', workbook_luid)}: {read_error}", file=sys.stderr)
            continue
        visible_names = _windows_in_workbook_xml(xml_text)
        for visible_name in visible_names:
            visibility_map[(workbook_luid, visible_name)] = True
        if position % 25 == 0 or position == total:
            print(f"  visibility {position}/{total}: parsed {len(visible_names)} windows in latest", flush=True)
    return visibility_map


# --------------------------------------------------------------------------- #
# Row construction
# --------------------------------------------------------------------------- #

def _worksheet_row(site_name: str, extracted_at: str, sheet: dict, project_path: str) -> dict:
    workbook = sheet.get("workbook") or {}
    embedded_datasources = sheet.get("parentEmbeddedDatasources") or []
    dashboards = sheet.get("containedInDashboards") or []
    upstream_fields = sheet.get("upstreamFields") or []
    upstream_tables = sheet.get("upstreamTables") or []
    return {
        "site_name": site_name,
        "extracted_at": extracted_at,
        "workbook_luid": workbook.get("luid") or "",
        "workbook_name": workbook.get("name") or "",
        "workbook_project_path": project_path,
        "sheet_kind": "worksheet",
        "sheet_id": sheet.get("id") or "",
        "sheet_luid": sheet.get("luid") or "",
        "sheet_name": sheet.get("name") or "",
        "sheet_path": sheet.get("path") or "",
        "sheet_created_at": sheet.get("createdAt") or "",
        "sheet_updated_at": sheet.get("updatedAt") or "",
        "contained_in_dashboards": ";".join(dashboard.get("name", "") for dashboard in dashboards),
        "contains_sheets": "",
        "parent_embedded_datasource_ids": ";".join(datasource.get("id", "") for datasource in embedded_datasources),
        "upstream_field_count": len(upstream_fields),
        "upstream_table_count": len(upstream_tables),
        "is_visible": "",
    }


def _dashboard_row(site_name: str, extracted_at: str, dashboard: dict, project_path: str) -> dict:
    workbook = dashboard.get("workbook") or {}
    child_sheets = dashboard.get("sheets") or []
    return {
        "site_name": site_name,
        "extracted_at": extracted_at,
        "workbook_luid": workbook.get("luid") or "",
        "workbook_name": workbook.get("name") or "",
        "workbook_project_path": project_path,
        "sheet_kind": "dashboard",
        "sheet_id": dashboard.get("id") or "",
        "sheet_luid": dashboard.get("luid") or "",
        "sheet_name": dashboard.get("name") or "",
        "sheet_path": dashboard.get("path") or "",
        "sheet_created_at": dashboard.get("createdAt") or "",
        "sheet_updated_at": dashboard.get("updatedAt") or "",
        "contained_in_dashboards": "",
        "contains_sheets": ";".join(child_sheet.get("name", "") for child_sheet in child_sheets),
        "parent_embedded_datasource_ids": "",
        "upstream_field_count": "",
        "upstream_table_count": "",
        "is_visible": "",
    }


def _sheet_field_rows(site_name: str, extracted_at: str, sheet: dict) -> list[dict]:
    workbook = sheet.get("workbook") or {}
    field_rows = []
    for field in sheet.get("upstreamFields") or []:
        field_rows.append({
            "site_name": site_name,
            "extracted_at": extracted_at,
            "workbook_luid": workbook.get("luid") or "",
            "workbook_name": workbook.get("name") or "",
            "sheet_id": sheet.get("id") or "",
            "sheet_name": sheet.get("name") or "",
            "field_id": field.get("id") or "",
            "field_name": field.get("name") or "",
            "field_type": field.get("__typename") or "",
        })
    return field_rows


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def _wb_passes_names_filter(wb_luid: str, wb_name: str, project_path: str, names_filter: dict) -> bool:
    if not names_filter:
        return True
    entries = names_filter.get("workbook") or []
    return _matches_input_entry(wb_name, project_path, entries) is not None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--site", required=True, help="Site key from config.json")
    parser.add_argument(
        "--names-csv",
        type=Path,
        help="CSV with kind/name/project_path to scope to specific workbooks",
    )
    parser.add_argument(
        "--no-visibility",
        action="store_true",
        help="Skip the workbook XML download pass that derives is_visible. Faster, but is_visible stays empty.",
    )
    args = parser.parse_args()

    cfg = json.loads(CONFIG_PATH.read_text())
    server, auth = signin_for_site(cfg, args.site)
    extracted_at = datetime.now(timezone.utc).isoformat()
    names_filter = load_names_csv(args.names_csv) if args.names_csv else None

    sheet_rows: list[dict] = []
    sheet_field_rows: list[dict] = []
    workbooks_seen: dict[str, dict] = {}

    with safe_signin(server, auth):
        # REST: project hierarchy for workbook -> path mapping
        projects = list(TSC.Pager(server.projects))
        path_by_proj_id = build_project_paths(projects)
        proj_id_by_wb_luid = project_id_by_luid(server.workbooks)

        def project_path_for(wb_luid: str, fallback: str = "") -> str:
            proj_id = proj_id_by_wb_luid.get(wb_luid or "")
            return path_by_proj_id.get(proj_id, fallback or "")

        # ----- Worksheets ----- #
        print(f"[{args.site}] Pass 1: paginating sheetsConnection...", flush=True)
        worksheet_count = 0
        for sheet in paginate_adaptive(server, auth, SHEETS_QUERY, "sheetsConnection", 25):
            workbook = sheet.get("workbook") or {}
            workbook_luid = workbook.get("luid") or ""
            workbook_name = workbook.get("name") or ""
            project_path = project_path_for(workbook_luid)
            if not _wb_passes_names_filter(workbook_luid, workbook_name, project_path, names_filter):
                continue
            sheet_rows.append(_worksheet_row(args.site, extracted_at, sheet, project_path))
            sheet_field_rows.extend(_sheet_field_rows(args.site, extracted_at, sheet))
            if workbook_luid and workbook_luid not in workbooks_seen:
                workbooks_seen[workbook_luid] = {"luid": workbook_luid, "name": workbook_name}
            worksheet_count += 1
            if worksheet_count % 100 == 0:
                print(f"  worksheets: {worksheet_count} so far", flush=True)
        print(f"[{args.site}]   total worksheets: {worksheet_count}", flush=True)

        # ----- Dashboards ----- #
        print(f"[{args.site}] Pass 2: paginating dashboardsConnection...", flush=True)
        dashboard_count = 0
        for dashboard in paginate_adaptive(server, auth, DASHBOARDS_QUERY, "dashboardsConnection", 50):
            workbook = dashboard.get("workbook") or {}
            workbook_luid = workbook.get("luid") or ""
            workbook_name = workbook.get("name") or ""
            project_path = project_path_for(workbook_luid)
            if not _wb_passes_names_filter(workbook_luid, workbook_name, project_path, names_filter):
                continue
            sheet_rows.append(_dashboard_row(args.site, extracted_at, dashboard, project_path))
            if workbook_luid and workbook_luid not in workbooks_seen:
                workbooks_seen[workbook_luid] = {"luid": workbook_luid, "name": workbook_name}
            dashboard_count += 1
            if dashboard_count % 100 == 0:
                print(f"  dashboards: {dashboard_count} so far", flush=True)
        print(f"[{args.site}]   total dashboards: {dashboard_count}", flush=True)

        # ----- Visibility XML pass ----- #
        if not args.no_visibility and workbooks_seen:
            visibility = _compute_visibility(server, list(workbooks_seen.values()))
            for row in sheet_rows:
                visibility_key = (row["workbook_luid"], row["sheet_name"])
                row["is_visible"] = "True" if visibility.get(visibility_key) else "False"
        elif args.no_visibility:
            print(f"[{args.site}] --no-visibility set; is_visible stays empty", flush=True)

    # ----- Write CSVs ----- #
    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    # Convention: {site}_{intent}_{layer}_{variant}_{ts}.csv
    site = args.site
    sheets_path = OUTPUT_DIR / f"{site}_inventory_sheets_deduped_{stamp}.csv"
    sheet_fields_path = OUTPUT_DIR / f"{site}_usage_sheet-fields_verbose_{stamp}.csv"

    with sheets_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=SHEETS_COLUMNS)
        writer.writeheader()
        writer.writerows(sheet_rows)
    with sheet_fields_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=SHEET_FIELDS_COLUMNS)
        writer.writeheader()
        writer.writerows(sheet_field_rows)

    print(f"Wrote {len(sheet_rows)} rows -> {sheets_path}")
    print(f"Wrote {len(sheet_field_rows)} rows -> {sheet_fields_path}")
    if not args.no_visibility:
        hidden_count = sum(1 for row in sheet_rows if row["is_visible"] == "False")
        print(f"  ({hidden_count} of {len(sheet_rows)} marked is_visible=False)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
