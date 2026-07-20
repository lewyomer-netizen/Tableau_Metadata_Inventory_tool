"""Join the field / field_columns / sheets / sheet_fields CSVs to materialize
field-level lineage views that aren't directly produced by any single tool.

Two output CSVs:

  tableau_field_upstream_<utc>.csv
    One row per (field, upstream_column). Answers "what tables does this
    calc field depend on?" Each row carries the field's full context (name,
    type, formula, containing workbook/PDS) joined to the upstream column's
    table (database / schema / table_kind / connection_type).

  tableau_table_downstream_<utc>.csv
    One row per (upstream_column, field). Answers "if I drop this column,
    which fields/workbooks/dashboards break?" Each row aggregates the
    sheets and dashboards that use the affected field via sheet_fields ⋈
    sheets (so a single column→field row tells you the dashboards too).

The Metadata API's `upstreamColumns` already does the transitive walk for
nested calc fields — this script doesn't re-derive lineage, it just joins
the existing CSVs so the result is one row per (field, table) edge with
all context attached.

Usage:
    python -m src.field_lineage \\
        --fields output/tableau_fields_<utc>.csv \\
        --field-columns output/tableau_field_columns_<utc>.csv \\
        --sheet-fields output/tableau_sheet_fields_<utc>.csv \\
        --sheets output/tableau_sheets_<utc>.csv

Defaults: auto-pick the freshest CSV of each prefix in output/.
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
# Output schemas
# --------------------------------------------------------------------------- #

UPSTREAM_COLUMNS = [
    "site_name",
    "extracted_at",
    "field_id",
    "field_name",
    "field_type",
    "data_type",
    "role",
    "formula",
    "containing_workbook_luid",
    "containing_workbook_name",
    "containing_workbook_project_path",
    "published_datasource_luid",
    "published_datasource_name",
    "published_datasource_project_path",
    "usage_count",
    # Upstream column / table:
    "upstream_column_id",
    "upstream_column_name",
    "table_kind",
    "table_name",
    "table_full_name",
    "schema",
    "database_name",
    "connection_type",
]

UPSTREAM_DEDUPED_COLUMNS = [
    "site_name",
    "extracted_at",
    "field_id",
    "field_name",
    "field_type",
    "data_type",
    "role",
    "formula",
    "containing_workbook_luid",
    "containing_workbook_name",
    "containing_workbook_project_path",
    "published_datasource_luid",
    "published_datasource_name",
    "published_datasource_project_path",
    "usage_count",
    "table_kind",
    "table_name",
    "schema",
    "database_name",
    "connection_type",
    "table_full_name",          # connection_type.database.schema.<table>
    "upstream_column_count",
    "upstream_column_names",    # semicolon-joined
]

DOWNSTREAM_COLUMNS = [
    "site_name",
    "extracted_at",
    # Table / column being analyzed:
    "connection_type",
    "database_name",
    "schema",
    "table_name",
    "table_full_name",
    "table_kind",
    "upstream_column_name",
    # Field that depends on the column:
    "field_id",
    "field_name",
    "field_type",
    "containing_workbook_luid",
    "containing_workbook_name",
    "containing_workbook_project_path",
    "published_datasource_luid",
    "published_datasource_name",
    "published_datasource_project_path",
    "usage_count",
    # Sheet / dashboard impact (aggregated across sheet_fields):
    "sheets_using_field",       # semicolon-joined distinct sheet names
    "sheet_count",
    "dashboards_using_field",   # semicolon-joined distinct dashboard names
    "dashboard_count",
]


# --------------------------------------------------------------------------- #
# CSV loading helpers
# --------------------------------------------------------------------------- #

def _pick_freshest(prefix: str) -> Path | None:
    """Return the most recently modified output/<prefix>*.csv, or None."""
    candidates = sorted(OUTPUT_DIR.glob(f"{prefix}*.csv"),
                        key=lambda csv_file: csv_file.stat().st_mtime, reverse=True)
    return candidates[0] if candidates else None


def _load_csv(path: Path) -> list[dict]:
    """Read a CSV into a list of dict rows keyed by header."""
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


# --------------------------------------------------------------------------- #
# Join logic
# --------------------------------------------------------------------------- #

def build_sheet_to_dashboards(sheets_rows: list[dict]) -> dict[str, list[str]]:
    """Map each worksheet's sheet_id to the dashboard names that embed it.

    tableau_sheets.csv stores `contained_in_dashboards` as a semicolon-joined
    string per worksheet; this splits it back into a list of names.
    """
    sheet_to_dashboards: dict[str, list[str]] = {}
    for row in sheets_rows:
        if (row.get("sheet_kind") or "").lower() != "worksheet":
            continue
        sheet_id = row.get("sheet_id") or ""
        dashboards_raw = (row.get("contained_in_dashboards") or "").strip()
        if not sheet_id:
            continue
        dashboards = (
            [name.strip() for name in dashboards_raw.split(";") if name.strip()]
            if dashboards_raw else []
        )
        sheet_to_dashboards[sheet_id] = dashboards
    return sheet_to_dashboards


def build_field_to_sheet_usage(
    sheet_fields_rows: list[dict],
    sheet_to_dashboards: dict[str, list[str]],
) -> dict[str, dict]:
    """field_id -> {"sheets": set[str], "dashboards": set[str]}."""
    usage_by_field: dict[str, dict] = defaultdict(lambda: {"sheets": set(), "dashboards": set()})
    for row in sheet_fields_rows:
        field_id = row.get("field_id") or ""
        sheet_id = row.get("sheet_id") or ""
        sheet_name = row.get("sheet_name") or ""
        if not field_id or not sheet_name:
            continue
        usage_by_field[field_id]["sheets"].add(sheet_name)
        for dashboard_name in sheet_to_dashboards.get(sheet_id, []):
            usage_by_field[field_id]["dashboards"].add(dashboard_name)
    return usage_by_field


def build_fields_lookup(fields_rows: list[dict]) -> dict[str, dict]:
    """field_id -> the full field row from tableau_fields.csv."""
    return {row["field_id"]: row for row in fields_rows if row.get("field_id")}


def write_upstream(
    out_path: Path,
    field_columns_rows: list[dict],
    fields_lookup: dict[str, dict],
) -> int:
    rows_written = 0
    with out_path.open("w", newline="", encoding="utf-8") as out_file:
        writer = csv.DictWriter(out_file, fieldnames=UPSTREAM_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for field_column in field_columns_rows:
            field = fields_lookup.get(field_column.get("field_id", ""))
            if not field:
                continue
            writer.writerow({
                "site_name": field_column.get("site_name") or field.get("site_name") or "",
                "extracted_at": field_column.get("extracted_at") or "",
                "field_id": field.get("field_id", ""),
                "field_name": field.get("field_name", ""),
                "field_type": field.get("field_type", ""),
                "data_type": field.get("data_type", ""),
                "role": field.get("role", ""),
                "formula": field.get("formula", ""),
                "containing_workbook_luid": field.get("containing_workbook_luid", ""),
                "containing_workbook_name": field.get("containing_workbook_name", ""),
                "containing_workbook_project_path": field.get("containing_workbook_project_path", ""),
                "published_datasource_luid": field.get("published_datasource_luid", ""),
                "published_datasource_name": field.get("published_datasource_name", ""),
                "published_datasource_project_path": field.get("published_datasource_project_path", ""),
                "usage_count": field.get("usage_count", "0"),
                "upstream_column_id": field_column.get("column_id", ""),
                "upstream_column_name": field_column.get("column_name", ""),
                "table_kind": field_column.get("table_kind", ""),
                "table_name": field_column.get("table_name", ""),
                "table_full_name": field_column.get("table_full_name", ""),
                "schema": field_column.get("schema", ""),
                "database_name": field_column.get("database_name", ""),
                "connection_type": field_column.get("connection_type", ""),
            })
            rows_written += 1
    return rows_written


def write_upstream_deduped(
    out_path: Path,
    field_columns_rows: list[dict],
    fields_lookup: dict[str, dict],
) -> int:
    """One row per (field_id, table_full_name). Collapses multiple
    upstream-column rows from the same source table into a single row whose
    `upstream_column_names` is a semicolon-joined list.
    """
    from collections import defaultdict
    grouped_rows: dict[tuple, dict] = {}
    columns_by_key: dict[tuple, set[str]] = defaultdict(set)
    for field_column in field_columns_rows:
        field = fields_lookup.get(field_column.get("field_id", ""))
        if not field:
            continue
        database = field_column.get("database_name") or ""
        schema = field_column.get("schema") or ""
        connection_type = field_column.get("connection_type") or ""
        # `table_full_name` comes directly from the Metadata API now (added
        # to fields_inventory's DatabaseTable fragment as `fullName`). Fall
        # back to a synthesized key for older CSVs that pre-date that fix.
        table_kind = field_column.get("table_kind") or ""
        table_name = field_column.get("table_name") or ""
        table_full = field_column.get("table_full_name") or \
            f"{connection_type}.{database}.{schema}.{field_column.get('table_id','')}".strip(".")
        key = (field["field_id"], table_full)
        if key not in grouped_rows:
            grouped_rows[key] = {
                "site_name": field_column.get("site_name") or field.get("site_name") or "",
                "extracted_at": field_column.get("extracted_at") or "",
                "field_id": field.get("field_id", ""),
                "field_name": field.get("field_name", ""),
                "field_type": field.get("field_type", ""),
                "data_type": field.get("data_type", ""),
                "role": field.get("role", ""),
                "formula": field.get("formula", ""),
                "containing_workbook_luid": field.get("containing_workbook_luid", ""),
                "containing_workbook_name": field.get("containing_workbook_name", ""),
                "containing_workbook_project_path": field.get("containing_workbook_project_path", ""),
                "published_datasource_luid": field.get("published_datasource_luid", ""),
                "published_datasource_name": field.get("published_datasource_name", ""),
                "published_datasource_project_path": field.get("published_datasource_project_path", ""),
                "usage_count": field.get("usage_count", "0"),
                "table_kind": table_kind,
                "table_name": table_name,
                "schema": schema,
                "database_name": database,
                "connection_type": connection_type,
                "table_full_name": table_full,
            }
        if field_column.get("column_name"):
            columns_by_key[key].add(field_column["column_name"])
    rows_written = 0
    with out_path.open("w", newline="", encoding="utf-8") as out_file:
        writer = csv.DictWriter(out_file, fieldnames=UPSTREAM_DEDUPED_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for key, row in grouped_rows.items():
            column_names = sorted(columns_by_key[key])
            row["upstream_column_count"] = len(column_names)
            row["upstream_column_names"] = "; ".join(column_names)
            writer.writerow(row)
            rows_written += 1
    return rows_written


def write_downstream(
    out_path: Path,
    field_columns_rows: list[dict],
    fields_lookup: dict[str, dict],
    field_usage: dict[str, dict],
) -> int:
    rows_written = 0
    with out_path.open("w", newline="", encoding="utf-8") as out_file:
        writer = csv.DictWriter(out_file, fieldnames=DOWNSTREAM_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for field_column in field_columns_rows:
            field = fields_lookup.get(field_column.get("field_id", ""))
            if not field:
                continue
            usage = field_usage.get(field["field_id"], {"sheets": set(), "dashboards": set()})
            sheets_sorted = sorted(usage["sheets"])
            dashboards_sorted = sorted(usage["dashboards"])
            writer.writerow({
                "site_name": field_column.get("site_name") or field.get("site_name") or "",
                "extracted_at": field_column.get("extracted_at") or "",
                "connection_type": field_column.get("connection_type", ""),
                "database_name": field_column.get("database_name", ""),
                "schema": field_column.get("schema", ""),
                "table_name": field_column.get("table_name", ""),
                "table_full_name": field_column.get("table_full_name", ""),
                "table_kind": field_column.get("table_kind", ""),
                "upstream_column_name": field_column.get("column_name", ""),
                "field_id": field.get("field_id", ""),
                "field_name": field.get("field_name", ""),
                "field_type": field.get("field_type", ""),
                "containing_workbook_luid": field.get("containing_workbook_luid", ""),
                "containing_workbook_name": field.get("containing_workbook_name", ""),
                "containing_workbook_project_path": field.get("containing_workbook_project_path", ""),
                "published_datasource_luid": field.get("published_datasource_luid", ""),
                "published_datasource_name": field.get("published_datasource_name", ""),
                "published_datasource_project_path": field.get("published_datasource_project_path", ""),
                "usage_count": field.get("usage_count", "0"),
                "sheets_using_field": "; ".join(sheets_sorted),
                "sheet_count": len(sheets_sorted),
                "dashboards_using_field": "; ".join(dashboards_sorted),
                "dashboard_count": len(dashboards_sorted),
            })
            rows_written += 1
    return rows_written


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--fields", type=Path,
                        help="Path to tableau_fields_*.csv (default: freshest in output/).")
    parser.add_argument("--field-columns", type=Path,
                        help="Path to tableau_field_columns_*.csv (default: freshest in output/).")
    parser.add_argument("--sheet-fields", type=Path,
                        help="Path to tableau_sheet_fields_*.csv (default: freshest in output/).")
    parser.add_argument("--sheets", type=Path,
                        help="Path to tableau_sheets_*.csv (default: freshest in output/).")
    args = parser.parse_args()

    fields_path = args.fields or _pick_freshest("tableau_fields_")
    fc_path = args.field_columns or _pick_freshest("tableau_field_columns_")
    sf_path = args.sheet_fields or _pick_freshest("tableau_sheet_fields_")
    s_path = args.sheets or _pick_freshest("tableau_sheets_")

    missing = []
    for label, path in [
        ("tableau_fields_*.csv", fields_path),
        ("tableau_field_columns_*.csv", fc_path),
    ]:
        if not path or not path.exists():
            missing.append(label)
    if missing:
        print(f"error: required CSV(s) not found in output/: {missing}", file=sys.stderr)
        print("Run fields_inventory first to produce them.", file=sys.stderr)
        return 2

    print(f"fields:        {fields_path.name}", flush=True)
    print(f"field_columns: {fc_path.name}", flush=True)
    print(f"sheet_fields:  {sf_path.name if sf_path and sf_path.exists() else '(missing - sheet/dashboard columns will be empty)'}", flush=True)
    print(f"sheets:        {s_path.name if s_path and s_path.exists() else '(missing - dashboard columns will be empty)'}", flush=True)

    fields_rows = _load_csv(fields_path)
    fc_rows = _load_csv(fc_path)
    sf_rows = _load_csv(sf_path) if sf_path and sf_path.exists() else []
    s_rows = _load_csv(s_path) if s_path and s_path.exists() else []
    print(f"loaded: {len(fields_rows):,} fields · {len(fc_rows):,} field_columns · "
          f"{len(sf_rows):,} sheet_fields · {len(s_rows):,} sheets", flush=True)

    fields_lookup = build_fields_lookup(fields_rows)
    sheet_to_dashboards = build_sheet_to_dashboards(s_rows)
    field_usage = build_field_to_sheet_usage(sf_rows, sheet_to_dashboards)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    OUTPUT_DIR.mkdir(exist_ok=True)

    # Derive site label from the first row of any input CSV (all rows are from
    # the same site, set by the source tools).
    site = (fields_rows[0].get("site_name") if fields_rows else "") or "site"

    upstream_path = OUTPUT_DIR / f"{site}_upstream_fields_verbose_{stamp}.csv"
    n_up = write_upstream(upstream_path, fc_rows, fields_lookup)
    print(f"wrote {n_up:,} rows -> {upstream_path.name}", flush=True)

    # Deduped upstream view: one row per (field_id, table_full_name) with
    # the participating upstream columns semicolon-joined. Collapses cases
    # where one calc field references several columns of the same source
    # table into a single row.
    upstream_deduped_path = OUTPUT_DIR / f"{site}_upstream_fields_deduped_{stamp}.csv"
    n_up_d = write_upstream_deduped(upstream_deduped_path, fc_rows, fields_lookup)
    print(f"wrote {n_up_d:,} deduped rows -> {upstream_deduped_path.name}", flush=True)

    downstream_path = OUTPUT_DIR / f"{site}_downstream_tables_verbose_{stamp}.csv"
    n_down = write_downstream(downstream_path, fc_rows, fields_lookup, field_usage)
    print(f"wrote {n_down:,} rows -> {downstream_path.name}", flush=True)

    return 0


if __name__ == "__main__":
    sys.exit(main())
