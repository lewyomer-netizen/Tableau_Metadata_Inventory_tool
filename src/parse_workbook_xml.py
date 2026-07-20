"""Extract table lineage and filter metadata straight from Tableau workbook XML.

This is a workaround for the Metadata API, which sometimes reports empty
`upstreamTables` for workbooks whose extracts have not been re-indexed since
publication, or whose connector type is not fully resolved. The XML embedded in
the workbook file (.twb / .twbx) always carries the real table references, so we
download the asset and parse it directly.

Pipeline per asset:
  1. Resolve the asset LUID(s) — from --workbook-luid / --datasource-luid, the
     names CSV, or --file (skip the download and parse a local file directly).
  2. Download via TSC with include_extract=False, so we fetch only the metadata
     XML and not the bulky extract payload.
  3. If the file is a zip container (.twbx / .tdsx), unpack the inner XML.
  4. Walk every <datasource> -> <relation>:
       type="table"        -> a direct table ref ("[db].[schema].[table]")
       type="text"         -> custom SQL text, parsed via sqlglot for base tables
       type="join"|"union" -> containers whose nested <relation> children are
                              visited too (ElementTree.iter recurses into them)
  5. Emit one row per resolved (asset, datasource, table), including the custom
     SQL fan-out. Filters are extracted separately into their own CSVs.
     Output: a structured stdout summary plus flat CSVs in output/.

Usage:
    python -m src.parse_workbook_xml --site oldSite \\
        --names-csv "upstream_candidates - Sheet1 (1).csv"

    python -m src.parse_workbook_xml --site oldSite \\
        --workbook-luid <LUID> [--workbook-luid <LUID> ...]

    python -m src.parse_workbook_xml --file path/to/Workbook.twbx
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import tableauserverclient as TSC

from src.main import load_names_csv
from src.sql_parser import parse_custom_sql

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"
OUTPUT_DIR = ROOT / "output"
TEMP_DIR = ROOT / "temp"


# --------------------------------------------------------------------------- #
# File opening / asset-kind detection
# --------------------------------------------------------------------------- #

def _open_xml_from_archive(file_path: Path, ext: str) -> str:
    """Return XML text from a plain file (.twb/.tds) or its zip container (.twbx/.tdsx)."""
    suffix = file_path.suffix.lower()
    if suffix == ext:
        return file_path.read_text(encoding="utf-8")
    if suffix == ext + "x":
        with zipfile.ZipFile(file_path) as archive:
            matching_names = [name for name in archive.namelist() if name.lower().endswith(ext)]
            if not matching_names:
                raise RuntimeError(f"no {ext} inside {file_path}")
            with archive.open(matching_names[0]) as member:
                return member.read().decode("utf-8")
    raise ValueError(f"unsupported file type for {file_path}")


def open_workbook_xml(file_path: Path) -> str:
    return _open_xml_from_archive(file_path, ".twb")


def open_tableau_xml(file_path: Path) -> str:
    """Auto-detect .twb/.twbx (workbook) or .tds/.tdsx (datasource) and return its XML."""
    suffix = file_path.suffix.lower()
    if suffix in (".twb", ".twbx"):
        return _open_xml_from_archive(file_path, ".twb")
    if suffix in (".tds", ".tdsx"):
        return _open_xml_from_archive(file_path, ".tds")
    raise ValueError(f"unsupported file type: {file_path} (expected .twb/.twbx/.tds/.tdsx)")


def asset_kind_from_path(file_path: Path) -> str:
    suffix = file_path.suffix.lower()
    if suffix in (".twb", ".twbx"):
        return "workbook"
    if suffix in (".tds", ".tdsx"):
        return "published_datasource"
    return ""


# --------------------------------------------------------------------------- #
# Table-reference / lineage parsing
# --------------------------------------------------------------------------- #

def parse_table_ref(table_attr: str) -> tuple[str, str, str]:
    """Parse Tableau's bracket-quoted "[db].[schema].[table]" / "[schema].[table]" / "[table]".

    Returns (database, schema, table). Empty parts when not specified.
    Dots inside brackets are treated as literal, not separators.
    """
    if not table_attr:
        return ("", "", "")
    parts: list[str] = []
    current_part = ""
    in_brackets = False
    for char in table_attr:
        if char == "[":
            in_brackets = True
        elif char == "]":
            in_brackets = False
        elif char == "." and not in_brackets:
            parts.append(current_part)
            current_part = ""
        else:
            current_part += char
    if current_part:
        parts.append(current_part)
    parts = [part.strip() for part in parts if part.strip() != ""]
    if len(parts) == 3:
        return (parts[0], parts[1], parts[2])
    if len(parts) == 2:
        return ("", parts[0], parts[1])
    if len(parts) == 1:
        return ("", "", parts[0])
    return ("", "", table_attr)


def _is_extract_internal(table_attr: str, conn_class: str) -> bool:
    """Return True for relations that point at Tableau extract internals.

    The cached .hyper extract shows up as `<connection class='hyper'>` with
    relations like `[Extract].[<original> (...)_<hash>]`. Those are local cache
    pointers, not SQL-queryable sources, so we drop them. The real source table
    for each extract appears separately in the federated connection's own
    relations (with the actual snowflake/redshift class).
    """
    if conn_class.lower() in ("hyper", "tableau-extract"):
        return True
    if (table_attr or "").lower().startswith("[extract]"):
        return True
    return False


def parse_workbook_xml(xml_text: str) -> list[dict]:
    """Walk every <datasource> in the workbook XML, return a list of relation findings.

    Skips <relation> entries that point at Tableau extract internals (the .hyper
    cache); only emits findings backed by a real source connection (snowflake,
    redshift, etc.).
    """
    root = ET.fromstring(xml_text)
    findings: list[dict] = []

    for datasource_el in root.iter("datasource"):
        caption = datasource_el.get("caption") or ""
        internal_name = datasource_el.get("name") or ""
        display_name = caption or internal_name

        # Detect embedded vs published-reference. inline='false' OR a
        # <repository-location> child means this datasource is a reference to a
        # published datasource. Embedded datasources have inline='true'
        # (default) and a full <connection> block inline.
        repo_location = datasource_el.find("repository-location")
        is_inline = (datasource_el.get("inline") or "true").lower() != "false"
        if repo_location is not None or not is_inline:
            datasource_kind = "published_reference"
            content_url = (repo_location.get("id") if repo_location is not None else "") or ""
        else:
            datasource_kind = "embedded"
            content_url = ""

        # Map named-connection.name -> {class, dbname, server, schema}
        named_connections: dict[str, dict] = {}
        for named_conn_el in datasource_el.iter("named-connection"):
            connection_el = named_conn_el.find("connection")
            if connection_el is not None:
                named_connections[named_conn_el.get("name") or ""] = {
                    "class": connection_el.get("class") or "",
                    "dbname": connection_el.get("dbname") or "",
                    "server": connection_el.get("server") or "",
                    "schema": connection_el.get("schema") or "",
                }

        # Walk every <relation> in this datasource. type=join/union are
        # containers; iter() visits their children too.
        for relation_el in datasource_el.iter("relation"):
            relation_type = relation_el.get("type") or ""
            if relation_type not in ("table", "text"):
                continue
            connection_ref = relation_el.get("connection") or ""
            connection_info = named_connections.get(connection_ref, {})
            connection_class = connection_info.get("class", "")

            if relation_type == "table":
                table_attr = relation_el.get("table") or ""
                if _is_extract_internal(table_attr, connection_class):
                    continue
                db, schema, name = parse_table_ref(table_attr)
                if not db and connection_info.get("dbname"):
                    db = connection_info["dbname"]
                if not schema and connection_info.get("schema"):
                    schema = connection_info["schema"]
                findings.append({
                    "datasource_name": display_name,
                    "datasource_internal_name": internal_name,
                    "datasource_kind": datasource_kind,
                    "datasource_content_url": content_url,
                    "datasource_luid": "",
                    "connection_class": connection_class,
                    "kind": "table",
                    "database": db,
                    "schema": schema,
                    "table": name,
                    "raw_table_attr": table_attr,
                    "custom_sql": "",
                    "parse_status": "not_attempted",
                    "parse_error": "",
                })
            elif relation_type == "text":
                if _is_extract_internal("", connection_class):
                    continue
                sql_text = (relation_el.text or "").strip()
                findings.append({
                    "datasource_name": display_name,
                    "datasource_internal_name": internal_name,
                    "datasource_kind": datasource_kind,
                    "datasource_content_url": content_url,
                    "datasource_luid": "",
                    "connection_class": connection_class,
                    "kind": "custom_sql",
                    "database": connection_info.get("dbname", ""),
                    "schema": "",
                    "table": "",
                    "raw_table_attr": "",
                    "custom_sql": sql_text,
                    "parse_status": "not_attempted",
                    "parse_error": "",
                })

    return findings


def expand_custom_sql(finding: dict) -> list[dict]:
    """For a custom_sql finding, parse with sqlglot and fan out to base tables."""
    if finding["kind"] != "custom_sql":
        return [finding]
    status, value = parse_custom_sql(finding["custom_sql"], finding["connection_class"])
    if status != "parsed":
        return [{
            **finding,
            "kind": "custom_sql_unparsed",
            "parse_status": status,
            "parse_error": value if isinstance(value, str) else "",
        }]
    rows = []
    for catalog, schema, table in value:
        rows.append({
            **finding,
            "kind": "custom_sql_parsed",
            "database": catalog or finding["database"],
            "schema": schema,
            "table": table,
            "parse_status": "parsed",
            "parse_error": "",
        })
    return rows


# --------------------------------------------------------------------------- #
# Filter extraction
# --------------------------------------------------------------------------- #

# SUM/AVG/MIN/MAX/COUNT/COUNTD/STDEV/STDEVP/VAR/VARP/MEDIAN/ATTR — Tableau's
# encoded aggregation prefixes on a column ref.
_MEASURE_PREFIXES = {
    "sum", "avg", "min", "max", "count", "countd",
    "stdev", "stdevp", "var", "varp", "median", "attr",
}

# Date truncation prefixes (yr=year, qr=quarter, mn=month, my=month-year,
# dy=day, wk=week, hr=hour, tmn=truncated-month, tdy=today, tmd=time-modifier).
_DATE_TRUNC_PREFIXES = {
    "yr", "qr", "mn", "my", "dy", "wk", "hr", "tmn", "tdy", "tmd",
}


def extract_filters(xml_text: str) -> list[dict]:
    """Walk filter elements in the workbook XML and return one record per
    filter occurrence. Three locations in a .twb:

      (A) Datasource-level (workbook-wide): <workbook>/<shared-views>/
          <shared-view name="federated...">/<filter>. The shared-view's name
          attribute is the datasource internal name.
      (B) Extract-level: <workbook>/<datasources>/<datasource>/<extract>/
          <filter>. Applied during extract refresh, baked into the .hyper.
      (C) Worksheet-level: <worksheet>/<table>/<view>/<filter>. Datasource
          attribution comes from the filter's `column` attribute, which is
          formatted as `[DS_INTERNAL_NAME].[Column Name]`.

    Each row is also enriched with:
      - `filter_target`: dimension / measure / date_dimension / parameter /
        calculated / lod (derived from the column-ref prefix and a calc
        cross-ref for LOD detection).
      - `applies_to_scope`: single_sheet / selected_sheets / all_on_dashboard:X
        / datasource / extract — derived from filter-group analysis.
      - `applies_to_sheet_count`: number of distinct sheets this filter
        instance (same `filter-group` + column + datasource) appears on.
      - `filter_group_id`: Tableau's internal group integer (joinable).

    Not extracted: table-calculation filters (rendered by Tableau as
    `<encodings>` hide ops, not `<filter>` elements) and dashboard filter
    actions (under `<dashboard>/<actions>`).
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    ds_info_by_name = _build_ds_info(root)
    lod_columns = _build_lod_column_set(root)
    dashboard_sheets = _build_dashboard_sheet_map(root)

    # Pass 1: collect raw occurrences as (filter_el, ds_info, sheet_name, location).
    occurrences: list[tuple[ET.Element, dict, str, str]] = []

    # (A) Workbook-wide datasource filters: <shared-views>/<shared-view>/<filter>
    for shared_view_el in root.iter("shared-view"):
        datasource_internal = shared_view_el.get("name") or ""
        datasource_info = ds_info_by_name.get(datasource_internal, {"internal_name": datasource_internal})
        for filter_el in shared_view_el.findall("./filter"):
            occurrences.append((filter_el, datasource_info, "", "datasource"))

    # (B) Extract-level filters: <datasource>/<extract>/<filter>
    for datasource_el in root.iter("datasource"):
        datasource_info = ds_info_by_name.get(
            datasource_el.get("name") or "",
            {"internal_name": datasource_el.get("name") or ""},
        )
        for extract_el in datasource_el.iter("extract"):
            for filter_el in extract_el.iter("filter"):
                occurrences.append((filter_el, datasource_info, "", "extract"))

    # (C) Sheet-level filters: <worksheet>//<filter>. Datasource attribution
    # comes from the filter's column ref.
    for worksheet_el in root.iter("worksheet"):
        sheet_name = worksheet_el.get("name") or ""
        for filter_el in worksheet_el.iter("filter"):
            datasource_internal = _ds_from_column_ref(
                filter_el.get("column") or filter_el.get("field") or ""
            )
            datasource_info = ds_info_by_name.get(datasource_internal, {"internal_name": datasource_internal})
            occurrences.append((filter_el, datasource_info, sheet_name, "sheet"))

    # Pass 2: build a (column, filter-group, ds_internal) -> set-of-sheets map
    # so each row can report how many sheets a sheet-scoped filter actually
    # applies to. Tableau gives linked filter instances the same `filter-group`
    # integer when the user picks "Apply to -> Selected worksheets" or "All
    # using this data source".
    group_to_sheets: dict[tuple[str, str, str], set[str]] = {}
    for filter_el, datasource_info, sheet_name, location in occurrences:
        if location != "sheet" or not sheet_name:
            continue
        key = (
            filter_el.get("column") or filter_el.get("field") or "",
            filter_el.get("filter-group") or "",
            datasource_info.get("internal_name", ""),
        )
        group_to_sheets.setdefault(key, set()).add(sheet_name)

    # Pass 3: emit rows with all derived fields.
    records: list[dict] = []
    for filter_el, datasource_info, sheet_name, location in occurrences:
        col_ref = filter_el.get("column") or filter_el.get("field") or ""
        filter_group = filter_el.get("filter-group") or ""
        if location == "sheet":
            key = (col_ref, filter_group, datasource_info.get("internal_name", ""))
            linked_sheets = group_to_sheets.get(key, {sheet_name})
            sheet_count = len(linked_sheets)
            scope, dashboard_name = _resolve_apply_scope(linked_sheets, dashboard_sheets)
            linked_sheets_list = sorted(linked_sheets)
        else:
            sheet_count = 0
            scope = location  # 'datasource' or 'extract'
            dashboard_name = ""
            linked_sheets_list = []
        records.append(_filter_record(
            filter_el, datasource_info, sheet_name=sheet_name, location=location,
            target=_classify_filter_target(col_ref, datasource_info, lod_columns),
            applies_to_scope=scope,
            dashboard_name=dashboard_name,
            applies_to_sheet_count=sheet_count,
            filter_group_id=filter_group,
            linked_sheets=linked_sheets_list,
        ))
    return records


def _build_ds_info(root: ET.Element) -> dict[str, dict]:
    """Build datasource info lookup keyed by internal name."""
    info_by_name: dict[str, dict] = {}
    for datasource_el in root.iter("datasource"):
        internal_name = datasource_el.get("name") or ""
        if not internal_name:
            continue
        caption = datasource_el.get("caption") or internal_name
        repo_location = datasource_el.find("repository-location")
        is_inline = (datasource_el.get("inline") or "true").lower() != "false"
        if repo_location is not None or not is_inline:
            kind = "published_reference"
            content_url = (repo_location.get("id") if repo_location is not None else "") or ""
        else:
            kind = "embedded"
            content_url = ""
        info_by_name.setdefault(internal_name, {
            "name": caption, "internal_name": internal_name, "kind": kind, "content_url": content_url,
        })
    return info_by_name


def _build_lod_column_set(root: ET.Element) -> set[str]:
    """Set of column internal names whose <calculation formula='...'> contains
    a FIXED/INCLUDE/EXCLUDE LOD expression.
    """
    import re
    lod_pattern = re.compile(r"\{\s*(?:FIXED|INCLUDE|EXCLUDE)\b", re.IGNORECASE)
    lod_columns: set[str] = set()
    for column_el in root.iter("column"):
        name = column_el.get("name") or ""
        if not name:
            continue
        for calc_el in column_el.findall("./calculation"):
            formula = calc_el.get("formula") or ""
            if lod_pattern.search(formula):
                lod_columns.add(name)
                break
    return lod_columns


def _build_dashboard_sheet_map(root: ET.Element) -> dict[str, set[str]]:
    """Map dashboard_name -> set of worksheet names referenced by its zones.

    A zone's `name` attribute is the sheet name when the zone is a sheet
    placement; other zones (containers, text, images) have names that don't
    collide with worksheets — and we intersect with the actual worksheet set
    below to filter those out.
    """
    worksheet_names = {worksheet_el.get("name") or "" for worksheet_el in root.iter("worksheet")}
    worksheet_names.discard("")
    dashboard_to_sheets: dict[str, set[str]] = {}
    for dashboard_el in root.iter("dashboard"):
        name = dashboard_el.get("name") or ""
        if not name:
            continue
        sheets: set[str] = set()
        for zone_el in dashboard_el.iter("zone"):
            zone_name = zone_el.get("name")
            if zone_name and zone_name in worksheet_names:
                sheets.add(zone_name)
        if sheets:
            dashboard_to_sheets[name] = sheets
    return dashboard_to_sheets


def _resolve_apply_scope(
    linked_sheets: set[str], dashboard_sheets: dict[str, set[str]]
) -> tuple[str, str]:
    """Given a filter's linked sheet set, return (scope_label, dashboard_name).

    `dashboard_name` is set only when scope == 'all_on_dashboard:<name>'.
    """
    if len(linked_sheets) <= 1:
        return "single_sheet", ""
    for dash_name, dash_set in dashboard_sheets.items():
        if linked_sheets == dash_set:
            return f"all_on_dashboard:{dash_name}", dash_name
    return "selected_sheets", ""


def _classify_filter_target(col_ref: str, ds_info: dict, lod_columns: set[str]) -> str:
    """dimension / measure / date_dimension / parameter / calculated / lod.

    Derived from the column-ref prefix (Tableau encodes aggregation + pivoting
    into the column id). Parameters are flagged when the parent datasource is
    named 'Parameters'.
    """
    if (ds_info.get("internal_name") or "") == "Parameters":
        return "parameter"
    column_id = _strip_ds_prefix(col_ref)
    if not column_id:
        return "unknown"
    # The full column ref as it appears in <column name='...'> definitions.
    # Tableau matches the inner part wrapped in brackets, e.g. [usr:Calc_X].
    bracketed_name = f"[{column_id}]"
    if bracketed_name in lod_columns:
        return "lod"
    if ":" in column_id:
        prefix = column_id.split(":", 1)[0].lower()
        if prefix in _MEASURE_PREFIXES:
            return "measure"
        if prefix in _DATE_TRUNC_PREFIXES:
            return "date_dimension"
        if prefix == "usr":
            return "calculated"
        # 'none:' = unpivoted dim column; everything else falls to dimension.
        return "dimension"
    return "dimension"


def _ds_from_column_ref(col_ref: str) -> str:
    """`[federated.abc].[Column]` -> `federated.abc`. Empty if no match."""
    if not col_ref or not col_ref.startswith("["):
        return ""
    end = col_ref.find("]")
    return col_ref[1:end] if end > 1 else ""


def _filter_record(
    filt: ET.Element,
    ds_info: dict,
    sheet_name: str,
    location: str,
    target: str,
    applies_to_scope: str,
    dashboard_name: str,
    applies_to_sheet_count: int,
    filter_group_id: str,
    linked_sheets: list[str],
) -> dict:
    col_ref = filt.get("column") or filt.get("field") or ""
    return {
        "datasource_name": ds_info.get("name", ""),
        "datasource_internal_name": ds_info.get("internal_name", ""),
        "datasource_kind": ds_info.get("kind", ""),
        "datasource_content_url": ds_info.get("content_url", ""),
        "sheet_name": sheet_name,
        "filter_scope": location,
        "filter_target": target,
        "applies_to_scope": applies_to_scope,
        "dashboard_name": dashboard_name,
        "applies_to_sheet_count": applies_to_sheet_count,
        "filter_group_id": filter_group_id,
        # `linked_sheets` is the full set this filter (via filter-group) covers
        # — kept on the record so the grouped-CSV pass can emit it as
        # `sheet_names`. Not included in the granular CSV.
        "_linked_sheets": linked_sheets,
        "filter_class": filt.get("class") or "",
        "column_name": _strip_ds_prefix(col_ref),
        "filter_summary": _summarize_filter(filt),
        "is_context_filter": (filt.get("context") or "").lower() == "true",
        "is_exclude": (filt.get("exclude") or "").lower() == "true",
    }


def _strip_ds_prefix(col_ref: str) -> str:
    """`[ds].[Column]` -> `Column`. Also strips outer brackets on bare `[col]`
    refs (extract filters use those). Pass-through for unfamiliar formats.
    """
    if not col_ref:
        return ""
    end = col_ref.find("]")
    if end > 0 and end + 2 < len(col_ref) and col_ref[end + 1] == ".":
        remainder = col_ref[end + 2:]
        if remainder.startswith("[") and remainder.endswith("]"):
            return remainder[1:-1]
        return remainder
    # Bare `[col]` form (no datasource prefix) — strip outer brackets too.
    if col_ref.startswith("[") and col_ref.endswith("]"):
        return col_ref[1:-1]
    return col_ref


def _summarize_filter(filt: ET.Element) -> str:
    """Concat the obvious value-bearing children into a short human-readable
    summary. Truncated to 240 chars so a single filter doesn't blow up a CSV
    column.
    """
    parts: list[str] = []
    filter_class = filt.get("class") or ""

    # Relative-date: all info on the <filter> element itself, not a child.
    # e.g. <filter class='relative-date' first-period='-29' last-period='0'
    #              period-type-v2='month' include-future='true' .../>
    if filter_class == "relative-date" or filt.get("period-type-v2"):
        first_period = filt.get("first-period")
        last_period = filt.get("last-period")
        period = filt.get("period-type-v2") or filt.get("period") or ""
        if first_period is not None and last_period is not None:
            parts.append(f"{first_period}..{last_period} {period}".strip())
        elif period:
            parts.append(period)
        if (filt.get("include-future") or "").lower() == "true":
            parts.append("incl future")
        if (filt.get("include-null") or "").lower() == "true":
            parts.append("incl null")

    # Member-based filters: <groupfilter ... member='[Sales]'/> chains.
    group_filters = list(filt.iter("groupfilter"))
    has_member = False
    for group_filter in group_filters:
        member_ref = group_filter.get("member")
        if member_ref:
            has_member = True
            parts.append(_clean_member_ref(member_ref))
    # Categorical wildcard/range: <groupfilter function='range' from='X' to='Y'/>
    for group_filter in group_filters:
        if (group_filter.get("function") or "") == "range" and (group_filter.get("from") or group_filter.get("to")):
            range_from = _clean_member_ref(group_filter.get("from") or "")
            range_to = _clean_member_ref(group_filter.get("to") or "")
            parts.append(f"range '{range_from}' → '{range_to}'")
            has_member = True
    # Categorical with no explicit members and a level-members groupfilter =
    # "select all values of this level" — render that explicitly rather than
    # leaving the summary blank.
    if filter_class == "categorical" and group_filters and not has_member:
        if any((group_filter.get("function") or "") == "level-members" for group_filter in group_filters):
            parts.append("all values")

    # Explicit member-list filters: <member value='X'/>
    for member_el in filt.findall("./member"):
        value = member_el.get("value") or member_el.text
        if value: parts.append(value)

    # Range filters: <min>X</min><max>Y</max>. Either may be omitted (open-ended).
    min_el = filt.find("./min")
    max_el = filt.find("./max")
    if min_el is not None or max_el is not None:
        min_text = (min_el.text or "") if min_el is not None else ""
        max_text = (max_el.text or "") if max_el is not None else ""
        parts.append(f"range {min_text} → {max_text}")

    # Quantitative range can also use included-values attribute:
    # <filter class='quantitative' included-values='in-range'>...
    if filter_class == "quantitative" and not (min_el is not None or max_el is not None):
        included_values = filt.get("included-values") or filt.get("included-values-v2")
        if included_values: parts.append(included_values)

    # Top-N: <rank>N</rank>
    rank_el = filt.find("./rank")
    if rank_el is not None and rank_el.text:
        parts.append(f"top {rank_el.text}")

    summary = "; ".join(part for part in (raw.strip() for raw in parts) if part)
    return summary[:240]


def _clean_member_ref(m: str) -> str:
    """Strip wrapping quotes and `[ds].[Col]` prefix so a member reference like
    `"[sqlproxy.X].[sum:conversions:qk]"` becomes `sum:conversions:qk`.
    """
    if not m:
        return ""
    m = m.strip().strip('"').strip("'")
    # `[ds].[Col]` -> `Col`
    if m.startswith("[") and "].[" in m:
        return m.rsplit("].[", 1)[-1].rstrip("]")
    return m.strip("[]")


# --------------------------------------------------------------------------- #
# Output schema + row builders
# --------------------------------------------------------------------------- #

COLUMNS = [
    "site_name",
    "matched_input_name",
    "matched_input_link",
    "asset_kind",
    "asset_luid",
    "asset_name",
    "asset_project_path",
    "datasource_name",
    "datasource_internal_name",
    "datasource_kind",
    "datasource_content_url",
    "datasource_luid",
    "connection_class",
    "kind",
    "database",
    "schema",
    "table",
    "table_full_name",
    "raw_table_attr",
    "custom_sql",
    "parse_status",
    "parse_error",
    "extracted_at",
]


FILTER_COLUMNS = [
    "site_name",
    "extracted_at",
    "asset_kind",
    "asset_luid",
    "asset_name",
    "asset_project_path",
    "datasource_name",
    "datasource_internal_name",
    "datasource_kind",
    "datasource_content_url",
    "datasource_luid",
    "sheet_name",
    "filter_scope",            # datasource | extract | sheet
    "filter_target",           # dimension | measure | date_dimension | parameter | calculated | lod | unknown
    "applies_to_scope",        # single_sheet | selected_sheets | all_on_dashboard:<name> | datasource | extract
    "dashboard_name",          # populated when applies_to_scope is dashboard-bound; otherwise empty
    "applies_to_sheet_count",  # integer (0 for datasource/extract rows; >=1 for sheet rows)
    "filter_group_id",         # Tableau's internal `filter-group` integer (joinable across linked sheet rows)
    "filter_class",
    "column_name",
    "filter_summary",
    "is_context_filter",
    "is_exclude",
]


# Deduplicated view: one row per distinct filter (collapsed by filter-group).
# Use this when you want to see "11 filters on dashboard X" instead of
# "88 filter occurrences across 8 sheets x 11 filters".
FILTER_GROUP_COLUMNS = [
    "site_name",
    "extracted_at",
    "asset_kind",
    "asset_luid",
    "asset_name",
    "asset_project_path",
    "datasource_name",
    "datasource_internal_name",
    "datasource_kind",
    "datasource_content_url",
    "datasource_luid",
    "filter_scope",
    "filter_target",
    "applies_to_scope",
    "dashboard_name",
    "applies_to_sheet_count",
    "sheet_names",             # semicolon-joined sheet list (empty for ds/extract; one for single_sheet)
    "filter_group_id",
    "filter_class",
    "column_name",
    "filter_summary",
    "is_context_filter",
    "is_exclude",
]


def _row(
    site_name: str,
    extracted_at: str,
    target: dict,
    finding: dict,
) -> dict:
    db = finding.get("database") or ""
    schema = finding.get("schema") or ""
    table = finding.get("table") or ""
    full_name = ".".join(part for part in [db, schema, table] if part)
    # When the asset itself is a published datasource (.tds/.tdsx), the inner
    # <datasource> element is the published DS itself, so kind="self".
    ds_kind = finding.get("datasource_kind") or "embedded"
    if target.get("kind") == "published_datasource":
        ds_kind = "self"
    return {
        "site_name": site_name,
        "matched_input_name": target.get("input_name") or "",
        "matched_input_link": target.get("input_link") or "",
        "asset_kind": target.get("kind") or "",
        "asset_luid": target.get("luid") or "",
        "asset_name": target.get("name") or "",
        "asset_project_path": target.get("project_path") or "",
        "datasource_name": finding.get("datasource_name") or "",
        "datasource_internal_name": finding.get("datasource_internal_name") or "",
        "datasource_kind": ds_kind,
        "datasource_content_url": finding.get("datasource_content_url") or "",
        "datasource_luid": finding.get("datasource_luid") or "",
        "connection_class": finding.get("connection_class") or "",
        "kind": finding.get("kind") or "",
        "database": db,
        "schema": schema,
        "table": table,
        "table_full_name": full_name,
        "raw_table_attr": finding.get("raw_table_attr") or "",
        "custom_sql": finding.get("custom_sql") or "",
        "parse_status": finding.get("parse_status") or "not_attempted",
        "parse_error": finding.get("parse_error") or "",
        "extracted_at": extracted_at,
    }


def _filter_row(site_name: str, extracted_at: str, target: dict, ff: dict) -> dict:
    return {
        "site_name": site_name,
        "extracted_at": extracted_at,
        "asset_kind": target.get("kind") or "",
        "asset_luid": target.get("luid") or "",
        "asset_name": target.get("name") or "",
        "asset_project_path": target.get("project_path") or "",
        "datasource_name": ff.get("datasource_name") or "",
        "datasource_internal_name": ff.get("datasource_internal_name") or "",
        "datasource_kind": ff.get("datasource_kind") or "",
        "datasource_content_url": ff.get("datasource_content_url") or "",
        "datasource_luid": "",  # populated by resolve_published_ds_luids
        "sheet_name": ff.get("sheet_name") or "",
        "filter_scope": ff.get("filter_scope") or "",
        "filter_target": ff.get("filter_target") or "",
        "applies_to_scope": ff.get("applies_to_scope") or "",
        "dashboard_name": ff.get("dashboard_name") or "",
        "applies_to_sheet_count": ff.get("applies_to_sheet_count") or 0,
        "filter_group_id": ff.get("filter_group_id") or "",
        "filter_class": ff.get("filter_class") or "",
        "column_name": ff.get("column_name") or "",
        "filter_summary": ff.get("filter_summary") or "",
        "is_context_filter": "True" if ff.get("is_context_filter") else "False",
        "is_exclude": "True" if ff.get("is_exclude") else "False",
    }


def _filter_group_row(site_name: str, extracted_at: str, target: dict, ff: dict) -> dict:
    """One row for the deduplicated 'filter groups' CSV — sheet_names is a
    joined list of every sheet this filter touches.
    """
    linked_sheets = ff.get("_linked_sheets") or []
    # For a single-sheet or ds/extract row we still want sheet_names populated
    # with whatever sheet context exists (so a single_sheet row has one name).
    if not linked_sheets and ff.get("sheet_name"):
        linked_sheets = [ff["sheet_name"]]
    return {
        "site_name": site_name,
        "extracted_at": extracted_at,
        "asset_kind": target.get("kind") or "",
        "asset_luid": target.get("luid") or "",
        "asset_name": target.get("name") or "",
        "asset_project_path": target.get("project_path") or "",
        "datasource_name": ff.get("datasource_name") or "",
        "datasource_internal_name": ff.get("datasource_internal_name") or "",
        "datasource_kind": ff.get("datasource_kind") or "",
        "datasource_content_url": ff.get("datasource_content_url") or "",
        "datasource_luid": "",
        "filter_scope": ff.get("filter_scope") or "",
        "filter_target": ff.get("filter_target") or "",
        "applies_to_scope": ff.get("applies_to_scope") or "",
        "dashboard_name": ff.get("dashboard_name") or "",
        "applies_to_sheet_count": ff.get("applies_to_sheet_count") or 0,
        "sheet_names": "; ".join(linked_sheets),
        "filter_group_id": ff.get("filter_group_id") or "",
        "filter_class": ff.get("filter_class") or "",
        "column_name": ff.get("column_name") or "",
        "filter_summary": ff.get("filter_summary") or "",
        "is_context_filter": "True" if ff.get("is_context_filter") else "False",
        "is_exclude": "True" if ff.get("is_exclude") else "False",
    }


def aggregate_filter_groups(filter_findings: list[dict]) -> list[dict]:
    """Collapse the per-occurrence filter findings into one row per distinct
    filter. Dedup key for sheet-scoped filters is
    (filter_group_id, column_name, datasource_internal_name); occurrences with
    no filter_group_id stay as their own row (they're not linked). Datasource-
    and extract-scoped rows pass through unchanged (already unique).
    """
    deduped: list[dict] = []
    seen: set[tuple] = set()
    for ff in filter_findings:
        scope = ff.get("filter_scope") or ""
        if scope in ("datasource", "extract"):
            deduped.append(ff)
            continue
        group_id = ff.get("filter_group_id") or ""
        if not group_id:
            deduped.append(ff)
            continue
        key = (group_id, ff.get("column_name") or "", ff.get("datasource_internal_name") or "")
        if key in seen:
            continue
        seen.add(key)
        # Use the first occurrence as the canonical row — `_linked_sheets`
        # already covers all linked sheets, so any occurrence is equivalent.
        deduped.append(ff)
    return deduped


# --------------------------------------------------------------------------- #
# Workbook resolution + download
# --------------------------------------------------------------------------- #

def _resolve_kind_from_csv(
    endpoint,
    entries: list[tuple[str, str, str]],
    kind_label: str,
    project_paths: dict[str, str],
) -> list[dict]:
    """Generic resolver: list assets via TSC.Pager, match by name + optional path."""
    if not entries:
        return []
    items_by_name: dict[str, list] = defaultdict(list)
    for item in TSC.Pager(endpoint):
        items_by_name[(item.name or "").strip().lower()].append(item)

    from src.main import _normalize_path

    targets: list[dict] = []
    for input_name, input_path, input_link in entries:
        candidates = items_by_name.get(input_name.strip().lower(), [])
        if not candidates:
            print(f"  no {kind_label} found for: '{input_name}'", file=sys.stderr)
            continue
        matched_count = 0
        for item in candidates:
            project_path = project_paths.get(item.project_id, item.project_name or "")
            if input_path:
                normalized_path = _normalize_path(project_path)
                if normalized_path != input_path and not normalized_path.startswith(input_path + "/"):
                    continue
            targets.append({
                "kind": kind_label,
                "luid": item.id,
                "name": item.name,
                "project_path": project_path,
                "input_name": input_name,
                "input_link": input_link,
            })
            matched_count += 1
        if matched_count == 0:
            print(f"  no {kind_label} matched path filter for: '{input_name}'", file=sys.stderr)
    return targets


def resolve_targets_from_csv(server, names_filter: dict, project_paths: dict[str, str]) -> list[dict]:
    """Resolve both workbook and published_datasource entries from the names CSV."""
    targets: list[dict] = []
    targets.extend(_resolve_kind_from_csv(
        server.workbooks, names_filter.get("workbook") or [], "workbook", project_paths
    ))
    targets.extend(_resolve_kind_from_csv(
        server.datasources, names_filter.get("published_datasource") or [], "published_datasource", project_paths
    ))
    return targets


def resolve_published_ds_luids(
    server,
    all_findings_with_targets: list,
    filter_rows: list[dict] | None = None,
) -> None:
    """For findings (and optionally filter rows) that point at a published
    datasource, look up the matching DS via REST and fill in datasource_luid.

    Mutates both lists in place.
    """
    needed_urls: set[str] = {
        finding.get("datasource_content_url")
        for _, finding in all_findings_with_targets
        if finding.get("datasource_kind") == "published_reference" and finding.get("datasource_content_url")
    }
    if filter_rows:
        for row in filter_rows:
            if (row.get("datasource_kind") == "published_reference"
                    and row.get("datasource_content_url")):
                needed_urls.add(row["datasource_content_url"])
    if not needed_urls:
        return
    print(f"resolving {len(needed_urls)} published-DS reference(s) to LUIDs...", flush=True)
    luid_by_url: dict[str, str] = {}
    for datasource in TSC.Pager(server.datasources):
        url = getattr(datasource, "content_url", None) or ""
        if url in needed_urls:
            luid_by_url[url] = datasource.id
    for _, finding in all_findings_with_targets:
        url = finding.get("datasource_content_url") or ""
        if url:
            finding["datasource_luid"] = luid_by_url.get(url, "")
    if filter_rows:
        for row in filter_rows:
            url = row.get("datasource_content_url") or ""
            if url:
                row["datasource_luid"] = luid_by_url.get(url, "")


from src.tableau_client import safe_signin, _is_auth_error  # noqa: E402


def download_asset(server, target: dict, dest_dir: Path) -> str:
    """Dispatch download by asset kind. Returns the local file path string."""
    if target["kind"] == "workbook":
        return server.workbooks.download(
            target["luid"], filepath=str(dest_dir), include_extract=False
        )
    if target["kind"] == "published_datasource":
        return server.datasources.download(
            target["luid"], filepath=str(dest_dir), include_extract=False
        )
    raise ValueError(f"unknown asset kind: {target['kind']!r}")


def download_asset_with_auth_refresh(
    server, auth, target: dict, dest_dir: Path, max_retries: int = 3
) -> str:
    """Wrap download_asset with a sign-in retry on 401. Tableau Cloud sessions
    expire after ~45 min; a multi-hour run will outlast that, and if a download
    401s we re-sign with the same PAT and retry once.
    """
    last_error: Exception | None = None
    for attempt in range(max_retries):
        try:
            return download_asset(server, target, dest_dir)
        except Exception as error:
            last_error = error
            if not _is_auth_error(error) or attempt == max_retries - 1:
                raise
            print(
                f"    401 on download — refreshing auth (attempt {attempt + 1}/{max_retries})",
                flush=True,
            )
            try:
                server.auth.sign_in(auth)
            except Exception as signin_error:
                print(f"    re-sign failed: {signin_error}", file=sys.stderr, flush=True)
                raise last_error
    raise last_error or RuntimeError("no attempts made")


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--site", default="", help="Site key from config.json (required unless --file)")
    target_group = parser.add_argument_group("targets (provide one)")
    target_group.add_argument("--workbook-luid", action="append", default=[], help="Workbook LUID (repeatable)")
    target_group.add_argument("--datasource-luid", action="append", default=[], help="Published datasource LUID (repeatable)")
    target_group.add_argument(
        "--names-csv",
        type=Path,
        help="CSV with kind/name/project_path[/link] — both workbook and published_datasource entries are processed",
    )
    target_group.add_argument(
        "--file",
        type=Path,
        help="Local .twb/.twbx (workbook) or .tds/.tdsx (datasource) — skip download, parse directly",
    )
    target_group.add_argument(
        "--all-workbooks",
        action="store_true",
        help="Walk every workbook on the site (heavy; downloads each .twbx).",
    )
    target_group.add_argument(
        "--all-datasources",
        action="store_true",
        help="Walk every published datasource on the site (heavy).",
    )
    parser.add_argument(
        "--no-filters",
        action="store_true",
        help="Skip filter extraction (default: write tableau_filters_<utc>.csv alongside the main output).",
    )
    args = parser.parse_args()

    config = json.loads(CONFIG_PATH.read_text())
    extracted_at = datetime.now(timezone.utc).isoformat()
    rows: list[dict] = []
    filter_rows: list[dict] = []        # granular: one row per occurrence
    filter_group_rows: list[dict] = []  # deduplicated: one row per distinct filter

    if args.file:
        target = {
            "kind": asset_kind_from_path(args.file),
            "luid": "",
            "name": args.file.stem,
            "project_path": "",
            "input_name": args.file.stem,
            "input_link": str(args.file),
        }
        xml_text = open_tableau_xml(args.file)
        findings = parse_workbook_xml(xml_text)
        expanded = []
        for finding in findings:
            expanded.extend(expand_custom_sql(finding))
        for finding in expanded:
            rows.append(_row("LOCAL", extracted_at, target, finding))
        if not args.no_filters:
            filter_findings = extract_filters(xml_text)
            for filter_finding in filter_findings:
                filter_rows.append(_filter_row("LOCAL", extracted_at, target, filter_finding))
            for filter_finding in aggregate_filter_groups(filter_findings):
                filter_group_rows.append(_filter_group_row("LOCAL", extracted_at, target, filter_finding))
    else:
        if not args.site:
            print("--site is required (unless --file)", file=sys.stderr)
            return 2
        sites = config.get("sites") or {}
        if args.site not in sites:
            print(
                f"site '{args.site}' not in config.json (known: {sorted(sites.keys())})",
                file=sys.stderr,
            )
            return 2
        site_cfg = sites[args.site]
        api_version = config.get("api_version", "3.21")

        auth = TSC.PersonalAccessTokenAuth(
            site_cfg["pat_name"], site_cfg["pat_secret"], site_cfg["site_content_url"]
        )
        server = TSC.Server(site_cfg["server_url"])
        server.version = api_version

        with safe_signin(server, auth):
            # Build project_id -> full path map (same as main.py)
            from src.main import build_project_paths
            projects = list(TSC.Pager(server.projects))
            project_paths = build_project_paths(projects)

            # Resolve targets
            targets: list[dict] = []
            if args.all_workbooks:
                for workbook in TSC.Pager(server.workbooks):
                    targets.append({
                        "kind": "workbook",
                        "luid": workbook.id,
                        "name": workbook.name,
                        "project_path": project_paths.get(workbook.project_id, workbook.project_name or ""),
                        "input_name": "",
                        "input_link": "",
                    })
            if args.all_datasources:
                for datasource in TSC.Pager(server.datasources):
                    targets.append({
                        "kind": "published_datasource",
                        "luid": datasource.id,
                        "name": datasource.name,
                        "project_path": project_paths.get(datasource.project_id, datasource.project_name or ""),
                        "input_name": "",
                        "input_link": "",
                    })
            if args.names_csv:
                names_filter = load_names_csv(args.names_csv)
                targets.extend(resolve_targets_from_csv(server, names_filter, project_paths))
            for luid in args.workbook_luid:
                workbook = server.workbooks.get_by_id(luid)
                targets.append({
                    "kind": "workbook",
                    "luid": workbook.id,
                    "name": workbook.name,
                    "project_path": project_paths.get(workbook.project_id, workbook.project_name or ""),
                    "input_name": "",
                    "input_link": "",
                })
            for luid in args.datasource_luid:
                datasource = server.datasources.get_by_id(luid)
                targets.append({
                    "kind": "published_datasource",
                    "luid": datasource.id,
                    "name": datasource.name,
                    "project_path": project_paths.get(datasource.project_id, datasource.project_name or ""),
                    "input_name": "",
                    "input_link": "",
                })

            if not targets:
                print("no targets resolved; nothing to do", file=sys.stderr)
                return 1

            print(f"Resolved {len(targets)} target(s) to download.", flush=True)

            TEMP_DIR.mkdir(exist_ok=True)
            print(f"Downloads will be saved to: {TEMP_DIR}", flush=True)

            # Collect (target, finding) tuples first so we can resolve published-DS
            # references in one batch after all parses finish.
            all_findings: list[tuple[dict, dict]] = []
            for index, target in enumerate(targets, 1):
                print(
                    f"[{index}/{len(targets)}] [{target['kind']}] {target['name']}  (luid: {target['luid'][:8]}...)",
                    flush=True,
                )
                try:
                    file_path_str = download_asset_with_auth_refresh(
                        server, auth, target, TEMP_DIR
                    )
                except Exception as error:
                    print(f"  download failed: {error}", file=sys.stderr)
                    continue
                try:
                    xml_text = open_tableau_xml(Path(file_path_str))
                    findings = parse_workbook_xml(xml_text)
                    expanded = []
                    for finding in findings:
                        expanded.extend(expand_custom_sql(finding))
                    extracted_filters = [] if args.no_filters else extract_filters(xml_text)
                    print(
                        f"  -> {len(findings)} relations -> {len(expanded)} resolved rows"
                        + (f", {len(extracted_filters)} filters" if extracted_filters else ""),
                        flush=True,
                    )
                    for finding in expanded:
                        all_findings.append((target, finding))
                    for filter_finding in extracted_filters:
                        filter_rows.append(_filter_row(args.site, extracted_at, target, filter_finding))
                    for filter_finding in aggregate_filter_groups(extracted_filters):
                        filter_group_rows.append(_filter_group_row(args.site, extracted_at, target, filter_finding))
                except Exception as error:
                    print(f"  parse failed: {error}", file=sys.stderr)
                    continue

            resolve_published_ds_luids(
                server, all_findings, filter_rows=filter_rows + filter_group_rows
            )
            for target, finding in all_findings:
                rows.append(_row(args.site, extracted_at, target, finding))

    # Summary
    print("\n--- Summary ---")
    print(f"Total rows: {len(rows)}")
    by_kind: dict[str, int] = defaultdict(int)
    for row in rows:
        by_kind[row["kind"]] += 1
    print(f"By kind: {dict(sorted(by_kind.items()))}")

    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    # Convention: {site}_{intent}_{layer}_{variant}_{ts}.csv
    # The XML-only workbook lineage uses the `workbooks-xml` layer modifier
    # to distinguish from main.py's API+XML-fallback canonical output.
    site = args.site or "LOCAL"
    out_path = OUTPUT_DIR / f"{site}_upstream_workbooks-xml_verbose_{stamp}.csv"
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {len(rows)} rows -> {out_path}")

    if filter_rows:
        filters_path = OUTPUT_DIR / f"{site}_inventory_filters_verbose_{stamp}.csv"
        with filters_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=FILTER_COLUMNS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(filter_rows)
        print(f"Wrote {len(filter_rows)} filter rows -> {filters_path}")

    if filter_group_rows:
        groups_path = OUTPUT_DIR / f"{site}_inventory_filters_deduped_{stamp}.csv"
        with groups_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=FILTER_GROUP_COLUMNS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(filter_group_rows)
        print(f"Wrote {len(filter_group_rows)} distinct-filter rows -> {groups_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
