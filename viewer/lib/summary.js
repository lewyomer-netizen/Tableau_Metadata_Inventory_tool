// Summary tab — per-project / per-workbook / per-PDS / per-database / per-
// table aggregations. Rebuilds from state.rawRows on tab activation.

import { state } from "./state.js";

const summaryTables = {};  // containerId -> Tabulator instance

// Column-name normalization helpers. The canonical inventory CSV uses
// `workbook_*` columns, but the newer CSVs (fields, parameters, table_
// dashboards, downstream_tables, etc.) name the same fact differently —
// `containing_workbook_*`, `asset_*` (with asset_kind=workbook), etc.
// Without this normalization the summary counts workbooks as 0 on any CSV
// that doesn't use the canonical shape.
function _workbookId(r) {
  return r.workbook_luid ||
         r.containing_workbook_luid ||
         (r.asset_kind === "workbook" ? r.asset_luid : "") ||
         "";
}
function _workbookName(r) {
  return r.workbook_name ||
         r.containing_workbook_name ||
         (r.asset_kind === "workbook" ? r.asset_name : "") ||
         "";
}
function _workbookProject(r) {
  return r.workbook_project_path ||
         r.containing_workbook_project_path ||
         (r.asset_kind === "workbook" ? r.asset_project_path : "") ||
         "";
}
function _projectFallback(r) {
  return _workbookProject(r) ||
         r.published_datasource_project_path ||
         r.asset_project_path ||
         "(no project)";
}

function _renderSummaryTable(containerId, columns, data) {
  const container = document.getElementById(containerId);
  const card = container ? container.closest(".summary-card") : null;
  // Hide the whole card when there's nothing to show — keeps the Summary
  // tab from being full of zero-row tables on CSVs that don't have e.g.
  // a "per published-datasource" notion.
  if (!data || data.length === 0) {
    if (card) card.style.display = "none";
    if (summaryTables[containerId]) {
      summaryTables[containerId].destroy();
      delete summaryTables[containerId];
    }
    return;
  }
  if (card) card.style.display = "";
  if (summaryTables[containerId]) summaryTables[containerId].destroy();
  summaryTables[containerId] = new Tabulator(`#${containerId}`, {
    data,
    columns,
    layout: "fitDataStretch",
    pagination: false,
    placeholder: "(no rows match)",
    height: 320,
    columnDefaults: { headerSort: true, resizable: true },
  });
}

export function buildSummaryTab() {
  if (!state.rawRows.length) return;

  // Aggregate once; each section is a different slice of the same maps.
  // dist counters use Sets so duplicates within rawRows don't double-count.
  const perProject = new Map();   // path -> {workbooks: Set, datasources: Set, tables: Set}
  const perWorkbook = new Map();  // luid -> {name, project, embedded: Set, published: Set, csqls: Set, tables: Set}
  const perPds = new Map();       // luid -> {name, project, consumingWbs: Set, tables: Set}
  const perDb = new Map();        // db|conn -> {db, conn, datasources: Set, tables: Set, workbooks: Set}
  const perTable = new Map();     // tbl_key -> {full, consumingWbs: Set, consumingDses: Set}

  const tableKey = (r) => `${(r.database_name || "").toLowerCase()}.${(r.schema || "").toLowerCase()}.${(r.table_name || "").toLowerCase()}`;
  const tableFull = (r) => [r.database_name, r.schema, r.table_name].filter(Boolean).join(".");

  for (const r of state.rawRows) {
    const wbLuid = _workbookId(r);
    const wbName = _workbookName(r);
    const project = _projectFallback(r);
    const edsId = r.embedded_datasource_id;
    const pdsLuid = r.published_datasource_luid;
    const csqlId = r.custom_sql_table_id;
    const tKey = r.table_name ? tableKey(r) : null;
    const tFull = r.table_name ? tableFull(r) : null;

    if (!perProject.has(project)) perProject.set(project, { workbooks: new Set(), datasources: new Set(), tables: new Set() });
    const p = perProject.get(project);
    if (wbLuid) p.workbooks.add(wbLuid);
    if (edsId) p.datasources.add("e:" + edsId);
    if (pdsLuid) p.datasources.add("p:" + pdsLuid);
    if (tKey) p.tables.add(tKey);

    if (wbLuid) {
      if (!perWorkbook.has(wbLuid)) {
        perWorkbook.set(wbLuid, {
          name: wbName, project: _workbookProject(r),
          embedded: new Set(), published: new Set(), csqls: new Set(), tables: new Set(),
        });
      }
      const w = perWorkbook.get(wbLuid);
      if (edsId) w.embedded.add(edsId);
      if (pdsLuid) w.published.add(pdsLuid);
      if (csqlId && r.is_custom_sql && r.is_custom_sql.toLowerCase() === "true") w.csqls.add(csqlId);
      if (tKey) w.tables.add(tKey);
    }

    if (pdsLuid) {
      if (!perPds.has(pdsLuid)) {
        perPds.set(pdsLuid, {
          name: r.published_datasource_name,
          project: r.published_datasource_project_path,
          consumingWbs: new Set(), tables: new Set(),
        });
      }
      const pdsRec = perPds.get(pdsLuid);
      if (wbLuid) pdsRec.consumingWbs.add(wbLuid);
      if (tKey) pdsRec.tables.add(tKey);
    }

    if (r.database_name || r.connection_type) {
      const dbk = `${r.connection_type || ""}|${r.database_name || ""}`;
      if (!perDb.has(dbk)) {
        perDb.set(dbk, {
          conn: r.connection_type, db: r.database_name,
          datasources: new Set(), tables: new Set(), workbooks: new Set(),
        });
      }
      const d = perDb.get(dbk);
      if (edsId) d.datasources.add("e:" + edsId);
      if (pdsLuid) d.datasources.add("p:" + pdsLuid);
      if (tKey) d.tables.add(tKey);
      if (wbLuid) d.workbooks.add(wbLuid);
    }

    if (tKey) {
      if (!perTable.has(tKey)) {
        perTable.set(tKey, { full: tFull, consumingWbs: new Set(), consumingDses: new Set() });
      }
      const t = perTable.get(tKey);
      if (wbLuid) t.consumingWbs.add(wbLuid);
      if (edsId) t.consumingDses.add("e:" + edsId);
      if (pdsLuid) t.consumingDses.add("p:" + pdsLuid);
    }
  }

  _renderSummaryTable("summary-projects", [
    { title: "Project path", field: "project", widthGrow: 3, headerFilter: "input" },
    { title: "Workbooks",    field: "workbooks", sorter: "number", hozAlign: "right" },
    { title: "Datasources",  field: "datasources", sorter: "number", hozAlign: "right" },
    { title: "Tables",       field: "tables", sorter: "number", hozAlign: "right" },
  ], Array.from(perProject, ([project, v]) => ({
    project, workbooks: v.workbooks.size, datasources: v.datasources.size, tables: v.tables.size,
  })).sort((a, b) => b.workbooks - a.workbooks));

  _renderSummaryTable("summary-workbooks", [
    { title: "Workbook",      field: "name", widthGrow: 3, headerFilter: "input" },
    { title: "Project",       field: "project", widthGrow: 2, headerFilter: "input" },
    { title: "Embedded DSes", field: "embedded", sorter: "number", hozAlign: "right" },
    { title: "Used PDSes",    field: "published", sorter: "number", hozAlign: "right" },
    { title: "Custom SQL",    field: "csqls", sorter: "number", hozAlign: "right" },
    { title: "Tables",        field: "tables", sorter: "number", hozAlign: "right" },
  ], Array.from(perWorkbook.values()).map((w) => ({
    name: w.name, project: w.project,
    embedded: w.embedded.size, published: w.published.size, csqls: w.csqls.size, tables: w.tables.size,
  })).sort((a, b) => b.tables - a.tables));

  _renderSummaryTable("summary-pdses", [
    { title: "Published DS", field: "name", widthGrow: 3, headerFilter: "input" },
    { title: "Project",      field: "project", widthGrow: 2, headerFilter: "input" },
    { title: "Consumers",    field: "consumers", sorter: "number", hozAlign: "right" },
    { title: "Tables",       field: "tables", sorter: "number", hozAlign: "right" },
  ], Array.from(perPds.values()).filter((v) => v.name).map((v) => ({
    name: v.name, project: v.project,
    consumers: v.consumingWbs.size, tables: v.tables.size,
  })).sort((a, b) => b.consumers - a.consumers));

  _renderSummaryTable("summary-databases", [
    { title: "Connection",  field: "conn", widthGrow: 1, headerFilter: "input" },
    { title: "Database",    field: "db", widthGrow: 2, headerFilter: "input" },
    { title: "Datasources", field: "datasources", sorter: "number", hozAlign: "right" },
    { title: "Tables",      field: "tables", sorter: "number", hozAlign: "right" },
    { title: "Workbooks",   field: "workbooks", sorter: "number", hozAlign: "right" },
  ], Array.from(perDb.values()).map((d) => ({
    conn: d.conn, db: d.db, datasources: d.datasources.size, tables: d.tables.size, workbooks: d.workbooks.size,
  })).sort((a, b) => b.tables - a.tables));

  _renderSummaryTable("summary-tables", [
    { title: "Table",       field: "full", widthGrow: 4, headerFilter: "input" },
    { title: "Workbooks",   field: "wbCount", sorter: "number", hozAlign: "right" },
    { title: "Datasources", field: "dsCount", sorter: "number", hozAlign: "right" },
  ], Array.from(perTable.values()).map((t) => ({
    full: t.full, wbCount: t.consumingWbs.size, dsCount: t.consumingDses.size,
  })).sort((a, b) => b.wbCount - a.wbCount));

  // If every card got hidden, the Summary tab would look broken. Show a
  // helpful empty-state so the user knows the loaded CSV just doesn't have
  // anything the canonical summary cards know how to aggregate.
  const emptyEl = document.getElementById("summary-empty");
  if (emptyEl) {
    const anyVisible = ["summary-projects", "summary-workbooks", "summary-pdses",
                        "summary-databases", "summary-tables"]
      .some((id) => {
        const card = document.getElementById(id);
        return card && card.closest(".summary-card") &&
               card.closest(".summary-card").style.display !== "none";
      });
    if (!anyVisible) {
      const csvName = document.getElementById("file-name").textContent || "(no CSV loaded)";
      emptyEl.style.display = "";
      emptyEl.innerHTML = `
        <div style="font-size:42px; opacity:0.4; margin-bottom:10px;">∅</div>
        <h3 style="margin:0 0 6px;">Summary doesn't apply to this CSV</h3>
        <p style="font-size:12px; color:var(--muted); margin:0;">
          <code>${csvName}</code> doesn't expose the columns the canonical
          summary cards (per project / workbook / PDS / database / table) read.
          Use the Table tab's header filters or the Lineage tab for this view.
        </p>`;
    } else {
      emptyEl.style.display = "none";
    }
  }
}

// Header stats strip — shown above all tabs, computed from rawRows.
export function renderStats() {
  const stats = document.getElementById("stats");
  const totals = {
    rows: state.rawRows.length,
    workbooks: new Set(),
    pdses: new Set(),
    csqls: new Set(),
    tables: new Set(),
  };
  for (const r of state.rawRows) {
    const wb = _workbookId(r);
    if (wb) totals.workbooks.add(wb);
    if (r.published_datasource_luid) totals.pdses.add(r.published_datasource_luid);
    if (r.custom_sql_table_id) totals.csqls.add(r.custom_sql_table_id);
    if (r.table_name) totals.tables.add(
      `${(r.database_name || "").toLowerCase()}.${(r.schema || "").toLowerCase()}.${r.table_name.toLowerCase()}`
    );
  }
  stats.innerHTML = `
    <span><b>${totals.rows}</b> rows</span>
    <span><b>${totals.workbooks.size}</b> workbooks</span>
    <span><b>${totals.pdses.size}</b> published DSes</span>
    <span><b>${totals.csqls.size}</b> custom SQL</span>
    <span><b>${totals.tables.size}</b> unique tables</span>
  `;
}
