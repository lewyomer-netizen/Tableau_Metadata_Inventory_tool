"""Extract Tableau parameter definitions and their usage from cached workbook
and published-datasource XML files (typically populated by a prior
`parse_workbook_xml --all-workbooks --all-datasources` run).

Parameters in Tableau live in two places:

  * Workbook XML — inside `<datasource name='Parameters'>` (the special
    Parameters datasource). The workbook duplicates this block once per
    sheet's datasource-list — dedupe by parameter `name` within each asset.
  * Published-datasource XML — at the datasource level as `<column
    param-domain-type=...>` (newer Tableau lets a PDS carry parameters).

Each `<column param-domain-type='any|list|range'>` parameter is emitted
once per (asset, parameter). Usage is collected separately:

  * calc_field — `<calculation formula="...[ParamInternalName]...">`
    inside a `<column>` field definition.
  * dashboard_control — `<dashboard>/<zone param="[ParamInternalName]">`
    exposes the parameter as a control on a dashboard.
  * filter — a `<filter>` (or any descendant) attribute value contains
    `[Parameters].[ParamInternalName]`. Less common.
  * parameter_action — `<parameter-action>` element (Tableau's click-driven
    parameter update). Rare.

Outputs:

  tableau_parameters_<utc>.csv          (one row per (asset, parameter))
  tableau_parameter_usage_<utc>.csv     (one row per usage site)

Both CSVs include the asset's full project_path so WIP / sandbox / production
workbooks can be filtered apart.

Usage:
    python -m src.parameters_inventory --site oldSite
        (signs in to enumerate luid + project_path, reads cached XMLs from
         temp/ — does NOT re-download; falls back to empty luid/path if the
         asset isn't in the cache)
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import tableauserverclient as TSC

from src.main import build_project_paths
from src.parse_workbook_xml import open_tableau_xml
from src.tableau_client import safe_signin, signin_for_site

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"
OUTPUT_DIR = ROOT / "output"
TEMP_DIR = ROOT / "temp"


# --------------------------------------------------------------------------- #
# Output schemas
# --------------------------------------------------------------------------- #

PARAM_COLUMNS = [
    "site_name",
    "extracted_at",
    "asset_kind",                       # workbook | published_datasource
    "asset_luid",
    "asset_name",
    "asset_project_path",
    "parameter_internal_name",
    "parameter_caption",
    "parameter_datatype",
    "parameter_type",
    "parameter_domain_type",            # any | list | range
    "current_value",
    "current_alias",
    "allowed_values",                   # "any" | "v1; v2; ..." | "min..max [step=...]"
    "value_count",
    "default_value_field_ref",          # raw [ds].[field] string
    "default_value_field_ds",
    "default_value_field_name",
    "usage_count_calc_fields",
    "usage_count_dashboards",
    "usage_count_filters",
    "usage_count_parameter_actions",
]

USAGE_COLUMNS = [
    "site_name",
    "extracted_at",
    "asset_kind",
    "asset_luid",
    "asset_name",
    "asset_project_path",
    "parameter_internal_name",
    "parameter_caption",
    "usage_kind",                       # calc_field | dashboard_control | filter | parameter_action
    "usage_target_id",                  # field internal name / dashboard internal name / sheet name
    "usage_target_name",                # human caption
    "usage_context",                    # 80-char snippet showing the reference
]


# --------------------------------------------------------------------------- #
# Parameter extraction
# --------------------------------------------------------------------------- #

def _param_records(root: ET.Element) -> list[dict]:
    """Return one record per distinct parameter (deduped by internal name).

    Tableau duplicates the `<datasource name='Parameters'>` block once per
    sheet's datasource-list, so the same parameter element appears many times
    — keep just the first.
    """
    records_by_name: dict[str, dict] = {}
    for column in root.iter("column"):
        domain_type = column.get("param-domain-type")
        if not domain_type:
            continue
        internal_name = column.get("name") or ""
        if not internal_name or internal_name in records_by_name:
            continue
        records_by_name[internal_name] = _build_param_record(column, domain_type)
    return list(records_by_name.values())


def _build_param_record(col: ET.Element, pdt: str) -> dict:
    members = list(col.findall("./members/member"))
    aliases = {alias.get("key"): alias.get("value") or "" for alias in col.findall("./aliases/alias")}
    range_el = col.find("./range")

    if pdt == "list":
        # Prefer the member alias when present; fall back to raw value.
        member_labels = []
        for member in members:
            raw_value = (member.get("value") or "").strip('"')
            alias_label = (member.get("alias")
                           or aliases.get(raw_value, "")
                           or aliases.get(member.get("value", ""), ""))
            member_labels.append(
                f"{alias_label} ({raw_value})"
                if alias_label and alias_label != raw_value
                else raw_value
            )
        allowed = "; ".join(member_labels)
        value_count = len(members)
    elif pdt == "range":
        if range_el is not None:
            range_min = range_el.get("min") or ""
            range_max = range_el.get("max") or ""
            range_step = range_el.get("granularity") or range_el.get("step") or ""
            allowed = f"{range_min}..{range_max}" + (f" [step={range_step}]" if range_step else "")
        else:
            allowed = "range (unspecified)"
        value_count = 0
    else:
        allowed = "any"
        value_count = 0

    current_value = col.get("value") or ""
    current_alias = col.get("alias") or aliases.get(current_value.strip('"'), "")

    default_field_ref = col.get("default-value-field") or ""
    default_field_ds, default_field_name = _parse_field_ref(default_field_ref)

    return {
        "parameter_internal_name": col.get("name") or "",
        "parameter_caption": col.get("caption") or "",
        "parameter_datatype": col.get("datatype") or "",
        "parameter_type": col.get("type") or "",
        "parameter_domain_type": pdt,
        "current_value": current_value,
        "current_alias": current_alias,
        "allowed_values": allowed[:500],
        "value_count": value_count,
        "default_value_field_ref": default_field_ref,
        "default_value_field_ds": default_field_ds,
        "default_value_field_name": default_field_name,
    }


def _parse_field_ref(ref: str) -> tuple[str, str]:
    """`[ds].[field]` -> (ds, field). Handles bare `[field]` (no ds) too."""
    if not ref:
        return "", ""
    # The ds and field parts are each bracket-wrapped. Find the boundary `].[`.
    boundary = ref.find("].[")
    if boundary > 0:
        ds = ref[1:boundary]
        field = ref[boundary + 3:].rstrip("]")
        return ds, field
    # bare [field]
    if ref.startswith("[") and ref.endswith("]"):
        return "", ref[1:-1]
    return "", ref


# --------------------------------------------------------------------------- #
# Usage extraction
# --------------------------------------------------------------------------- #

# Build parent map once per XML so we can walk up from <calculation> to its
# enclosing <column> (the calc field) to get the field's caption + name.
def _parents(root: ET.Element) -> dict:
    return {child: parent for parent in root.iter() for child in parent}


def _usage_records(root: ET.Element, param_names: set[str]) -> list[dict]:
    """Walk the XML for every place a parameter is referenced. Returns a list
    of usage dicts (without asset context — caller attaches that).
    """
    usages: list[dict] = []
    if not param_names:
        return usages
    parent_of = _parents(root)

    # 1. Calc field references: scan <calculation formula="..."> for param names.
    for calc_el in root.iter("calculation"):
        formula = calc_el.get("formula") or ""
        if not formula:
            continue
        for param_name in param_names:
            if param_name in formula:
                # Walk up to find the enclosing <column> field definition.
                field_col = parent_of.get(calc_el)
                target_id = ""
                target_name = ""
                if field_col is not None and field_col.tag == "column":
                    target_id = field_col.get("name") or ""
                    target_name = field_col.get("caption") or target_id
                usages.append({
                    "parameter_internal_name": param_name,
                    "usage_kind": "calc_field",
                    "usage_target_id": target_id,
                    "usage_target_name": target_name,
                    "usage_context": _around(formula, param_name, 80),
                })

    # 2. Dashboard controls: <dashboard>/<zone param="[ParamInternalName]">.
    for dashboard in root.iter("dashboard"):
        dashboard_name = dashboard.get("name") or ""
        dashboard_caption = dashboard.get("caption") or dashboard_name
        for zone in dashboard.iter("zone"):
            zone_param = zone.get("param")
            if not zone_param:
                continue
            # Normalize: param attr may be the bare internal name or [Parameters].[Name]
            for param_name in param_names:
                if (param_name == zone_param or zone_param.endswith(param_name)
                        or f"].{param_name}" in zone_param):
                    usages.append({
                        "parameter_internal_name": param_name,
                        "usage_kind": "dashboard_control",
                        "usage_target_id": dashboard_name,
                        "usage_target_name": dashboard_caption,
                        "usage_context": zone_param[:80],
                    })

    # 3. Filters: serialize the filter and look for param refs.
    # Walk worksheets so we can attribute the filter to a sheet name.
    for worksheet in root.iter("worksheet"):
        sheet_name = worksheet.get("name") or ""
        for filter_el in worksheet.iter("filter"):
            filter_xml = ET.tostring(filter_el, encoding="unicode")
            for param_name in param_names:
                if param_name in filter_xml and param_name != "":
                    # Avoid double-counting calc-field references that happen
                    # to live under a filter's <calculation>: only count when
                    # the param appears in a direct filter attribute or
                    # immediate child, not deep in a nested calc.
                    if _filter_attribute_mentions(filter_el, param_name):
                        usages.append({
                            "parameter_internal_name": param_name,
                            "usage_kind": "filter",
                            "usage_target_id": sheet_name,
                            "usage_target_name": sheet_name,
                            "usage_context": _around(filter_xml, param_name, 80),
                        })

    # 4. <parameter-action> elements.
    for action_el in root.iter("parameter-action"):
        action_param = (action_el.get("parameter-name") or action_el.get("param")
                        or action_el.get("source-field") or "")
        for param_name in param_names:
            if param_name and (param_name == action_param or param_name in action_param):
                usages.append({
                    "parameter_internal_name": param_name,
                    "usage_kind": "parameter_action",
                    "usage_target_id": action_el.get("name") or "",
                    "usage_target_name": action_el.get("caption") or action_el.get("name") or "",
                    "usage_context": ET.tostring(action_el, encoding="unicode")[:80],
                })

    return usages


def _filter_attribute_mentions(filt: ET.Element, pname: str) -> bool:
    """True if the parameter name appears as a value of any attribute of the
    filter element or its direct children (not deeply nested). Avoids
    double-counting calc-field refs that happen to live inside a filter's
    <calculation> subtree (those are handled by the calc_field walker).
    """
    current_level: list[ET.Element] = [filt]
    depth = 0
    while current_level and depth < 3:
        next_level: list[ET.Element] = []
        for element in current_level:
            for attr_value in element.attrib.values():
                if pname in attr_value:
                    return True
            next_level.extend(list(element))
        current_level = next_level
        depth += 1
    return False


def _around(text: str, needle: str, span: int) -> str:
    """Return a whitespace-trimmed snippet of `text` centered on `needle`."""
    match_index = text.find(needle)
    if match_index < 0:
        return ""
    start = max(0, match_index - span // 2)
    end = min(len(text), match_index + len(needle) + span // 2)
    return text[start:end].replace("\n", " ").strip()


# --------------------------------------------------------------------------- #
# Asset metadata + cache discovery
# --------------------------------------------------------------------------- #

def _content_url_from_xml(root: ET.Element) -> str:
    repo_el = root.find("./repository-location")
    return repo_el.get("id") if repo_el is not None else ""


def _asset_kind_from_root(root: ET.Element) -> str:
    if root.tag == "workbook":
        return "workbook"
    if root.tag == "datasource":
        return "published_datasource"
    return ""


def _discover_cached_files() -> list[Path]:
    return sorted(list(TEMP_DIR.glob("*.twbx")) + list(TEMP_DIR.glob("*.twb"))
                  + list(TEMP_DIR.glob("*.tdsx")) + list(TEMP_DIR.glob("*.tds")))


def _build_asset_lookup(server, project_paths: dict[str, str]) -> dict[str, dict]:
    """Return content_url -> {luid, name, project_path, kind}. Walks workbooks
    + datasources via TSC.Pager — fast (metadata only, no XML downloads).
    """
    assets_by_content_url: dict[str, dict] = {}
    for workbook in TSC.Pager(server.workbooks):
        content_url = getattr(workbook, "content_url", None) or ""
        if content_url:
            assets_by_content_url[content_url] = {
                "luid": workbook.id,
                "name": workbook.name,
                "project_path": project_paths.get(workbook.project_id, workbook.project_name or ""),
                "kind": "workbook",
            }
    for datasource in TSC.Pager(server.datasources):
        content_url = getattr(datasource, "content_url", None) or ""
        if content_url:
            assets_by_content_url[content_url] = {
                "luid": datasource.id,
                "name": datasource.name,
                "project_path": project_paths.get(datasource.project_id, datasource.project_name or ""),
                "kind": "published_datasource",
            }
    return assets_by_content_url


# --------------------------------------------------------------------------- #
# Row assembly
# --------------------------------------------------------------------------- #

def _build_param_row(site: str, extracted_at: str, asset: dict, p: dict,
                     usage_counts: Counter) -> dict:
    param_name = p["parameter_internal_name"]
    return {
        "site_name": site,
        "extracted_at": extracted_at,
        "asset_kind": asset.get("kind", ""),
        "asset_luid": asset.get("luid", ""),
        "asset_name": asset.get("name", ""),
        "asset_project_path": asset.get("project_path", ""),
        **p,
        "usage_count_calc_fields": usage_counts.get((param_name, "calc_field"), 0),
        "usage_count_dashboards": usage_counts.get((param_name, "dashboard_control"), 0),
        "usage_count_filters": usage_counts.get((param_name, "filter"), 0),
        "usage_count_parameter_actions": usage_counts.get((param_name, "parameter_action"), 0),
    }


def _build_usage_row(site: str, extracted_at: str, asset: dict, params_by_name: dict[str, dict],
                     u: dict) -> dict:
    param = params_by_name.get(u["parameter_internal_name"], {})
    return {
        "site_name": site,
        "extracted_at": extracted_at,
        "asset_kind": asset.get("kind", ""),
        "asset_luid": asset.get("luid", ""),
        "asset_name": asset.get("name", ""),
        "asset_project_path": asset.get("project_path", ""),
        "parameter_internal_name": u["parameter_internal_name"],
        "parameter_caption": param.get("parameter_caption", ""),
        "usage_kind": u["usage_kind"],
        "usage_target_id": u.get("usage_target_id", ""),
        "usage_target_name": u.get("usage_target_name", ""),
        "usage_context": u.get("usage_context", "")[:240],
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--site", required=True, help="Site key from config.json")
    parser.add_argument("--no-server", action="store_true",
                        help="Skip the server lookup; emit rows with empty luid/project_path.")
    args = parser.parse_args()

    cfg = json.loads(CONFIG_PATH.read_text())
    extracted_at = datetime.now(timezone.utc).isoformat()

    cached_files = _discover_cached_files()
    if not cached_files:
        print(f"no cached XMLs found in {TEMP_DIR} — run parse_workbook_xml first",
              file=sys.stderr)
        return 2
    print(f"found {len(cached_files)} cached XML files in {TEMP_DIR}", flush=True)

    # Build content_url -> asset metadata. Skip with --no-server for offline runs.
    cu_to_asset: dict[str, dict] = {}
    if args.no_server:
        print(
            "warning: --no-server is set — every row will have empty asset_luid "
            "and asset_project_path. Re-run without --no-server to populate them.",
            file=sys.stderr, flush=True,
        )
    if not args.no_server:
        server, auth = signin_for_site(cfg, args.site)
        print(f"signing in to site {args.site}...", flush=True)
        with safe_signin(server, auth):
            projects = list(TSC.Pager(server.projects))
            project_paths = build_project_paths(projects)
            cu_to_asset = _build_asset_lookup(server, project_paths)
        print(f"resolved {len(cu_to_asset)} server assets (workbooks + datasources)",
              flush=True)

    param_rows: list[dict] = []
    usage_rows: list[dict] = []
    matched = 0
    unmatched = 0

    for path in cached_files:
        try:
            xml_text = open_tableau_xml(path)
            root = ET.fromstring(xml_text)
        except Exception as exc:
            print(f"  skipping {path.name}: {exc}", file=sys.stderr)
            continue
        kind = _asset_kind_from_root(root)
        if not kind:
            continue
        content_url = _content_url_from_xml(root)
        asset = cu_to_asset.get(content_url) or {
            "kind": kind, "luid": "", "name": path.stem, "project_path": "",
        }
        # If we have server info, prefer it (so asset name is the real name,
        # not the filename).
        asset.setdefault("kind", kind)

        params = _param_records(root)
        if not params:
            continue
        params_by_name = {param["parameter_internal_name"]: param for param in params}
        usages = _usage_records(root, set(params_by_name.keys()))
        # Aggregate counts: (parameter_name, usage_kind) -> n
        counts: Counter = Counter()
        for usage in usages:
            counts[(usage["parameter_internal_name"], usage["usage_kind"])] += 1

        for param in params:
            param_rows.append(_build_param_row(args.site, extracted_at, asset, param, counts))
        for usage in usages:
            usage_rows.append(_build_usage_row(args.site, extracted_at, asset, params_by_name, usage))

        if content_url in cu_to_asset:
            matched += 1
        else:
            unmatched += 1

    print(f"matched {matched} cached files to server assets, {unmatched} unmatched "
          f"(empty luid/project_path for those)", flush=True)

    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    # Convention: {site}_{intent}_{layer}_{variant}_{ts}.csv
    site = args.site
    params_path = OUTPUT_DIR / f"{site}_inventory_parameters_deduped_{stamp}.csv"
    with params_path.open("w", newline="", encoding="utf-8") as params_file:
        writer = csv.DictWriter(params_file, fieldnames=PARAM_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(param_rows)
    print(f"wrote {len(param_rows)} parameter rows -> {params_path.name}", flush=True)

    usage_path = OUTPUT_DIR / f"{site}_usage_parameters_verbose_{stamp}.csv"
    with usage_path.open("w", newline="", encoding="utf-8") as usage_file:
        writer = csv.DictWriter(usage_file, fieldnames=USAGE_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(usage_rows)
    print(f"wrote {len(usage_rows)} usage rows -> {usage_path.name}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
