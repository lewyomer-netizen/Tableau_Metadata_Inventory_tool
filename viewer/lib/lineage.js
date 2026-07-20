// Lineage tab — pluggable graph builders, one per CSV "domain" (workbook
// lineage, field lineage, table → dashboards, connection inventory, etc.).
//
// On data load, detectGraphMode() picks the best builder based on the loaded
// CSV's columns. The user can override via the Mode dropdown in the
// lineage controls.

import { state } from "./state.js";
import { escapeHtml } from "./utils.js";

// ----- Node styling palette (extended; each mode picks the types it needs) -

// Hex values intentionally duplicated from styles.css — Cytoscape's style
// parser doesn't resolve CSS variables.
const NODE_STYLES = {
  // Workbook-lineage palette (the original)
  workbook:     { color: "#2563eb", shape: "round-rectangle" },
  embedded_ds:  { color: "#38bdf8", shape: "ellipse" },
  published_ds: { color: "#16a34a", shape: "ellipse" },
  csql:         { color: "#f59e0b", shape: "diamond" },
  table:        { color: "#ef4444", shape: "round-rectangle" },
  // Extended palette for new modes
  field:        { color: "#8b5cf6", shape: "round-rectangle" },
  sheet:        { color: "#06b6d4", shape: "round-rectangle" },
  dashboard:    { color: "#0ea5e9", shape: "round-rectangle" },
  connection:   { color: "#6B4FBB", shape: "round-rectangle" },
  database:     { color: "#84cc16", shape: "round-rectangle" },
};

// Pretty labels per node type — appear in the start-type dropdown.
const TYPE_LABELS = {
  workbook: "Workbook", embedded_ds: "Embedded DS", published_ds: "Published DS",
  csql: "Custom SQL", table: "Table",
  field: "Field", sheet: "Sheet", dashboard: "Dashboard",
  connection: "Connection", database: "Database",
};

// ============================================================================
// Mode detection — picks a graph builder by inspecting CSV columns + filename
// ============================================================================

export const GRAPH_MODES = [
  { key: "auto", label: "Auto-detect" },
  { key: "workbook_lineage", label: "Workbook lineage (DS → table)" },
  { key: "field_lineage", label: "Field lineage (field → table)" },
  { key: "table_downstream", label: "Table → consumers (sheet/dashboard)" },
  { key: "connection_inventory", label: "Connection inventory" },
];

export function detectGraphMode(columns, sourceName = "") {
  const cols = new Set(columns || []);
  // Order matters — most specific first.
  if (cols.has("downstream_kind") && cols.has("table_name") && cols.has("downstream_name")) {
    return "table_downstream";
  }
  if (cols.has("field_id") && cols.has("table_name") && (cols.has("upstream_column_name") || cols.has("upstream_column_names"))) {
    return "field_lineage";
  }
  if (sourceName.includes("_downstream_connection-") ||
      (cols.has("connection_type") && cols.has("database_name") && cols.has("table_name") && !cols.has("workbook_luid") && !cols.has("field_id"))) {
    return "connection_inventory";
  }
  if (cols.has("workbook_luid") &&
      (cols.has("embedded_datasource_id") || cols.has("published_datasource_luid") || cols.has("custom_sql_table_id"))) {
    return "workbook_lineage";
  }
  return null;  // graph not supported for this CSV
}

// ============================================================================
// Graph builders — each returns { nodes, edges, adj, revAdj, byType }
// ============================================================================

function _emptyGraph() {
  return { nodes: [], edges: [], adj: new Map(), revAdj: new Map(), byType: {} };
}

function _finalize(nodesMap, edgesMap) {
  const adj = new Map();
  const revAdj = new Map();
  for (const { data: e } of edgesMap.values()) {
    if (!adj.has(e.source)) adj.set(e.source, []);
    adj.get(e.source).push(e.target);
    if (!revAdj.has(e.target)) revAdj.set(e.target, []);
    revAdj.get(e.target).push(e.source);
  }
  const byType = {};
  for (const { data: n } of nodesMap.values()) {
    if (!byType[n.type]) byType[n.type] = [];
    byType[n.type].push(n);
  }
  for (const arr of Object.values(byType)) {
    arr.sort((a, b) => {
      const ka = ((a.project || "") + " / " + (a.label || "")).toLowerCase();
      const kb = ((b.project || "") + " / " + (b.label || "")).toLowerCase();
      return ka < kb ? -1 : ka > kb ? 1 : 0;
    });
  }
  return {
    nodes: Array.from(nodesMap.values()),
    edges: Array.from(edgesMap.values()),
    adj, revAdj, byType,
  };
}

function _addNode(nodesMap, id, label, type, extra = {}) {
  if (!id) return;
  if (!nodesMap.has(id)) nodesMap.set(id, { data: Object.assign({ id, label, type }, extra) });
}
function _addEdge(edgesMap, src, dst, kind) {
  if (!src || !dst) return;
  const k = src + "->" + dst;
  if (!edgesMap.has(k)) edgesMap.set(k, { data: { id: k, source: src, target: dst, kind } });
}

// ----- Workbook lineage (original) ------------------------------------------
function _buildWorkbookLineage(rows) {
  const nodes = new Map();
  const edges = new Map();
  for (const r of rows) {
    let wbId = null, dsId = null, csqlId = null, tblId = null;

    if (r.workbook_luid) {
      wbId = "wb_" + r.workbook_luid;
      _addNode(nodes, wbId, r.workbook_name || "(workbook)", "workbook", {
        project: r.workbook_project_path || "",
      });
    }
    if (r.embedded_datasource_id) {
      dsId = "eds_" + r.embedded_datasource_id;
      _addNode(nodes, dsId, r.embedded_datasource_name || "(embedded ds)", "embedded_ds");
      _addEdge(edges, wbId, dsId, "has");
    } else if (r.published_datasource_luid) {
      dsId = "pds_" + r.published_datasource_luid;
      _addNode(nodes, dsId, r.published_datasource_name || "(published ds)", "published_ds", {
        project: r.published_datasource_project_path || "",
      });
      _addEdge(edges, wbId, dsId, "uses");
    }
    if ((r.is_custom_sql || "").toString().toLowerCase() === "true" && r.custom_sql_table_id) {
      csqlId = "csql_" + r.custom_sql_table_id;
      _addNode(nodes, csqlId, r.custom_sql_table_name || "Custom SQL", "csql");
      _addEdge(edges, dsId, csqlId, "queries");
    }
    if (r.table_name) {
      const tKey = `${(r.database_name || "_").toLowerCase()}.${(r.schema || "_").toLowerCase()}.${r.table_name.toLowerCase()}`;
      tblId = "tbl_" + tKey;
      const label = [r.database_name, r.schema, r.table_name].filter(Boolean).join(".");
      _addNode(nodes, tblId, label, "table", {
        connection_type: r.connection_type || "",
        lineage_source: r.lineage_source || "",
      });
      if (csqlId) _addEdge(edges, csqlId, tblId, "reads");
      else _addEdge(edges, dsId || wbId, tblId, "reads");
    }
  }
  return _finalize(nodes, edges);
}

// ----- Field lineage (field → upstream column/table) ------------------------
function _buildFieldLineage(rows) {
  const nodes = new Map();
  const edges = new Map();
  for (const r of rows) {
    if (!r.field_id || !r.field_name) continue;
    const fldId = "fld_" + r.field_id;
    _addNode(nodes, fldId, r.field_name, "field", {
      project: r.containing_workbook_project_path || r.published_datasource_project_path || "",
      field_type: r.field_type || "",
    });
    // Container (workbook or PDS) — show as an upstream of the field.
    if (r.published_datasource_luid) {
      const pdsId = "pds_" + r.published_datasource_luid;
      _addNode(nodes, pdsId, r.published_datasource_name || "(PDS)", "published_ds", {
        project: r.published_datasource_project_path || "",
      });
      _addEdge(edges, pdsId, fldId, "defines");
    } else if (r.containing_workbook_luid) {
      const wbId = "wb_" + r.containing_workbook_luid;
      _addNode(nodes, wbId, r.containing_workbook_name || "(workbook)", "workbook", {
        project: r.containing_workbook_project_path || "",
      });
      _addEdge(edges, wbId, fldId, "defines");
    }
    if (r.table_name) {
      const tKey = `${(r.database_name || "_").toLowerCase()}.${(r.schema || "_").toLowerCase()}.${r.table_name.toLowerCase()}`;
      const tblId = "tbl_" + tKey;
      const label = r.table_full_name || [r.database_name, r.schema, r.table_name].filter(Boolean).join(".");
      _addNode(nodes, tblId, label, "table", { connection_type: r.connection_type || "" });
      _addEdge(edges, fldId, tblId, "reads");
    }
  }
  return _finalize(nodes, edges);
}

// ----- Table → downstream consumers (table_dashboards CSV) ------------------
function _buildTableDownstream(rows) {
  const nodes = new Map();
  const edges = new Map();
  for (const r of rows) {
    if (!r.table_name) continue;
    const tKey = `${(r.database_name || "_").toLowerCase()}.${(r.schema || "_").toLowerCase()}.${r.table_name.toLowerCase()}`;
    const tblId = "tbl_" + tKey;
    const label = r.table_full_name || [r.database_name, r.schema, r.table_name].filter(Boolean).join(".");
    _addNode(nodes, tblId, label, "table", { connection_type: r.connection_type || "" });

    const wbName = r.containing_workbook_name || r.workbook_name;
    const wbLuid = r.containing_workbook_luid || r.workbook_luid;
    let wbId = null;
    if (wbName || wbLuid) {
      wbId = "wb_" + (wbLuid || wbName);
      _addNode(nodes, wbId, wbName || "(workbook)", "workbook", {
        project: r.containing_workbook_project_path || "",
      });
      _addEdge(edges, tblId, wbId, "feeds");
    }
    if (r.downstream_kind === "sheet" && r.downstream_name) {
      const sId = "sh_" + (wbLuid || "") + ":" + r.downstream_name;
      _addNode(nodes, sId, r.downstream_name, "sheet");
      if (wbId) _addEdge(edges, wbId, sId, "contains");
    } else if (r.downstream_kind === "dashboard" && r.downstream_name) {
      const dId = "dsh_" + (wbLuid || "") + ":" + r.downstream_name;
      _addNode(nodes, dId, r.downstream_name, "dashboard");
      if (wbId) _addEdge(edges, wbId, dId, "contains");
    }
    // downstream_kind=workbook is already handled by the workbook node above.
  }
  return _finalize(nodes, edges);
}

// ----- Connection inventory (connection_inventory_api edges_verbose) --------
function _buildConnectionInventory(rows) {
  const nodes = new Map();
  const edges = new Map();
  for (const r of rows) {
    const conn = (r.connection_type || "").toLowerCase();
    if (!conn) continue;
    const connId = "conn_" + conn;
    _addNode(nodes, connId, conn, "connection");

    let dbId = null;
    if (r.database_name) {
      dbId = "db_" + conn + ":" + r.database_name.toLowerCase();
      _addNode(nodes, dbId, r.database_name, "database");
      _addEdge(edges, connId, dbId, "hosts");
    }
    let tblId = null;
    if (r.table_name) {
      const tKey = `${(r.database_name || "_").toLowerCase()}.${(r.schema || "_").toLowerCase()}.${r.table_name.toLowerCase()}`;
      tblId = "tbl_" + tKey;
      const label = r.table_full_name || [r.database_name, r.schema, r.table_name].filter(Boolean).join(".");
      _addNode(nodes, tblId, label, "table");
      _addEdge(edges, dbId || connId, tblId, "contains");
    }
    if (r.workbook_luid || r.workbook_name) {
      const wbId = "wb_" + (r.workbook_luid || r.workbook_name);
      _addNode(nodes, wbId, r.workbook_name || "(workbook)", "workbook", {
        project: r.workbook_project_path || "",
      });
      _addEdge(edges, tblId || dbId || connId, wbId, "feeds");
    }
    if (r.datasource_luid) {
      const dsId = (r.datasource_kind === "published" ? "pds_" : "eds_") + r.datasource_luid;
      const dsType = r.datasource_kind === "published" ? "published_ds" : "embedded_ds";
      _addNode(nodes, dsId, r.datasource_name || "(datasource)", dsType, {
        project: r.datasource_project_path || "",
      });
      _addEdge(edges, tblId || dbId || connId, dsId, "powers");
    }
  }
  return _finalize(nodes, edges);
}

const GRAPH_BUILDERS = {
  workbook_lineage: _buildWorkbookLineage,
  field_lineage: _buildFieldLineage,
  table_downstream: _buildTableDownstream,
  connection_inventory: _buildConnectionInventory,
};

// ============================================================================
// Public entry points
// ============================================================================

let graphData = _emptyGraph();
let currentMode = null;

export function buildGraph() {
  // Auto-detect from columns; the UI's mode-override is read by the lineage
  // controls binding (in main.js) which calls setGraphMode() before re-render.
  const selectEl = document.getElementById("graph-mode");
  const sel = selectEl ? selectEl.value : "auto";
  const csvName = document.getElementById("file-name").textContent || "";
  const detected = detectGraphMode(state.columns, csvName);
  const mode = (sel === "auto" || !sel) ? detected : sel;
  currentMode = mode;
  const builder = mode ? GRAPH_BUILDERS[mode] : null;
  if (!builder) {
    graphData = _emptyGraph();
    return graphData;
  }
  graphData = builder(state.rawRows);
  return graphData;
}

export function getCurrentMode() { return currentMode; }

// Cycle-safe BFS. forward edges = upstream, reverse edges = downstream.
function traverse(rootId, direction, depth) {
  const keep = new Set([rootId]);
  if (depth <= 0) return keep;
  const queue = [[rootId, 0]];
  while (queue.length) {
    const [cur, d] = queue.shift();
    if (d >= depth) continue;
    const neighbors = [];
    if (direction === "upstream" || direction === "neighborhood") {
      neighbors.push(...(graphData.adj.get(cur) || []));
    }
    if (direction === "downstream" || direction === "neighborhood") {
      neighbors.push(...(graphData.revAdj.get(cur) || []));
    }
    for (const n of neighbors) {
      if (!keep.has(n)) { keep.add(n); queue.push([n, d + 1]); }
    }
  }
  return keep;
}

export function renderCy() {
  // No graph for this CSV — show the empty-state message instead of Cytoscape.
  const cyEl = document.getElementById("cy");
  const emptyEl = document.getElementById("lineage-empty");
  if (!graphData || graphData.nodes.length === 0) {
    if (state.cy) { state.cy.destroy(); state.cy = null; }
    if (cyEl) cyEl.style.display = "none";
    if (emptyEl) {
      emptyEl.style.display = "";
      emptyEl.innerHTML = _emptyStateHtml();
    }
    return;
  }
  if (cyEl) cyEl.style.display = "";
  if (emptyEl) emptyEl.style.display = "none";

  const rootId = document.getElementById("start-node").value;
  const direction = document.getElementById("direction").value;
  const depthRaw = parseInt(document.getElementById("depth").value, 10);
  const depth = Number.isFinite(depthRaw) && depthRaw > 0 ? depthRaw : 5;

  let elements;
  if (rootId && rootId !== "__all__" && graphData.adj && graphData.revAdj) {
    const keep = traverse(rootId, direction, depth);
    const nodesF = graphData.nodes.filter((n) => keep.has(n.data.id));
    const edgesF = graphData.edges.filter((e) => keep.has(e.data.source) && keep.has(e.data.target));
    elements = nodesF.concat(edgesF);
  } else {
    elements = graphData.nodes.concat(graphData.edges);
  }

  if (state.cy) state.cy.destroy();
  state.cy = cytoscape({
    container: cyEl,
    elements,
    style: [
      {
        selector: "node",
        style: {
          "label": "data(label)",
          "text-wrap": "wrap",
          "text-max-width": 240,
          "font-size": 16,
          "font-weight": 500,
          "text-valign": "center",
          "text-halign": "center",
          "background-color": (ele) => (NODE_STYLES[ele.data("type")] || {}).color || "#9ca3af",
          "shape": (ele) => (NODE_STYLES[ele.data("type")] || {}).shape || "ellipse",
          "color": "white",
          "text-outline-width": 2,
          "text-outline-color": "#1f2937",
          "padding": 14,
          "width": "label",
          "height": "label",
        },
      },
      {
        selector: "edge",
        style: {
          "curve-style": "bezier",
          "target-arrow-shape": "triangle",
          "target-arrow-fill": "filled",
          "arrow-scale": 0.9,
          "width": 1,
          "line-color": "#d1d5db",
          "target-arrow-color": "#d1d5db",
          "label": "data(kind)",
          "font-size": 10,
          "color": "#9ca3af",
          "text-rotation": "autorotate",
          "text-margin-y": -7,
        },
      },
      {
        selector: 'node[lineage_source = "xml_fallback"]',
        style: { "border-color": "#fbbf24", "border-width": 3 },
      },
    ],
    layout: {
      name: document.getElementById("layout-select").value,
      directed: true,
      spacingFactor: 0.6,
      padding: 24,
      nodeDimensionsIncludeLabels: true,
      avoidOverlap: true,
      animate: false,
    },
  });

  state.cy.on("tap", "node", (evt) => {
    console.log("Node:", evt.target.data());
  });
}

function _emptyStateHtml() {
  const csvName = document.getElementById("file-name").textContent || "(no CSV loaded)";
  return `
    <div style="padding:60px 40px; text-align:center;">
      <div style="font-size:48px; margin-bottom:12px; opacity:0.4;">⊘</div>
      <h3 style="margin:0 0 8px; color: var(--muted-strong);">No graph for this CSV</h3>
      <p style="color: var(--muted); font-size:13px; max-width:560px; margin:0 auto;">
        <code>${escapeHtml(csvName)}</code> doesn't match any of the supported graph shapes.
        Try one of:
      </p>
      <ul style="display:inline-block; text-align:left; font-size:12px; color: var(--muted); margin-top:12px;">
        <li><b>Workbook lineage</b> — oldSite_upstream_workbooks_verbose / tableau_inventory_targeted</li>
        <li><b>Field lineage</b> — oldSite_upstream_fields_*, oldSite_downstream_tables_*</li>
        <li><b>Table → consumers</b> — oldSite_downstream_table-*</li>
        <li><b>Connection inventory</b> — oldSite_downstream_connection-*_edges_verbose_*</li>
      </ul>
    </div>`;
}

// Returns the dynamic options for the start-node selector — adapts to whatever
// node types the current mode produced.
export function startNodeOptions() {
  return Object.entries(graphData.byType || {}).map(([type, nodes]) => ({
    key: type,
    label: TYPE_LABELS[type] || type,
    nodes,
  }));
}

export function populateNodeSelect() {
  const sel = document.getElementById("start-node");
  const typeSelect = document.getElementById("start-type");
  if (!graphData || graphData.nodes.length === 0) {
    sel.innerHTML = "";
    return;
  }
  // Rebuild the start-type dropdown based on the current mode's node types.
  // Preserves the user's previous selection if it's still present.
  const prevType = typeSelect.value;
  const types = Object.keys(graphData.byType || {});
  typeSelect.innerHTML = types.map((t) =>
    `<option value="${escapeHtml(t)}">${escapeHtml(TYPE_LABELS[t] || t)}</option>`
  ).join("");
  if (types.includes(prevType)) typeSelect.value = prevType;
  const type = typeSelect.value;

  const search = document.getElementById("node-search").value.toLowerCase();
  let items = graphData.byType[type] || [];
  if (search) {
    items = items.filter((n) => {
      const hay = ((n.project || "") + " / " + (n.label || "")).toLowerCase();
      return hay.includes(search);
    });
  }
  const capped = items.slice(0, 5000);
  sel.innerHTML = capped.map((n) => {
    const display = (n.project ? escapeHtml(n.project) + " / " : "") + escapeHtml(n.label || n.id);
    return `<option value="${escapeHtml(n.id)}">${display}</option>`;
  }).join("") + (items.length > capped.length
    ? `<option disabled>… ${items.length - capped.length} more (refine the filter)</option>`
    : "");
}
