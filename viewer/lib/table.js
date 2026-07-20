// Table tab — Tabulator setup, columns picker, row-exclusion filter,
// CSV download. Everything that lives under the Table view.

import { state } from "./state.js";
import { escapeHtml } from "./utils.js";

export const GROUP_MODES = {
  "none": [],
  "project_wb": ["workbook_project_path", "workbook_name"],
  "project_wb_ds": ["workbook_project_path", "workbook_name", "datasource_type"],
  "project_wb_conn": ["workbook_project_path", "workbook_name", "connection_type"],
  "conn_db": ["connection_type", "database_name", "schema"],
  "table": ["table_full_name"],
};

export const HIDDEN_BY_DEFAULT = new Set([
  "extracted_at", "matched_input_link", "raw_table_attr",
  "custom_sql_query", "parse_error",
  "workbook_owner_email", "published_datasource_owner_email",
  "embedded_datasource_id", "table_id", "database_id",
  "workbook_luid", "published_datasource_luid", "custom_sql_table_id",
]);

export const ESSENTIAL_COLS = new Set([
  "site_name",
  "workbook_name", "workbook_project_path",
  "datasource_type",
  "embedded_datasource_name", "embedded_datasource_has_extracts",
  "embedded_datasource_extract_last_update",
  "published_datasource_name", "published_datasource_project_path",
  "published_datasource_has_extracts", "published_datasource_extract_last_update",
  "is_custom_sql", "custom_sql_table_name", "parse_status",
  "connection_type", "database_name", "schema", "table_name", "table_full_name",
  "lineage_source",
]);

export const COLUMN_GROUPS = [
  { name: "Site / input mapping", match: (c) => c === "site_name" || c.startsWith("matched_input") || c === "extracted_at" || c === "lineage_source" },
  { name: "Workbook", match: (c) => c.startsWith("workbook_") },
  { name: "Datasource (embedded)", match: (c) => c.startsWith("embedded_datasource_") || c === "datasource_type" || c === "is_embedded" },
  { name: "Datasource (published)", match: (c) => c.startsWith("published_datasource_") },
  { name: "Custom SQL", match: (c) => c.startsWith("custom_sql_") || c === "is_custom_sql" || c.startsWith("parse_") },
  { name: "Table / database", match: (c) => c.startsWith("table_") || c === "schema" || c.startsWith("database_") || c === "connection_type" },
  { name: "Other", match: () => true },
];

export function buildTable() {
  const TEXT_FILTER_COLS = new Set([
    "custom_sql_query", "parse_error", "raw_table_attr", "matched_input_link",
    "workbook_luid", "published_datasource_luid",
    "custom_sql_table_id", "embedded_datasource_id", "table_id", "database_id",
  ]);
  const isTimestampCol = (c) => /(_at|_time|_update|_refresh)$/i.test(c);
  const TIMESTAMP_HINT = "YYYY or YYYY-MM or YYYY-MM-DD";

  const cols = state.columns.map((c) => {
    const isText = TEXT_FILTER_COLS.has(c);
    const isTs = isTimestampCol(c);
    const useList = !isText && !isTs;
    let params;
    if (useList) {
      params = {
        valuesLookup: "active",
        sort: "asc",
        autocomplete: true,
        listOnEmpty: true,
        clearable: true,
        placeholder: "any",
        freetext: true,
      };
    } else if (isTs) {
      params = { placeholder: TIMESTAMP_HINT };
    } else {
      params = {};
    }
    return {
      title: c,
      field: c,
      headerFilter: useList ? "list" : "input",
      headerFilterParams: params,
      headerFilterFunc: "like",
      headerFilterLiveFilter: !useList,
      visible: !HIDDEN_BY_DEFAULT.has(c),
      minWidth: 80,
      maxWidth: 360,
      tooltip: true,
      sorter: "string",
      headerMenu: columnHeaderMenu,
    };
  });

  const initialMode = document.getElementById("group-by").value;
  if (state.dataTable) state.dataTable.destroy();
  state.dataTable = new Tabulator("#data-table", {
    data: state.rawRows,
    columns: cols,
    height: "calc(100vh - 200px)",
    layout: "fitDataStretch",
    pagination: false,
    virtualDom: true,
    placeholder: "No matching rows",
    movableColumns: true,
    columnDefaults: { resizable: true, headerSort: true },
    groupBy: GROUP_MODES[initialMode],
    groupStartOpen: false,
    selectableRange: true,
    selectableRangeColumns: true,
    selectableRangeRows: true,
    selectableRangeClearCells: true,
    clipboard: "copy",
    clipboardCopyConfig: { columnHeaders: true, columnGroups: false, columnCalcs: false, rowGroups: false },
    clipboardCopyRowRange: "range",
    groupHeader: function (value, count, data) {
      const v = (value === "" || value === null || value === undefined)
        ? "<em style='color:#9ca3af'>(empty)</em>"
        : escapeHtml(String(value));
      const wb = new Set(), emb = new Set(), pds = new Set(), tbl = new Set();
      for (const r of data) {
        if (r.workbook_luid) wb.add(r.workbook_luid);
        if (r.embedded_datasource_id) emb.add(r.embedded_datasource_id);
        if (r.published_datasource_luid) pds.add(r.published_datasource_luid);
        if (r.table_name) tbl.add(`${(r.database_name || "").toLowerCase()}.${(r.schema || "").toLowerCase()}.${r.table_name.toLowerCase()}`);
      }
      const totalDs = emb.size + pds.size;
      const parts = [`${count} row${count === 1 ? "" : "s"}`];
      if (wb.size) parts.push(`${wb.size} workbook${wb.size === 1 ? "" : "s"}`);
      if (totalDs) {
        // Split embedded vs PDS so users can spot 'embedded duplicates of an
        // existing PDS' candidates (a workbook with both kinds is likely a
        // candidate for moving the embedded DS over to the PDS).
        let dsLabel = `${totalDs} datasource${totalDs === 1 ? "" : "s"}`;
        if (emb.size && pds.size) {
          dsLabel += ` <span style='color:#b45309'>(${emb.size} emb · ${pds.size} PDS)</span>`;
        } else if (emb.size) {
          dsLabel += ` <span style='color:#9ca3af'>(all embedded)</span>`;
        } else if (pds.size) {
          dsLabel += ` <span style='color:#9ca3af'>(all PDS)</span>`;
        }
        parts.push(dsLabel);
      }
      if (tbl.size) parts.push(`${tbl.size} table${tbl.size === 1 ? "" : "s"}`);
      return `${v} <span style='color:#6b7280;font-weight:400;'>· ${parts.join(" · ")}</span>`;
    },
    dataFiltered: (filters, rows) => {
      const msg = `<b>${rows.length.toLocaleString()}</b> / ${state.rawRows.length.toLocaleString()} rows after filter`;
      const inline = document.getElementById("row-count");
      if (inline) inline.innerHTML = msg;
      const footer = document.getElementById("footer-row-count");
      if (footer) footer.innerHTML = msg;
    },
  });
}

function columnHeaderMenu() {
  return state.columns.map((c) => ({
    label: () => {
      const col = state.dataTable && state.dataTable.getColumn(c);
      const visible = col && col.isVisible();
      return (visible ? "✓ " : "  ") + c;
    },
    action: () => {
      const target = state.dataTable.getColumn(c);
      if (target.isVisible()) target.hide(); else target.show();
    },
  }));
}

// ----- Row-exclusion filter (Exclude ▾ popover) -----

const STANDARD_PRESET = ["sandbox", "WIP", "archive", "_archive", "draft",
                         "internal", "monitoring", "test", "demo", "deprecated"];

function loadExclusions() {
  try {
    const raw = localStorage.getItem("viewer.exclusions");
    if (!raw) return { patterns: [], scope: "auto" };
    const v = JSON.parse(raw);
    return {
      patterns: Array.isArray(v.patterns) ? v.patterns : [],
      scope: v.scope || "auto",
      cols: Array.isArray(v.cols) ? v.cols : null,
    };
  } catch (e) { return { patterns: [], scope: "auto" }; }
}
function saveExclusions(s) {
  localStorage.setItem("viewer.exclusions", JSON.stringify(s));
}

function exclusionTargetCols(s) {
  if (s.scope === "custom" && s.cols) return s.cols;
  if (s.scope === "all") return state.columns.slice();
  return state.columns.filter((c) => /path/i.test(c));
}

function compilePatterns(patterns) {
  return patterns
    .map((p) => p.trim())
    .filter(Boolean)
    .map((p) => {
      const re = p.match(/^\/(.+)\/([gimsuy]*)$/);
      try {
        return re ? new RegExp(re[1], re[2] || "i")
                  : new RegExp(p.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "i");
      } catch (e) { return null; }
    })
    .filter(Boolean);
}

function rowMatchesExclusion(row, regexes, targetCols) {
  for (const c of targetCols) {
    const v = row[c];
    if (v == null) continue;
    const s = String(v);
    for (const r of regexes) {
      if (r.test(s)) return true;
    }
  }
  return false;
}

let _exclusionFn = null;
export function applyExclusions() {
  if (!state.dataTable) return;
  if (_exclusionFn) {
    try { state.dataTable.removeFilter(_exclusionFn); } catch (e) {}
    _exclusionFn = null;
  }
  const s = loadExclusions();
  const regexes = compilePatterns(s.patterns);
  if (regexes.length === 0) {
    updateExcludeBadge(0);
    return;
  }
  const targetCols = exclusionTargetCols(s);
  _exclusionFn = (data) => !rowMatchesExclusion(data, regexes, targetCols);
  state.dataTable.addFilter(_exclusionFn);
  const totalRows = state.rawRows.length;
  const visibleRows = state.dataTable.getDataCount("active");
  updateExcludeBadge(totalRows - visibleRows);
}

function updateExcludeBadge(hiddenCount) {
  const excludeBtn = document.getElementById("exclude-btn");
  if (!excludeBtn) return;
  const s = loadExclusions();
  excludeBtn.textContent = s.patterns.length === 0
    ? "Exclude ▾"
    : `Exclude (${s.patterns.length}) ▾`;
  excludeBtn.title = hiddenCount > 0
    ? `${hiddenCount} rows currently hidden by exclusion patterns`
    : "Hide rows whose values match these patterns (sandbox / WIP / archive paths, etc.)";
}

// Called by quick-questions Q9 (one-click sandbox preset). Exported so the
// run module can trigger it without depending on the popover DOM.
export function applyStandardSandboxExclusion() {
  saveExclusions({ patterns: STANDARD_PRESET, scope: "auto", cols: [] });
  applyExclusions();
}

// Set a custom exclusion programmatically (used by quick-question Q8).
export function setExclusionState(patterns, scope, cols) {
  saveExclusions({ patterns, scope, cols: cols || [] });
  applyExclusions();
}

// ----- Group sort: order top-level groups by an aggregated count -----
// Reads the current "Sort groups by" dropdown and the active "Group by"
// mode, computes the aggregate per top-level group, and tells Tabulator
// the new order via setGroupValues. Subsequent levels keep their default
// alphabetical sort.
export function applyGroupSort() {
  if (!state.dataTable) return;
  const sortSel = document.getElementById("group-sort");
  const groupSel = document.getElementById("group-by");
  if (!sortSel || !groupSel) return;
  const metric = sortSel.value;
  const groupMode = GROUP_MODES[groupSel.value] || [];
  if (groupMode.length === 0) return;  // not grouped
  if (metric === "name") {
    // Reset by clearing the explicit values list — Tabulator falls back to
    // its built-in alphabetical sort.
    try { state.dataTable.setGroupValues([]); } catch (e) {}
    return;
  }
  const topCol = groupMode[0];
  // Per top-level group, aggregate distinct counts across all rows whose
  // top-level value matches.
  const agg = new Map();
  for (const r of state.rawRows) {
    const key = r[topCol] == null ? "" : String(r[topCol]);
    if (!agg.has(key)) {
      agg.set(key, { rows: 0, wb: new Set(), emb: new Set(), pds: new Set(), tbl: new Set() });
    }
    const a = agg.get(key);
    a.rows++;
    if (r.workbook_luid) a.wb.add(r.workbook_luid);
    if (r.embedded_datasource_id) a.emb.add(r.embedded_datasource_id);
    if (r.published_datasource_luid) a.pds.add(r.published_datasource_luid);
    if (r.table_name) {
      a.tbl.add(
        `${(r.database_name || "").toLowerCase()}.${(r.schema || "").toLowerCase()}.${r.table_name.toLowerCase()}`
      );
    }
  }
  const compute = {
    rows:        (a) => a.rows,
    workbooks:   (a) => a.wb.size,
    datasources: (a) => a.emb.size + a.pds.size,
    embedded:    (a) => a.emb.size,
    pds:         (a) => a.pds.size,
    tables:      (a) => a.tbl.size,
  }[metric];
  if (!compute) return;
  const sortedKeys = [...agg.keys()].sort(
    (a, b) => compute(agg.get(b)) - compute(agg.get(a))
  );
  try {
    // Pass a single-level array: top-level order is set, deeper levels
    // keep Tabulator's default ordering.
    state.dataTable.setGroupValues([sortedKeys]);
  } catch (e) {
    console.warn("setGroupValues failed:", e);
  }
}

// ----- Table toolbar bindings (Columns picker, Exclude popover, Download CSV)

export function bindTableControls() {
  document.getElementById("group-by").addEventListener("change", (e) => {
    if (!state.dataTable) return;
    state.dataTable.setGroupBy(GROUP_MODES[e.target.value]);
    // Re-apply the current group-sort against the new grouping columns.
    applyGroupSort();
  });
  document.getElementById("group-sort").addEventListener("change", applyGroupSort);
  document.getElementById("expand-all").addEventListener("click", () => {
    if (!state.dataTable) return;
    state.dataTable.getGroups().forEach(function expand(g) {
      g.show();
      (g.getSubGroups ? g.getSubGroups() : []).forEach(expand);
    });
  });
  document.getElementById("collapse-all").addEventListener("click", () => {
    if (!state.dataTable) return;
    state.dataTable.getGroups().forEach(function collapse(g) {
      (g.getSubGroups ? g.getSubGroups() : []).forEach(collapse);
      g.hide();
    });
  });

  // Columns picker
  const btn = document.getElementById("columns-btn");
  const pop = document.getElementById("columns-popover");

  function buildColumnsPopover() {
    if (!state.dataTable || state.columns.length === 0) {
      pop.innerHTML = "<em>Load a CSV first.</em>";
      return;
    }
    const groups = COLUMN_GROUPS.map((g) => ({ name: g.name, match: g.match, cols: [] }));
    for (const c of state.columns) {
      const g = groups.find((g) => g.match(c));
      if (g) g.cols.push(c);
    }
    let html = `<div class="preset-row">
      <button data-preset="essentials">Essentials</button>
      <button data-preset="all">All</button>
      <button data-preset="none">None</button>
      <button data-preset="reset">Reset</button>
    </div>`;
    for (const g of groups) {
      if (g.cols.length === 0) continue;
      html += `<h4>${g.name}</h4>`;
      for (const c of g.cols) {
        const col = state.dataTable.getColumn(c);
        const checked = col && col.isVisible() ? "checked" : "";
        html += `<label><input type="checkbox" data-col="${escapeHtml(c)}" ${checked}>${escapeHtml(c)}</label>`;
      }
    }
    pop.innerHTML = html;
    pop.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
      cb.addEventListener("change", () => {
        const col = state.dataTable.getColumn(cb.dataset.col);
        if (!col) return;
        if (cb.checked) col.show(); else col.hide();
      });
    });
    pop.querySelectorAll("[data-preset]").forEach((b) => {
      b.addEventListener("click", () => applyPreset(b.dataset.preset));
    });
  }

  function applyPreset(name) {
    if (!state.dataTable) return;
    state.columns.forEach((c) => {
      const col = state.dataTable.getColumn(c);
      if (!col) return;
      if (name === "essentials") {
        if (ESSENTIAL_COLS.has(c)) col.show(); else col.hide();
      } else if (name === "all") {
        col.show();
      } else if (name === "none") {
        col.hide();
      } else if (name === "reset") {
        if (HIDDEN_BY_DEFAULT.has(c)) col.hide(); else col.show();
      }
    });
    buildColumnsPopover();
  }

  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    if (pop.classList.contains("hidden")) {
      buildColumnsPopover();
      pop.classList.remove("hidden");
      const r = btn.getBoundingClientRect();
      pop.style.top = (r.bottom + window.scrollY + 4) + "px";
      pop.style.left = (r.left + window.scrollX) + "px";
    } else {
      pop.classList.add("hidden");
    }
  });

  document.addEventListener("click", (e) => {
    if (pop.classList.contains("hidden")) return;
    if (e.target === btn || pop.contains(e.target)) return;
    pop.classList.add("hidden");
  });

  // Exclude popover
  const excludeBtn = document.getElementById("exclude-btn");
  const excludePop = document.getElementById("exclude-popover");

  function buildExcludePopover() {
    if (state.columns.length === 0) {
      excludePop.innerHTML = "<em>Load a CSV first.</em>";
      return;
    }
    const s = loadExclusions();
    const patternsText = s.patterns.join("\n");
    const isAuto = s.scope === "auto" || !s.scope;
    const isAll = s.scope === "all";
    const isCustom = s.scope === "custom";
    let html = `
      <div style="font-size:11px; color:var(--muted); margin-bottom:6px;">
        One pattern per line — case-insensitive substring match.
        Wrap in <code>/…/</code> for regex (e.g. <code>/^Archive\\b/</code>).
      </div>
      <textarea id="exclude-patterns" rows="6"
        style="width:100%; box-sizing:border-box; font-family:monospace; font-size:12px; padding:4px;"
        placeholder="sandbox&#10;WIP&#10;archive&#10;internal">${escapeHtml(patternsText)}</textarea>
      <div class="preset-row" style="margin-top:6px;">
        <button data-preset="standard" title="Adds: ${STANDARD_PRESET.join(", ")}">+ Standard</button>
        <button data-preset="clear">Clear</button>
      </div>
      <div style="margin-top:8px; font-weight:600; font-size:12px;">Apply to columns:</div>
      <label><input type="radio" name="exclude-scope" value="auto" ${isAuto ? "checked" : ""}> Any column with "path" in its name</label>
      <label><input type="radio" name="exclude-scope" value="all" ${isAll ? "checked" : ""}> All columns</label>
      <label><input type="radio" name="exclude-scope" value="custom" ${isCustom ? "checked" : ""}> Specific columns…</label>
      <div id="exclude-custom-cols" style="margin-left:18px; max-height:160px; overflow-y:auto; ${isCustom ? "" : "display:none;"}">
    `;
    const customSet = new Set(s.cols || []);
    for (const c of state.columns) {
      const checked = customSet.has(c) ? "checked" : "";
      html += `<label style="font-size:11px;"><input type="checkbox" data-col="${escapeHtml(c)}" ${checked}>${escapeHtml(c)}</label>`;
    }
    html += `</div>
      <div style="margin-top:10px; display:flex; gap:6px;">
        <button id="exclude-apply" style="background:var(--accent); color:white; border:none; padding:4px 12px; border-radius:3px; cursor:pointer;">Apply</button>
        <button id="exclude-disable" style="background:white; border:1px solid var(--border); padding:4px 12px; border-radius:3px; cursor:pointer;">Turn off</button>
      </div>`;
    excludePop.innerHTML = html;

    excludePop.querySelectorAll("[data-preset]").forEach((b) => {
      b.addEventListener("click", () => {
        const ta = document.getElementById("exclude-patterns");
        if (b.dataset.preset === "clear") {
          ta.value = "";
        } else if (b.dataset.preset === "standard") {
          const existing = new Set(ta.value.split("\n").map((x) => x.trim()).filter(Boolean));
          STANDARD_PRESET.forEach((p) => existing.add(p));
          ta.value = Array.from(existing).join("\n");
        }
      });
    });
    excludePop.querySelectorAll('input[name="exclude-scope"]').forEach((r) => {
      r.addEventListener("change", () => {
        document.getElementById("exclude-custom-cols").style.display =
          r.value === "custom" && r.checked ? "" : "none";
      });
    });
    document.getElementById("exclude-apply").addEventListener("click", () => {
      const ta = document.getElementById("exclude-patterns");
      const patterns = ta.value.split("\n").map((s) => s.trim()).filter(Boolean);
      const scopeEl = excludePop.querySelector('input[name="exclude-scope"]:checked');
      const scope = scopeEl ? scopeEl.value : "auto";
      const cols = Array.from(excludePop.querySelectorAll("#exclude-custom-cols input:checked"))
        .map((c) => c.dataset.col);
      saveExclusions({ patterns, scope, cols });
      applyExclusions();
      excludePop.classList.add("hidden");
    });
    document.getElementById("exclude-disable").addEventListener("click", () => {
      saveExclusions({ patterns: [], scope: "auto", cols: [] });
      applyExclusions();
      excludePop.classList.add("hidden");
    });
  }

  excludeBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    if (excludePop.classList.contains("hidden")) {
      buildExcludePopover();
      excludePop.classList.remove("hidden");
      const r = excludeBtn.getBoundingClientRect();
      excludePop.style.top = (r.bottom + window.scrollY + 4) + "px";
      excludePop.style.left = (r.left + window.scrollX) + "px";
      excludePop.style.minWidth = "320px";
    } else {
      excludePop.classList.add("hidden");
    }
  });

  document.addEventListener("click", (e) => {
    if (excludePop.classList.contains("hidden")) return;
    if (e.target === excludeBtn || excludePop.contains(e.target)) return;
    excludePop.classList.add("hidden");
  });

  // Download CSV
  const dlBtn = document.getElementById("download-csv");
  const dlPop = document.getElementById("download-popover");
  const dcPop = document.getElementById("download-custom-popover");

  function doCsvDownload(scope, selectedCols) {
    if (!state.dataTable) return;
    const stamp = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
    const filename = `tableau_metadata_${scope}_${stamp}.csv`;
    const params = { delimiter: ",", bom: false };

    if (scope === "all" || scope === "custom") {
      const targetVisible = scope === "all"
        ? new Set(state.columns)
        : new Set(selectedCols || []);
      const prevState = new Map();
      state.columns.forEach((c) => {
        const col = state.dataTable.getColumn(c);
        if (!col) return;
        prevState.set(c, col.isVisible());
        const shouldBe = targetVisible.has(c);
        if (shouldBe && !col.isVisible()) col.show();
        else if (!shouldBe && col.isVisible()) col.hide();
      });
      state.dataTable.download("csv", filename, params, "active");
      setTimeout(() => {
        state.columns.forEach((c) => {
          const col = state.dataTable.getColumn(c);
          if (!col) return;
          const want = prevState.get(c);
          if (want && !col.isVisible()) col.show();
          else if (!want && col.isVisible()) col.hide();
        });
      }, 100);
    } else {
      state.dataTable.download("csv", filename, params, "active");
    }
  }

  function buildDownloadCustomPopover() {
    if (!state.dataTable || state.columns.length === 0) {
      dcPop.innerHTML = "<em>Load a CSV first.</em>";
      return;
    }
    const groups = COLUMN_GROUPS.map((g) => ({ name: g.name, match: g.match, cols: [] }));
    for (const c of state.columns) {
      const g = groups.find((g) => g.match(c));
      if (g) g.cols.push(c);
    }
    let html = `<div style="font-size:11px;color:var(--muted);margin-bottom:6px;">Pick columns to include in the download.</div>
      <div class="preset-row">
        <button data-preset="visible-now">Match current view</button>
        <button data-preset="all">All</button>
        <button data-preset="none">None</button>
        <button data-preset="essentials">Essentials</button>
      </div>`;
    for (const g of groups) {
      if (g.cols.length === 0) continue;
      html += `<h4>${g.name}</h4>`;
      for (const c of g.cols) {
        const col = state.dataTable.getColumn(c);
        const checked = col && col.isVisible() ? "checked" : "";
        html += `<label><input type="checkbox" data-col="${escapeHtml(c)}" ${checked}>${escapeHtml(c)}</label>`;
      }
    }
    html += `<div style="margin-top:10px;padding-top:8px;border-top:1px solid var(--border);display:flex;gap:6px;align-items:center;">
      <button id="dl-custom-go" style="padding:5px 12px;background:var(--accent);color:white;border:none;border-radius:3px;cursor:pointer;font-size:12px;">Download selected</button>
      <span id="dl-custom-count" style="font-size:11px;color:var(--muted);"></span>
    </div>`;
    dcPop.innerHTML = html;

    const countEl = dcPop.querySelector("#dl-custom-count");
    function updateCount() {
      const n = dcPop.querySelectorAll('input[type="checkbox"]:checked').length;
      countEl.textContent = `${n} of ${state.columns.length} columns selected`;
    }
    dcPop.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
      cb.addEventListener("change", updateCount);
    });
    updateCount();

    dcPop.querySelectorAll("[data-preset]").forEach((b) => {
      b.addEventListener("click", () => {
        const preset = b.dataset.preset;
        dcPop.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
          const c = cb.dataset.col;
          if (preset === "all") cb.checked = true;
          else if (preset === "none") cb.checked = false;
          else if (preset === "essentials") cb.checked = ESSENTIAL_COLS.has(c);
          else if (preset === "visible-now") {
            const col = state.dataTable.getColumn(c);
            cb.checked = !!(col && col.isVisible());
          }
        });
        updateCount();
      });
    });

    dcPop.querySelector("#dl-custom-go").addEventListener("click", () => {
      const selected = Array.from(dcPop.querySelectorAll('input[type="checkbox"]:checked'))
        .map((cb) => cb.dataset.col);
      if (selected.length === 0) { alert("Pick at least one column."); return; }
      doCsvDownload("custom", selected);
      dcPop.classList.add("hidden");
    });
  }

  dlBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    if (dlPop.classList.contains("hidden")) {
      pop.classList.add("hidden");
      dcPop.classList.add("hidden");
      dlPop.classList.remove("hidden");
      const r = dlBtn.getBoundingClientRect();
      dlPop.style.top = (r.bottom + window.scrollY + 4) + "px";
      dlPop.style.left = (r.left + window.scrollX) + "px";
    } else {
      dlPop.classList.add("hidden");
    }
  });

  dlPop.querySelectorAll("[data-scope]").forEach((b) => {
    b.addEventListener("click", () => {
      const scope = b.dataset.scope;
      dlPop.classList.add("hidden");
      if (scope === "custom") {
        buildDownloadCustomPopover();
        dcPop.classList.remove("hidden");
        const r = dlBtn.getBoundingClientRect();
        dcPop.style.top = (r.bottom + window.scrollY + 4) + "px";
        dcPop.style.left = (r.left + window.scrollX) + "px";
      } else {
        doCsvDownload(scope);
      }
    });
  });

  document.addEventListener("click", (e) => {
    if (!dlPop.classList.contains("hidden")) {
      if (e.target !== dlBtn && !dlPop.contains(e.target)) dlPop.classList.add("hidden");
    }
    if (!dcPop.classList.contains("hidden")) {
      if (!dcPop.contains(e.target) && e.target !== dlBtn) dcPop.classList.add("hidden");
    }
  });
}
