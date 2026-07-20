"""Inventory every Tableau field (across all datasources) on a site, with
calc-field formulas, upstream-column mappings, and a usage_count joined
from the sheets_inventory output.

Outputs:
  output/tableau_fields_<utc>.csv         — one row per field
  output/tableau_field_columns_<utc>.csv  — field × upstream column

Pipeline:
  1. Load sheet_fields CSV (output of `tableau-sheets-inventory`) to build a
     field_id -> usage_count map. Without it, usage stats stay 0/False.
  2. Paginated `fieldsConnection` walk. ColumnField + CalculatedField get
     dataType/role; CalculatedField also gets formula. Other 9 Field
     subtypes fall back to interface-level data only. Each page also
     emits field_column rows from `upstreamColumns`.
  3. Checkpointed write: rows append to a .partial CSV every 5 pages with
     atomic cursor save, so an interrupted run resumes from the last
     completed page on the next invocation.

Usage:
    python -m src.fields_inventory --site oldSite
    python -m src.fields_inventory --site oldSite \\
        --sheet-fields-csv output/tableau_sheet_fields_<utc>.csv
    python -m src.fields_inventory --site oldSite --no-resume
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import tableauserverclient as TSC

from src.checkpoint import CheckpointedCsvWriter
from src.main import build_project_paths, project_id_by_luid
from src.tableau_client import query_with_retry, safe_signin, signin_for_site

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"
OUTPUT_DIR = ROOT / "output"


# --------------------------------------------------------------------------- #
# GraphQL queries
# --------------------------------------------------------------------------- #
# Inline fragments only for ColumnField + CalculatedField — those are the
# only two Field subtypes that reliably expose dataType/role/formula in API
# 3.28 (probed). Other 9 concrete types (Bin, Combined, CombinedSet,
# Datasource, Group, Hierarchy, Set, Analytics, Lens) come back with just
# the interface-level fields.
FIELDS_QUERY = """
query($first: Int!, $after: String) {
  fieldsConnection(first: $first, after: $after) {
    totalCount
    pageInfo { hasNextPage endCursor }
    nodes {
      __typename
      id
      name
      fullyQualifiedName
      isHidden
      description
      datasource {
        __typename
        ... on EmbeddedDatasource { id name workbook { luid name } }
        ... on PublishedDatasource { luid name }
      }
      ... on ColumnField { dataType role }
      ... on CalculatedField { formula dataType role }
      upstreamColumns {
        id
        name
        table {
          __typename
          ... on DatabaseTable { id name fullName schema database { id name connectionType } }
          ... on CustomSQLTable { id name query database { id name connectionType } }
        }
      }
    }
  }
}
"""

# Published-datasource fields aren't surfaced by fieldsConnection (probed —
# fieldsConnection returns only fields where datasource is EmbeddedDatasource).
# Walk publishedDatasourcesConnection separately with fields nested inline.
# Small initial page size because each PDS can carry hundreds of fields, each
# with upstreamColumns — adaptive halving handles node-limit cases.
PDS_FIELDS_QUERY = """
query($first: Int!, $after: String) {
  publishedDatasourcesConnection(first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      luid
      name
      fields {
        __typename
        id
        name
        fullyQualifiedName
        isHidden
        description
        ... on ColumnField { dataType role }
        ... on CalculatedField { formula dataType role }
        upstreamColumns {
          id name
          table {
            __typename
            ... on DatabaseTable { id schema database { id name connectionType } }
            ... on CustomSQLTable { id database { id name connectionType } }
          }
        }
      }
    }
  }
}
"""


# --------------------------------------------------------------------------- #
# Output schemas
# --------------------------------------------------------------------------- #

FIELDS_COLUMNS = [
    "site_name",
    "extracted_at",
    "field_id",
    "field_name",
    "fully_qualified_name",
    "field_type",
    "data_type",
    "role",
    "is_hidden",
    "description",
    "formula",
    "datasource_kind",
    "embedded_datasource_id",
    "embedded_datasource_name",
    "containing_workbook_luid",
    "containing_workbook_name",
    "containing_workbook_project_path",
    "published_datasource_luid",
    "published_datasource_name",
    "published_datasource_project_path",
    "usage_count",
    "is_used",
]

FIELD_COLUMNS_COLUMNS = [
    "site_name",
    "extracted_at",
    "field_id",
    "column_id",
    "column_name",
    "table_id",
    "table_kind",
    "table_name",
    "table_full_name",      # `[db].[schema].[table]` for DatabaseTable, custom SQL ref for CustomSQLTable
    "schema",
    "database_id",
    "database_name",
    "connection_type",
]

# Schema for the deduped view: one row per field_id, with workbook / PDS
# context aggregated into semicolon-joined lists and usage summed.
FIELDS_DEDUPED_COLUMNS = [
    "site_name",
    "field_id",
    "field_name",
    "fully_qualified_name",
    "field_type",
    "data_type",
    "role",
    "is_hidden",
    "description",
    "formula",
    "datasource_kinds",          # semicolon-joined: embedded;published
    "containing_workbook_count",
    "containing_workbook_names", # semicolon-joined
    "published_datasource_count",
    "published_datasource_names",
    "usage_count_total",         # sum across all asset contexts
    "is_used_any",
    "extracted_at",
]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _load_usage_counts(path: Path | None) -> Counter:
    """Count occurrences of each field_id in the sheet_fields CSV. Empty map
    if no path given. Caller decides whether to require it."""
    usage_by_field_id: Counter = Counter()
    if not path:
        return usage_by_field_id
    if not path.exists():
        print(f"  warning: --sheet-fields-csv {path} does not exist; usage stats will be 0", file=sys.stderr)
        return usage_by_field_id
    with path.open(newline="", encoding="utf-8-sig") as csv_file:
        for row in csv.DictReader(csv_file):
            field_id = (row.get("field_id") or "").strip()
            if field_id:
                usage_by_field_id[field_id] += 1
    print(f"  loaded {sum(usage_by_field_id.values())} usage references across {len(usage_by_field_id)} fields from {path.name}", flush=True)
    return usage_by_field_id


def _auto_find_sheet_fields() -> Path | None:
    """Pick the most recent tableau_sheet_fields_*.csv from output/."""
    sheet_fields_files = sorted(OUTPUT_DIR.glob("tableau_sheet_fields_*.csv"))
    return sheet_fields_files[-1] if sheet_fields_files else None


def _field_row(
    site: str,
    extracted_at: str,
    f: dict,
    usage_counts: Counter,
    wb_path_for: callable,
    pds_path_for: callable,
) -> dict:
    """Row for fields returned by fieldsConnection (embedded-DS scope).

    Project paths are looked up via the REST-derived maps passed in as
    closures — wb_path_for(workbook_luid) and pds_path_for(pds_luid) each
    return '' when the asset isn't in the map.
    """
    datasource = f.get("datasource") or {}
    datasource_typename = datasource.get("__typename") or ""
    is_embedded = datasource_typename == "EmbeddedDatasource"
    is_published = datasource_typename == "PublishedDatasource"
    workbook = (datasource.get("workbook") or {}) if is_embedded else {}
    workbook_luid = workbook.get("luid") or ""
    pds_luid = (datasource.get("luid") if is_published else "") or ""
    field_id = f.get("id") or ""
    usage = usage_counts.get(field_id, 0)
    return {
        "site_name": site,
        "extracted_at": extracted_at,
        "field_id": field_id,
        "field_name": f.get("name") or "",
        "fully_qualified_name": f.get("fullyQualifiedName") or "",
        "field_type": f.get("__typename") or "",
        "data_type": f.get("dataType") or "",
        "role": f.get("role") or "",
        "is_hidden": bool(f.get("isHidden")) if f.get("isHidden") is not None else "",
        "description": f.get("description") or "",
        "formula": f.get("formula") or "",
        "datasource_kind": "embedded" if is_embedded else ("published" if is_published else ""),
        "embedded_datasource_id": (datasource.get("id") if is_embedded else "") or "",
        "embedded_datasource_name": (datasource.get("name") if is_embedded else "") or "",
        "containing_workbook_luid": workbook_luid,
        "containing_workbook_name": workbook.get("name") or "",
        "containing_workbook_project_path": wb_path_for(workbook_luid),
        "published_datasource_luid": pds_luid,
        "published_datasource_name": (datasource.get("name") if is_published else "") or "",
        "published_datasource_project_path": pds_path_for(pds_luid),
        "usage_count": usage,
        "is_used": "True" if usage > 0 else "False",
    }


def _field_row_from_pds(
    site: str,
    extracted_at: str,
    pds: dict,
    f: dict,
    usage_counts: Counter,
    pds_path_for: callable,
) -> dict:
    """Row for fields returned by the per-PDS walk — datasource info comes
    from the enclosing publishedDatasource node, not the field itself."""
    field_id = f.get("id") or ""
    usage = usage_counts.get(field_id, 0)
    pds_luid = pds.get("luid") or ""
    return {
        "site_name": site,
        "extracted_at": extracted_at,
        "field_id": field_id,
        "field_name": f.get("name") or "",
        "fully_qualified_name": f.get("fullyQualifiedName") or "",
        "field_type": f.get("__typename") or "",
        "data_type": f.get("dataType") or "",
        "role": f.get("role") or "",
        "is_hidden": bool(f.get("isHidden")) if f.get("isHidden") is not None else "",
        "description": f.get("description") or "",
        "formula": f.get("formula") or "",
        "datasource_kind": "published",
        "embedded_datasource_id": "",
        "embedded_datasource_name": "",
        "containing_workbook_luid": "",
        "containing_workbook_name": "",
        "containing_workbook_project_path": "",
        "published_datasource_luid": pds_luid,
        "published_datasource_name": pds.get("name") or "",
        "published_datasource_project_path": pds_path_for(pds_luid),
        "usage_count": usage,
        "is_used": "True" if usage > 0 else "False",
    }


def _column_rows(site: str, extracted_at: str, f: dict) -> list[dict]:
    """One field_column row per upstream column backing the given field."""
    column_rows = []
    field_id = f.get("id") or ""
    for column in (f.get("upstreamColumns") or []):
        table = column.get("table") or {}
        database = table.get("database") or {}
        column_rows.append({
            "site_name": site,
            "extracted_at": extracted_at,
            "field_id": field_id,
            "column_id": column.get("id") or "",
            "column_name": column.get("name") or "",
            "table_id": table.get("id") or "",
            "table_kind": table.get("__typename") or "",
            # `name` is populated by both DatabaseTable and CustomSQLTable; the
            # `query` field on CustomSQLTable is the SQL text itself, which we
            # don't store here — that's available via parse_workbook_xml.
            "table_name": table.get("name") or "",
            "table_full_name": table.get("fullName") or "",
            "schema": table.get("schema") or "",
            "database_id": database.get("id") or "",
            "database_name": database.get("name") or "",
            "connection_type": database.get("connectionType") or "",
        })
    return column_rows


def _deduped_fields_rows(verbose_csv: Path) -> list[dict]:
    """Collapse the verbose fields CSV (one row per (field_id, asset context))
    into one row per field_id. Containing workbooks and published-datasource
    names are aggregated to semicolon-joined lists.
    """
    from collections import defaultdict
    base_by_field_id: dict[str, dict] = {}
    workbook_names: dict[str, set[str]] = defaultdict(set)
    pds_names: dict[str, set[str]] = defaultdict(set)
    datasource_kinds: dict[str, set[str]] = defaultdict(set)
    usage_total: dict[str, int] = defaultdict(int)
    used_any: dict[str, bool] = defaultdict(bool)
    with verbose_csv.open(newline="", encoding="utf-8") as csv_file:
        for row in csv.DictReader(csv_file):
            field_id = row.get("field_id") or ""
            if not field_id:
                continue
            if field_id not in base_by_field_id:
                base_by_field_id[field_id] = {
                    "site_name": row.get("site_name", ""),
                    "field_id": field_id,
                    "field_name": row.get("field_name", ""),
                    "fully_qualified_name": row.get("fully_qualified_name", ""),
                    "field_type": row.get("field_type", ""),
                    "data_type": row.get("data_type", ""),
                    "role": row.get("role", ""),
                    "is_hidden": row.get("is_hidden", ""),
                    "description": row.get("description", ""),
                    "formula": row.get("formula", ""),
                    "extracted_at": row.get("extracted_at", ""),
                }
            if row.get("containing_workbook_name"):
                workbook_names[field_id].add(row["containing_workbook_name"])
            if row.get("published_datasource_name"):
                pds_names[field_id].add(row["published_datasource_name"])
            if row.get("datasource_kind"):
                datasource_kinds[field_id].add(row["datasource_kind"])
            try:
                usage_total[field_id] += int(row.get("usage_count") or 0)
            except ValueError:
                pass
            if (row.get("is_used") or "").lower() == "true":
                used_any[field_id] = True
    deduped_rows: list[dict] = []
    for field_id, base in base_by_field_id.items():
        base["datasource_kinds"] = "; ".join(sorted(datasource_kinds[field_id]))
        base["containing_workbook_count"] = len(workbook_names[field_id])
        base["containing_workbook_names"] = "; ".join(sorted(workbook_names[field_id]))
        base["published_datasource_count"] = len(pds_names[field_id])
        base["published_datasource_names"] = "; ".join(sorted(pds_names[field_id]))
        base["usage_count_total"] = usage_total[field_id]
        base["is_used_any"] = "True" if used_any[field_id] else "False"
        deduped_rows.append(base)
    return deduped_rows


# --------------------------------------------------------------------------- #
# Paginated fetch (inline so we can checkpoint at page boundaries)
# --------------------------------------------------------------------------- #

def _fetch_pages_generic(server, auth, query: str, conn_key: str, start_cursor: str | None, initial_page: int):
    """Yield (nodes, end_cursor, has_next) tuples per page for any
    *Connection field. Adaptive page size on nodeLimitExceeded (halves),
    aborts on other GraphQL errors. Inherits auth refresh + retry from
    query_with_retry.
    """
    cursor = start_cursor
    page_size = initial_page
    min_page = 1
    while True:
        result = query_with_retry(
            server, auth, query, {"first": page_size, "after": cursor}
        )
        errors = result.get("errors") or []
        if errors:
            errors_text = json.dumps(errors).lower()
            is_node_limit = any(s in errors_text for s in ("nodelimit", "node limit", "complexity", "exceeded"))
            if is_node_limit and page_size > min_page:
                page_size = max(min_page, page_size // 2)
                print(f"  {conn_key}: node limit; retrying at page_size={page_size}", file=sys.stderr)
                continue
            raise RuntimeError(f"{conn_key} errors: {errors}")
        connection = (result.get("data") or {}).get(conn_key) or {}
        nodes = connection.get("nodes") or []
        page_info = connection.get("pageInfo") or {}
        end_cursor = page_info.get("endCursor")
        has_next = bool(page_info.get("hasNextPage"))
        yield nodes, end_cursor, has_next
        if not has_next:
            return
        cursor = end_cursor


def _fetch_pages(server, auth, start_cursor: str | None, initial_page: int = 100):
    """Embedded-DS fields walk via fieldsConnection."""
    yield from _fetch_pages_generic(server, auth, FIELDS_QUERY, "fieldsConnection", start_cursor, initial_page)


def _fetch_pds_pages(server, auth, initial_page: int = 5):
    """Published-DS fields walk via publishedDatasourcesConnection (with fields
    nested inline). Smaller default page size because each PDS pulls all its
    fields + upstreamColumns in one node — easy to trip node limits otherwise.
    """
    yield from _fetch_pages_generic(server, auth, PDS_FIELDS_QUERY, "publishedDatasourcesConnection", None, initial_page)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--site", required=True, help="Site key from config.json")
    parser.add_argument(
        "--sheet-fields-csv",
        type=Path,
        help="Path to tableau_sheet_fields_*.csv. If omitted, auto-picks the latest from output/.",
    )
    parser.add_argument(
        "--no-resume",
        action="store_true",
        help="Ignore any existing checkpoint and start fresh.",
    )
    parser.add_argument(
        "--initial-page-size",
        type=int,
        default=100,
        help="Initial pagination size (auto-halves on node-limit errors). Default 100.",
    )
    args = parser.parse_args()

    config = json.loads(CONFIG_PATH.read_text())
    server, auth = signin_for_site(config, args.site)
    extracted_at = datetime.now(timezone.utc).isoformat()

    # Resolve sheet_fields source (explicit or auto)
    sheet_fields_path = args.sheet_fields_csv or _auto_find_sheet_fields()
    if sheet_fields_path:
        print(f"using sheet_fields CSV: {sheet_fields_path}", flush=True)
    else:
        print("no sheet_fields CSV found; usage_count will be 0 for every field. "
              "Run tableau-sheets-inventory first to populate it.", file=sys.stderr)
    usage_counts = _load_usage_counts(sheet_fields_path)

    # Output paths (final + checkpoint for fields; field_columns appended
    # next to its final path without its own cursor for simplicity).
    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    # Convention: {site}_{intent}_{layer}_{variant}_{ts}.csv
    site = args.site
    fields_final = OUTPUT_DIR / f"{site}_inventory_fields_verbose_{stamp}.csv"
    field_cols_final = OUTPUT_DIR / f"{site}_upstream_field-columns_verbose_{stamp}.csv"
    fields_deduped_final = OUTPUT_DIR / f"{site}_inventory_fields_deduped_{stamp}.csv"
    cursor_path = OUTPUT_DIR / f".{site}_inventory_fields.checkpoint.json"

    if args.no_resume and cursor_path.exists():
        cursor_path.unlink()

    fields_writer = CheckpointedCsvWriter(fields_final, cursor_path, FIELDS_COLUMNS)
    # field_columns: write to a .partial sibling; we'll rename at the end.
    field_cols_partial = field_cols_final.with_suffix(field_cols_final.suffix + ".partial")
    if not field_cols_partial.exists():
        with field_cols_partial.open("w", newline="", encoding="utf-8") as partial_file:
            csv.DictWriter(partial_file, fieldnames=FIELD_COLUMNS_COLUMNS).writeheader()

    print(f"[{args.site}] fieldsConnection walk starting "
          f"(resume cursor={(fields_writer.cursor or '')[:8] or 'none'}, "
          f"page_size={args.initial_page_size})...", flush=True)

    pages_done = 0
    fields_total = 0
    flush_every = 5  # pages

    pending_fields: list[dict] = []
    pending_columns: list[dict] = []
    latest_cursor = fields_writer.cursor

    with safe_signin(server, auth):
        # ----- Build REST-derived project_path lookups (one-time, fast) ----- #
        projects = list(TSC.Pager(server.projects))
        path_by_proj_id = build_project_paths(projects)
        wb_proj = project_id_by_luid(server.workbooks)
        ds_proj = project_id_by_luid(server.datasources)

        def wb_path_for(luid: str) -> str:
            return path_by_proj_id.get(wb_proj.get(luid or ""), "")

        def pds_path_for(luid: str) -> str:
            return path_by_proj_id.get(ds_proj.get(luid or ""), "")

        # ----- Pass 1: embedded-DS fields via fieldsConnection ----- #
        for nodes, end_cursor, has_next in _fetch_pages(
            server, auth, latest_cursor, args.initial_page_size
        ):
            for field in nodes:
                pending_fields.append(_field_row(
                    args.site, extracted_at, field, usage_counts, wb_path_for, pds_path_for
                ))
                pending_columns.extend(_column_rows(args.site, extracted_at, field))
            fields_total += len(nodes)
            pages_done += 1
            latest_cursor = end_cursor

            if pages_done % flush_every == 0 or not has_next:
                fields_writer.append(pending_fields)
                if pending_columns:
                    with field_cols_partial.open("a", newline="", encoding="utf-8") as partial_file:
                        csv.DictWriter(partial_file, fieldnames=FIELD_COLUMNS_COLUMNS).writerows(pending_columns)
                fields_writer.save_cursor(latest_cursor if has_next else None)
                pending_fields = []
                pending_columns = []
                print(f"  page {pages_done}: {fields_total} fields, "
                      f"checkpoint saved at cursor={(latest_cursor or '')[:8] or 'done'}",
                      flush=True)

        # ----- Pass 2: PUBLISHED-DS fields via per-PDS walk ----- #
        # fieldsConnection only returns fields whose datasource is an
        # EmbeddedDatasource — PDS fields aren't reachable that way (probed).
        # Walk publishedDatasourcesConnection separately. No checkpoint here:
        # PDS count is small (272 on oldSite vs 90k+ embedded fields), so a re-run
        # is cheap if this pass dies.
        print(f"[{args.site}] publishedDatasource fields walk starting...", flush=True)
        pds_total = 0
        pds_field_total = 0
        pending_fields = []
        pending_columns = []
        for nodes, _end, _has in _fetch_pds_pages(server, auth, initial_page=5):
            for pds in nodes:
                pds_total += 1
                for field in (pds.get("fields") or []):
                    pending_fields.append(_field_row_from_pds(
                        args.site, extracted_at, pds, field, usage_counts, pds_path_for
                    ))
                    pending_columns.extend(_column_rows(args.site, extracted_at, field))
                    pds_field_total += 1
                fields_total += len(pds.get("fields") or [])
            # Flush each PDS-page so the partial CSV is up to date if we crash.
            if pending_fields:
                fields_writer.append(pending_fields)
                pending_fields = []
            if pending_columns:
                with field_cols_partial.open("a", newline="", encoding="utf-8") as partial_file:
                    csv.DictWriter(partial_file, fieldnames=FIELD_COLUMNS_COLUMNS).writerows(pending_columns)
                pending_columns = []
            if pds_total % 25 == 0:
                print(f"  pds-fields: {pds_total} pds, {pds_field_total} fields so far",
                      flush=True)
        print(f"[{args.site}]   PDS pass: {pds_total} pds, {pds_field_total} fields", flush=True)

    # Commit: rename partials to finals, remove checkpoint
    fields_writer.commit()
    field_cols_partial.replace(field_cols_final)

    used = sum(1 for count in usage_counts.values() if count > 0)
    print(f"Wrote {fields_total} fields -> {fields_final}")
    print(f"Wrote field-column links -> {field_cols_final}")
    if usage_counts:
        print(f"  ({used} of {fields_total} fields appeared in at least one sheet)")

    # Deduped fields view: one row per (field_id) with containing-workbook /
    # PDS lists aggregated. The verbose CSV has one row per (field_id, asset
    # context) so the same calc_field can appear many times across embedded
    # datasources/workbooks; this view collapses to a single row per field.
    deduped_rows = _deduped_fields_rows(fields_final)
    with fields_deduped_final.open("w", newline="", encoding="utf-8") as deduped_file:
        writer = csv.DictWriter(deduped_file, fieldnames=FIELDS_DEDUPED_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(deduped_rows)
    print(f"Wrote {len(deduped_rows)} deduped field rows -> {fields_deduped_final}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
