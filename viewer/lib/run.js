// Run tab — everything that lives under the Run view:
//   * Quick-questions cards (12 question-routed shortcuts)
//   * The advanced "Start a new run" form (tool dropdown + args)
//   * Job lifecycle: start, poll, finish
//   * Recent runs panel
//   * Auto-load + variant-pair prompt + post-run file-suggestion modal
//
// Imports state from state.js, HTTP from api.js, CSV loading + Table-tab
// activation from loader.js + a caller-provided onDataLoaded callback.

import { state, runState, SERVER_MODE } from "./state.js";
import { apiFetch, findFreshestMatching } from "./api.js";
import { escapeHtml, humanDuration, flashToast } from "./utils.js";
import { loadCsvByName } from "./loader.js";
import { applyExclusions, applyStandardSandboxExclusion, setExclusionState } from "./table.js";

// Site pre-selected in every site dropdown (cards + advanced launcher) when
// present in the site list. Falls back to the first site if absent.
const DEFAULT_SITE = "OMERLE";

// onDataLoaded is wired by main.js at startup so we don't have a circular
// import. Used by loadCsvByName + autoLoadResult.
let _onDataLoaded = null;
export function setDataLoadedHandler(fn) { _onDataLoaded = fn; }
const _dataLoaded = () => { if (_onDataLoaded) _onDataLoaded(); };

// ----------------------------------------------------------------------------
// Quick-question data (12 cards)
// ----------------------------------------------------------------------------

const QUICK_QUESTIONS = [
  {
    id: "q1", title: "What touches this connection?", emoji: "🔌",
    description: "Tables, datasources, and workbooks downstream of a connection.",
    eta: "~5-30 sec (API call)",
    kind: "tool", tool: "connection_inventory_api",
    fields: [
      { name: "site", label: "Site", type: "site", required: true },
      { name: "connection", label: "Connection", placeholder: "athena, redshift, snowflake, bigquery, mysql", required: true },
    ],
  },
  {
    id: "q2", title: "What depends on this table?", emoji: "📊",
    description: "Workbooks, sheets, and dashboards downstream of one specific table. Optional db/schema/connection to disambiguate replicated tables.",
    eta: "~2-5 sec (API call)",
    kind: "tool", tool: "table_dashboards",
    fields: [
      { name: "site", label: "Site", type: "site", required: true },
      { name: "table", label: "Table name", placeholder: "fct_orders", required: true },
      { name: "schema", label: "Schema (optional — disambiguate)", placeholder: "analytics" },
      { name: "database", label: "Database (optional — disambiguate)", placeholder: "dwh" },
      { name: "connection_type", label: "Connection (optional — same table in redshift vs snowflake)", placeholder: "redshift" },
    ],
  },
  {
    id: "q3", title: "Which calc fields read from this table?", emoji: "🧮",
    description: "Filter the downstream_tables CSV by table name to see every dependent calc field.",
    eta: "instant (CSV filter)",
    kind: "filter", csv_prefixes: ["_downstream_tables_verbose_"],
    refresh_tool: "field_lineage",
    fields: [{ name: "table_name", label: "Table name", placeholder: "fct_orders", required: true }],
    filter: (form) => [{ field: "table_name", type: "like", value: form.table_name }],
  },
  {
    id: "q4", title: "What tables does this workbook touch?", emoji: "📚",
    description: "Filter the upstream-workbooks CSV by workbook name or LUID.",
    eta: "instant (CSV filter)",
    kind: "filter", csv_prefixes: ["_upstream_workbooks_verbose_", "tableau_inventory_targeted_"],
    refresh_tool: "inventory",
    fields: [{ name: "workbook", label: "Workbook name or LUID", placeholder: "Sales Dashboard", required: true }],
    filter: (form) => [{ field: "workbook_name", type: "like", value: form.workbook }],
  },
  {
    id: "q5", title: "What parameters does this workbook define?", emoji: "🎚",
    description: "Filter the parameters CSV by workbook name. Shows parameter type, current value, allowed values, and usage counts.",
    eta: "instant (CSV filter)",
    kind: "filter", csv_prefixes: ["_inventory_parameters_deduped_", "tableau_parameters_"],
    refresh_tool: "parameters",
    fields: [{ name: "workbook", label: "Workbook name", placeholder: "Sales Dashboard", required: true }],
    filter: (form) => [{ field: "asset_name", type: "like", value: form.workbook }],
  },
  {
    id: "q6", title: "What tables does this calc field depend on?", emoji: "🔍",
    description: "Filter the upstream-fields CSV (deduped) by field name.",
    eta: "instant (CSV filter)",
    kind: "filter", csv_prefixes: ["_upstream_fields_deduped_", "tableau_field_upstream_"],
    refresh_tool: "field_lineage",
    fields: [{ name: "field_name", label: "Field name", placeholder: "Total Revenue", required: true }],
    filter: (form) => [{ field: "field_name", type: "like", value: form.field_name }],
  },
  {
    id: "q7", title: "What breaks if I drop this column?", emoji: "💥",
    description: "Filter the downstream_tables CSV by table + column to see affected fields, workbooks, dashboards.",
    eta: "instant (CSV filter)",
    kind: "filter", csv_prefixes: ["_downstream_tables_verbose_"],
    refresh_tool: "field_lineage",
    fields: [
      { name: "table_name", label: "Table name", placeholder: "fct_orders", required: true },
      { name: "column_name", label: "Column name", placeholder: "order_amount", required: true },
    ],
    filter: (form) => [
      { field: "table_name", type: "like", value: form.table_name },
      { field: "upstream_column_name", type: "like", value: form.column_name },
    ],
  },
  {
    id: "q8", title: "Find divergent copies of a field", emoji: "🪞",
    description: "Show every definition of a field across the site EXCLUDING its canonical source — surface non-canonical duplicates.",
    eta: "instant (CSV filter)",
    kind: "filter", csv_prefixes: ["_inventory_fields_verbose_", "tableau_fields_"],
    refresh_tool: "fields",
    fields: [
      { name: "field_name", label: "Field name", placeholder: "Total Revenue", required: true },
      { name: "exclude_pds", label: "Canonical PDS (exclude)", placeholder: "Certified Sales Model" },
    ],
    filter: (form) => [{ field: "field_name", type: "like", value: form.field_name }],
    onAfter: (form) => {
      if (!form.exclude_pds) return;
      setExclusionState([form.exclude_pds], "custom", ["published_datasource_name"]);
    },
  },
  {
    id: "q9", title: "Hide sandbox / WIP / archive paths", emoji: "🧹",
    description: "Toggles the row-exclusion filter with the Standard preset on the currently-loaded CSV.",
    eta: "instant",
    kind: "action",
    fields: [],
    onRun: () => {
      applyStandardSandboxExclusion();
      flashToast("Standard sandbox/WIP exclusions applied (toggle in Exclude ▾ to customize).");
    },
  },
  {
    id: "q10", title: "Workbooks owned outside the allowlist", emoji: "👥",
    description: "Filter the canonical inventory CSV to surface workbooks whose owner email isn't in the comma-separated allowlist.",
    eta: "instant (CSV filter)",
    kind: "filter", csv_prefixes: ["_upstream_workbooks_verbose_", "tableau_inventory_targeted_"],
    refresh_tool: "inventory",
    fields: [{ name: "allowed_domains", label: "Allowed email domains (comma-separated)", placeholder: "@omerle.com, @SiteB.com" }],
    onAfter: () => {
      flashToast("Loaded the inventory CSV. Use the workbook_owner_email header filter for the allowlist check.");
    },
  },
  {
    id: "q11", title: "Workbooks with unparseable Custom SQL", emoji: "🚧",
    description: "Filter workbook_xml CSV to find rows where sqlglot couldn't parse the CSQL.",
    eta: "instant (CSV filter)",
    kind: "filter", csv_prefixes: ["_upstream_workbooks-xml_verbose_", "workbook_xml_"],
    refresh_tool: "parse_workbook",
    fields: [],
    filter: () => [{ field: "kind", type: "=", value: "custom_sql_unparsed" }],
  },
  {
    id: "q12", title: "Diff: Metadata API vs. XML view", emoji: "📐",
    description: "Loads the workbook_xml CSV and surfaces rows present only in XML — these are the gaps the Metadata API didn't index.",
    eta: "instant (CSV filter)",
    kind: "filter", csv_prefixes: ["_upstream_workbooks-xml_verbose_", "workbook_xml_"],
    refresh_tool: "parse_workbook",
    fields: [],
    filter: () => [{ field: "kind", type: "in", value: "table,custom_sql_parsed,custom_sql_unparsed" }],
  },
  // ---- Cleanup on Aisle 6 🧹 ----
  {
    id: "q13", section: "cleanup", title: "Unused fields", emoji: "🧽",
    description: "Fields with usage_count = 0 — candidates to drop for shorter extracts and cleaner calc trees. Optionally scope to one workbook or PDS.",
    eta: "instant (CSV filter)",
    kind: "filter", csv_prefixes: ["_inventory_fields_verbose_", "tableau_fields_"],
    refresh_tool: "fields",
    fields: [
      { name: "workbook", label: "Workbook name (optional)", placeholder: "leave blank for sitewide" },
      { name: "pds", label: "Published DS (optional)", placeholder: "leave blank for embedded + PDS" },
    ],
    filter: (form) => {
      const f = [{ field: "is_used", type: "like", value: "False" }];
      if (form.workbook) f.push({ field: "containing_workbook_name", type: "like", value: form.workbook });
      if (form.pds) f.push({ field: "published_datasource_name", type: "like", value: form.pds });
      return f;
    },
  },
  {
    id: "q14", section: "cleanup", title: "Unused parameters", emoji: "🎛️",
    description: "Parameters with zero usage across calc fields, dashboards, filters, and parameter actions — safe to delete.",
    eta: "instant (CSV filter)",
    kind: "filter", csv_prefixes: ["_inventory_parameters_deduped_", "tableau_parameters_"],
    refresh_tool: "parameters",
    fields: [
      { name: "workbook", label: "Workbook (optional)", placeholder: "scope to one workbook" },
    ],
    filter: (form) => {
      const f = [];
      if (form.workbook) f.push({ field: "asset_name", type: "like", value: form.workbook });
      return f;
    },
    // Header filters can't AND four "= 0" conditions across columns when each
    // column's header-filter func is `like`, so the zero-usage check goes
    // through a custom row predicate.
    customFilter: () => (r) =>
      Number(r.usage_count_calc_fields || 0) === 0 &&
      Number(r.usage_count_dashboards || 0) === 0 &&
      Number(r.usage_count_filters || 0) === 0 &&
      Number(r.usage_count_parameter_actions || 0) === 0,
  },
  {
    id: "q15", section: "cleanup", title: "Hidden fields still referenced", emoji: "🚪",
    description: "Fields marked is_hidden=True that still appear in at least one sheet — incomplete cleanup attempts.",
    eta: "instant (CSV filter)",
    kind: "filter", csv_prefixes: ["_inventory_fields_verbose_", "tableau_fields_"],
    refresh_tool: "fields",
    fields: [],
    filter: () => [
      { field: "is_hidden", type: "like", value: "True" },
      { field: "is_used", type: "like", value: "True" },
    ],
  },
  {
    id: "q16", section: "cleanup", title: "Calcs only used in WIP / sandbox", emoji: "🏗️",
    description: "Calc fields whose every containing workbook lives under a WIP/sandbox/draft/archive folder — non-production exposure, probable cleanup wins.",
    eta: "instant (CSV filter + aggregate)",
    kind: "filter", csv_prefixes: ["_inventory_fields_verbose_", "tableau_fields_"],
    refresh_tool: "fields",
    fields: [
      { name: "patterns", label: "Folder patterns (comma-separated)", placeholder: "WIP, sandbox, draft, archive" },
    ],
    customFilter: (form, allRows) => {
      const patterns = (form.patterns || "WIP, sandbox, draft, archive")
        .split(",").map((s) => s.trim().toLowerCase()).filter(Boolean);
      if (patterns.length === 0) return () => false;
      // Pre-compute: per field_id, is it ONLY present in WIP-like folders?
      // The verbose fields CSV has one row per (field, asset context), so we
      // aggregate paths per field_id first.
      const wipByField = new Map();
      for (const row of (allRows || [])) {
        const fid = row.field_id;
        if (!fid) continue;
        const path = (row.containing_workbook_project_path || "").toLowerCase();
        const isWip = path !== "" && patterns.some((p) => path.includes(p));
        if (wipByField.has(fid)) {
          wipByField.set(fid, wipByField.get(fid) && isWip);
        } else {
          wipByField.set(fid, isWip);
        }
      }
      return (r) => {
        if (r.field_type !== "CalculatedField") return false;
        return wipByField.get(r.field_id) === true;
      };
    },
  },
  {
    id: "q17", section: "cleanup", title: "Stale workbooks (not updated lately)", emoji: "🕰️",
    description: "Workbooks whose workbook_updated_at is older than the threshold. Consider archiving / removing the ones nobody touches.",
    eta: "instant (CSV filter + date check)",
    kind: "filter", csv_prefixes: ["_upstream_workbooks_verbose_", "tableau_inventory_targeted_"],
    refresh_tool: "inventory",
    fields: [
      { name: "days", label: "Older than (days)", placeholder: "90", required: true },
    ],
    customFilter: (form) => {
      const days = parseInt(form.days, 10) || 90;
      const cutoffMs = Date.now() - days * 86400 * 1000;
      return (r) => {
        const ts = Date.parse(r.workbook_updated_at || "");
        return isFinite(ts) && ts < cutoffMs;
      };
    },
  },
];

const FILE_DESCRIPTIONS = {
  connection_inventory_api: [
    { match: ["_downstream_connection-", "_workbooks_deduped_"], title: "Workbooks (deduped)",
      desc: "One row per workbook with at least one upstream from this connection. Includes owner, project_path, tables list." },
    { match: ["_downstream_connection-", "_tables_deduped_"], title: "Tables",
      desc: "One row per database table on this connection. Includes workbook count + datasource count." },
    { match: ["_downstream_connection-", "_datasources_deduped_"], title: "Datasources",
      desc: "One row per (embedded or published) datasource referencing the connection. Includes tables list + workbook list." },
    { match: ["_downstream_connection-", "_edges_verbose_"], title: "Edges (verbose)",
      desc: "One row per (table × consumer) edge. Best for diff/audit; rest of the views are aggregations of this." },
  ],
  connection_inventory: [
    { match: ["_downstream_connection-", "_workbooks_deduped_"], title: "Workbooks (deduped)",
      desc: "Same shape as the API variant but sourced from the cached CSV corpus — includes XML-only chain inferences." },
    { match: ["_downstream_connection-", "_tables_deduped_"], title: "Tables", desc: "Per table." },
    { match: ["_downstream_connection-", "_datasources_deduped_"], title: "Datasources", desc: "Per datasource." },
    { match: ["_downstream_connection-", "_edges_verbose_"], title: "Edges (verbose)", desc: "All (table × consumer) edges." },
  ],
  table_dashboards: [
    { match: ["_downstream_table-"], title: "Downstream impact (verbose)",
      desc: "One row per downstream asset, with downstream_kind ∈ {workbook | sheet | dashboard}. Filter on downstream_kind=dashboard for the dashboards-only view." },
  ],
  inventory: [
    { match: ["_upstream_workbooks_verbose_"], title: "Workbook lineage (verbose)",
      desc: "One row per (workbook × datasource × table). Includes lineage_source = metadata_api or xml_fallback." },
    { match: ["_upstream_workbooks_deduped_"], title: "Workbook lineage (deduped)",
      desc: "One row per (workbook × table) with datasources semicolon-joined. Smaller; good for impact analysis." },
  ],
  parse_workbook: [
    { match: ["_upstream_workbooks-xml_verbose_"], title: "Workbook lineage from XML",
      desc: "One row per (workbook × table) parsed straight from the .twbx XML. Complementary to main.py canonical." },
    { match: ["_inventory_filters_verbose_"], title: "Filters (verbose)",
      desc: "One row per filter occurrence. Use sheet_name to find filters on a specific sheet." },
    { match: ["_inventory_filters_deduped_"], title: "Filters (deduped)",
      desc: "One row per distinct filter group. Use dashboard_name to find filters on a specific dashboard." },
  ],
  fields: [
    { match: ["_inventory_fields_verbose_"], title: "Fields (verbose)",
      desc: "One row per (field × asset context). Same field can appear many times if it lives in multiple embedded DSes." },
    { match: ["_inventory_fields_deduped_"], title: "Fields (deduped)",
      desc: "One row per field_id with containing-workbook list aggregated." },
    { match: ["_upstream_field-columns_verbose_"], title: "Field → upstream columns (raw edges)",
      desc: "Metadata API's upstreamColumns. Used internally by field_lineage joiner; rarely needed standalone." },
  ],
  sheets: [
    { match: ["_inventory_sheets_deduped_"], title: "Sheets + dashboards",
      desc: "One row per worksheet/dashboard with contained_in_dashboards + is_visible." },
    { match: ["_usage_sheet-fields_verbose_"], title: "Sheet × field usage",
      desc: "One row per (sheet, field). Filter by sheet_name to see which fields a sheet uses." },
  ],
  parameters: [
    { match: ["_inventory_parameters_deduped_"], title: "Parameters",
      desc: "One row per (asset, parameter). Includes type, current value, allowed values, default-from-field." },
    { match: ["_usage_parameters_verbose_"], title: "Parameter usage",
      desc: "One row per usage site (calc_field / dashboard_control / filter / parameter_action)." },
  ],
  field_lineage: [
    { match: ["_upstream_fields_verbose_"], title: "Field → upstream tables (verbose)",
      desc: "One row per (field, upstream column). Includes table_name, table_full_name, schema, database, connection_type." },
    { match: ["_upstream_fields_deduped_"], title: "Field → upstream tables (deduped)",
      desc: "One row per (field, table). Columns from the same table are semicolon-joined." },
    { match: ["_downstream_tables_verbose_"], title: "Table → downstream fields",
      desc: "One row per (column, field). Includes sheets_using_field and dashboards_using_field aggregated lists." },
  ],
};

const TOOL_OUTPUT_PREFIX = {
  inventory:       ["_upstream_workbooks_deduped_", "_upstream_workbooks_verbose_",
                    "tableau_inventory_targeted_", "tableau_inventory_"],
  downstream:      ["_downstream_table_", "downstream_"],
  sheets:          ["_inventory_sheets_", "tableau_sheets_"],
  fields:          ["_inventory_fields_deduped_", "_inventory_fields_verbose_", "tableau_fields_"],
  parameters:      ["_inventory_parameters_", "_usage_parameters_",
                    "tableau_parameters_", "tableau_parameter_usage_"],
  connection_inventory: [
    ["_downstream_connection-", "_workbooks_deduped_"],
    ["_downstream_connection-", "_tables_deduped_"],
    ["_downstream_connection-", "_datasources_deduped_"],
    ["_downstream_connection-", "_edges_verbose_"],
  ],
  connection_inventory_api: [
    ["_downstream_connection-", "_workbooks_deduped_"],
    ["_downstream_connection-", "_tables_deduped_"],
    ["_downstream_connection-", "_datasources_deduped_"],
    ["_downstream_connection-", "_edges_verbose_"],
  ],
  table_dashboards: ["_downstream_table-"],
  parse_workbook:  ["_inventory_filters_deduped_", "_inventory_filters_verbose_",
                    "_upstream_workbooks-xml_verbose_",
                    "tableau_filter_groups_", "tableau_filters_", "workbook_xml_"],
  field_lineage:   ["_upstream_fields_deduped_", "_downstream_tables_verbose_",
                    "_upstream_fields_verbose_",
                    "tableau_table_downstream_", "tableau_field_upstream_"],
};

const VARIANT_PAIRS = [
  { domain: "filters",   verbose: "_inventory_filters_verbose_",  deduped: "_inventory_filters_deduped_" },
  { domain: "fields",    verbose: "_inventory_fields_verbose_",   deduped: "_inventory_fields_deduped_" },
  { domain: "workbooks", verbose: "_upstream_workbooks_verbose_", deduped: "_upstream_workbooks_deduped_" },
  { domain: "fields-up", verbose: "_upstream_fields_verbose_",    deduped: "_upstream_fields_deduped_" },
  { domain: "filters",   verbose: "tableau_filters_",             deduped: "tableau_filter_groups_" },
];

// ----------------------------------------------------------------------------
// Init
// ----------------------------------------------------------------------------

// One-time wiring for the Stop buttons. Called from main.js at startup so the
// handlers exist even before the first run kicks off.
export function bindStopButtons() {
  const onClick = () => cancelCurrentJob();
  const banner = document.getElementById("job-banner-stop");
  if (banner) banner.addEventListener("click", onClick);
  const log = document.getElementById("run-stop-btn");
  if (log) log.addEventListener("click", onClick);
}

export async function initRunTab() {
  if (!SERVER_MODE) {
    document.getElementById("run-form").innerHTML =
      "<em>Open this page via the bundled server (python -m src.viewer_server) to use the Run tab.</em>";
    return;
  }
  if (runState.tools.length === 0) {
    const [tools, sites] = await Promise.all([
      apiFetch("/api/tools").then((r) => r.json()),
      apiFetch("/api/sites").then((r) => r.json()),
    ]);
    runState.tools = tools;
    runState.sites = sites.sites || [];
  }
  renderRunForm();
  renderQuickQuestions();
  await refreshHistory();
}

function findLastRunForTool(toolKey) {
  for (const h of runState.history) {
    if (h.tool === toolKey && h.ended_at && h.returncode === 0) return h;
  }
  return null;
}

// ----------------------------------------------------------------------------
// Quick-questions
// ----------------------------------------------------------------------------

// Source-chip label per question kind. The badge tells the user at a glance
// whether the answer comes from a live API call or a previously-cached CSV.
function _sourceChip(q) {
  if (q.kind === "tool")   return { txt: "Live API", cls: "qq-chip-live" };
  if (q.kind === "filter") return { txt: "Cached CSV", cls: "qq-chip-cached" };
  if (q.kind === "action") return { txt: "Local", cls: "qq-chip-local" };
  return { txt: q.kind, cls: "qq-chip-cached" };
}

// Build a freshness label from an mtime (epoch seconds). Returns
// { txt, stale } — stale is true when the data is older than 7 days, so the
// UI can amber-tint it.
function _freshnessLabel(mtimeSec) {
  if (!mtimeSec) return { txt: "no cached data", stale: true };
  const ageDays = (Date.now() / 1000 - mtimeSec) / 86400;
  const stale = ageDays > 7;
  let txt;
  if (ageDays < 1) txt = "fresh (today)";
  else if (ageDays < 2) txt = "1 day old";
  else if (ageDays < 30) txt = `${Math.floor(ageDays)} days old`;
  else txt = `${Math.floor(ageDays / 30)}+ months old`;
  return { txt, stale };
}

// Find the freshest output file matching any of the listed patterns.
// Returns the metadata object {name, size, mtime} or null.
function _freshestMatch(outputs, prefixes) {
  for (const pat of (prefixes || [])) {
    const m = outputs.find((f) =>
      Array.isArray(pat) ? pat.every((p) => f.name.includes(p)) : f.name.includes(pat));
    if (m) return m;
  }
  return null;
}

// Section definitions — the order here is the order in the UI.
const QUESTION_SECTIONS = [
  { key: "main",    title: "Quick questions",
    subtitle: "click a card to answer the question" },
  { key: "cleanup", title: "Cleanup on Aisle 6 🧹",
    subtitle: "hygiene queries — find what's safe to drop for tighter extracts and leaner workbooks" },
];

async function renderQuickQuestions() {
  const grid = document.getElementById("quick-questions-grid");
  if (!grid) return;
  if (!runState.sites || runState.sites.length === 0) {
    grid.innerHTML = "<em>Waiting for server…</em>";
    return;
  }
  // Fetch the current output/ listing once so each filter-kind card can show
  // a freshness indicator for its underlying CSV.
  let outputs = [];
  try {
    outputs = await apiFetch("/api/outputs").then((r) => r.json());
  } catch (e) { /* server probably down; render without freshness */ }

  // Render one card per question — captured here so we can group them by
  // section without duplicating the per-card markup.
  const cardHtml = (q) => {
    const chip = _sourceChip(q);
    let freshnessHtml = "";
    let toolDef = null;
    if (q.kind === "filter") {
      const match = _freshestMatch(outputs, q.csv_prefixes);
      if (match) {
        const f = _freshnessLabel(match.mtime);
        freshnessHtml = `<span class="qq-freshness ${f.stale ? "stale" : ""}" title="${escapeHtml(match.name)}">Data: ${f.txt}</span>`;
      } else {
        freshnessHtml = `<span class="qq-freshness stale">no cached data — refresh to populate</span>`;
      }
      if (q.refresh_tool) {
        toolDef = (runState.tools || []).find((t) => t.key === q.refresh_tool);
      }
    }
    const fields = (q.fields || []).map((f) => {
      const id = `qq-${q.id}-${f.name}`;
      if (f.type === "site") {
        return `<label style="display:block;font-size:11px;color:var(--muted);margin-top:4px;">${escapeHtml(f.label)}</label>
                <select id="${id}" style="width:100%;font-size:12px;padding:4px;border:1px solid var(--border-strong);border-radius:4px;">
                  ${runState.sites.map((s) => `<option value="${escapeHtml(s)}"${s === DEFAULT_SITE ? " selected" : ""}>${escapeHtml(s)}</option>`).join("")}
                </select>`;
      }
      return `<label style="display:block;font-size:11px;color:var(--muted);margin-top:4px;">${escapeHtml(f.label)}${f.required ? " *" : ""}</label>
              <input type="text" id="${id}" placeholder="${escapeHtml(f.placeholder || "")}"
                style="width:100%;font-size:12px;padding:4px;border:1px solid var(--border-strong);border-radius:4px;">`;
    }).join("");

    const refreshChk = (q.kind === "filter" && q.refresh_tool && toolDef)
      ? `<label class="qq-refresh-chk" title="Re-run ${escapeHtml(toolDef.label)} before answering">
           <input type="checkbox" id="qq-${q.id}-refresh">
           <span>Refresh data first ${toolDef.estimate_min ? `<em>(~${toolDef.estimate_min} min)</em>` : ""}</span>
         </label>`
      : "";

    return `
      <div class="qq-card">
        <div class="qq-card-top">
          <div class="qq-title">${q.emoji} ${escapeHtml(q.title)}</div>
          <span class="qq-source-chip ${chip.cls}">${chip.txt}</span>
        </div>
        <div class="qq-desc">${escapeHtml(q.description)}</div>
        ${freshnessHtml}
        ${fields}
        ${refreshChk}
        <div class="qq-bottom-row">
          <span class="qq-eta">${escapeHtml(q.eta)}</span>
          <button data-qid="${q.id}" class="qq-btn">Ask</button>
        </div>
      </div>`;
  };

  // Group cards by section. Sections with zero cards are dropped silently.
  const bySection = {};
  for (const q of QUICK_QUESTIONS) {
    const key = q.section || "main";
    if (!bySection[key]) bySection[key] = [];
    bySection[key].push(q);
  }
  const html = QUESTION_SECTIONS
    .filter((s) => (bySection[s.key] || []).length > 0)
    .map((s) => `
      <div class="qq-section ${s.key === "cleanup" ? "qq-section-cleanup" : ""}">
        <h4 class="qq-section-title">
          <span>${escapeHtml(s.title)}</span>
          <span class="qq-section-sub">${escapeHtml(s.subtitle)}</span>
        </h4>
        <div class="qq-grid">${bySection[s.key].map(cardHtml).join("")}</div>
      </div>`).join("");
  grid.innerHTML = html;
  grid.querySelectorAll(".qq-btn").forEach((btn) => {
    btn.onclick = () => handleQuestionRun(btn.dataset.qid);
  });
}

async function handleQuestionRun(qid) {
  const q = QUICK_QUESTIONS.find((x) => x.id === qid);
  if (!q) return;
  // Disable the Ask button briefly so a slow API roundtrip doesn't let the
  // user fire the same action multiple times.
  const askBtn = document.querySelector(`.qq-btn[data-qid="${q.id}"]`);
  if (askBtn) { askBtn.disabled = true; askBtn.dataset.origText = askBtn.textContent; askBtn.textContent = "Working…"; }
  try {
    return await _doQuestionRun(q);
  } finally {
    if (askBtn) {
      askBtn.disabled = false;
      askBtn.textContent = askBtn.dataset.origText || "Ask";
    }
  }
}

async function _doQuestionRun(q) {
  const form = {};
  for (const f of (q.fields || [])) {
    const el = document.getElementById(`qq-${q.id}-${f.name}`);
    form[f.name] = (el ? el.value : "").trim();
    if (f.required && !form[f.name]) { alert(`${f.label} is required`); return; }
  }

  if (q.kind === "action") {
    if (q.onRun) q.onRun(form);
    return;
  }
  if (q.kind === "filter") {
    // Check for refresh-first checkbox.
    const refreshChk = document.getElementById(`qq-${q.id}-refresh`);
    const wantRefresh = !!(refreshChk && refreshChk.checked);

    if (wantRefresh && q.refresh_tool) {
      await _runToolThenFilter(q, form);
      return;
    }

    const csvName = await findFreshestMatching(q.csv_prefixes || []);
    if (!csvName) {
      if (q.refresh_tool) {
        await _offerRunMissingCsv(q, form);
      } else {
        alert("No matching CSV in output/ — run the underlying tool first.");
      }
      return;
    }
    await _loadAndApplyFilter(q, form, csvName);
    return;
  }
  if (q.kind === "tool") {
    const tool = (runState.tools || []).find((t) => t.key === q.tool);
    if (!tool) { alert(`Tool ${q.tool} not registered`); return; }
    const args = {};
    for (const f of q.fields) args[f.name] = form[f.name];

    // Q2-specific: if the user gave only a bare table name, ask the server
    // whether multiple databaseTables matches exist (replicated objects
    // across redshift/snowflake/etc.) — if so, prompt for disambiguation.
    if (q.tool === "table_dashboards" && form.table
        && !form.schema && !form.database && !form.connection_type) {
      const picked = await disambiguateTable(form.site, form.table);
      if (picked === null) return;  // user cancelled or no match
      if (picked) {
        if (picked.schema) args.schema = picked.schema;
        if (picked.database) args.database = picked.database;
        if (picked.connection_type) args.connection_type = picked.connection_type;
      }
    }

    try {
      const r = await apiFetch("/api/jobs", {
        method: "POST",
        body: JSON.stringify({ tool: q.tool, args }),
      });
      const data = await r.json();
      if (!r.ok || !data.job_id) {
        alert("Start failed: " + (data.error || r.statusText));
        return;
      }
      // Switch to Run tab to show live log.
      document.querySelectorAll(".tabs button").forEach((b) =>
        b.classList.toggle("active", b.dataset.tab === "run"));
      document.querySelectorAll(".tab-content").forEach((c) => c.classList.remove("active"));
      document.getElementById("run-view").classList.add("active");
      startPolling(data.job_id, tool);
    } catch (e) {
      alert("Start failed: " + e.message);
    }
  }
}

// Apply a filter-kind question's filter() to the table after the CSV has
// loaded. Shared by the immediate-load path and the refresh-then-filter
// path. Tabulator's setHeaderFilterValue can fail if the column doesn't
// exist on the loaded CSV — we swallow that so the load still succeeds.
//
// Each question can provide either:
//   - filter(form)       → array of header-filter rules (column-based)
//   - customFilter(form) → row-predicate function (data => boolean)
//   - both (header filters narrow first; custom filter narrows further)
// `customFilter` is needed for cross-column conditions like "all four
// usage_count_* columns are zero" or "workbook_updated_at older than
// N days" that don't fit Tabulator's per-column header filter API.
let _questionCustomFilter = null;
function _applyQuestionCustomFilter(fn) {
  if (!state.dataTable) return;
  if (_questionCustomFilter) {
    try { state.dataTable.removeFilter(_questionCustomFilter); } catch (e) {}
  }
  _questionCustomFilter = fn || null;
  if (fn) state.dataTable.addFilter(fn);
}
async function _loadAndApplyFilter(q, form, csvName) {
  await loadCsvByName(csvName, _dataLoaded);
  // Always clear any previous question-specific custom filter, so going from
  // (e.g.) Q14 to Q17 doesn't leave Q14's predicate applied.
  _applyQuestionCustomFilter(null);
  if (q.filter && state.dataTable) {
    const filters = q.filter(form) || [];
    try {
      state.dataTable.clearHeaderFilter();
      for (const f of filters) {
        if (f.field && f.value != null && f.value !== "") {
          state.dataTable.setHeaderFilterValue(f.field, f.value);
        }
      }
    } catch (e) { console.warn("header filter apply failed", e); }
  }
  if (q.customFilter && state.dataTable) {
    try {
      const fn = q.customFilter(form, state.rawRows);
      _applyQuestionCustomFilter(fn);
    } catch (e) { console.warn("custom filter apply failed", e); }
  }
  if (q.onAfter) q.onAfter(form);
}

// When the user picks "Refresh data first", kick off the underlying inventory
// tool, watch the live log, then auto-load the result CSV AND re-apply this
// question's filter. The pending filter is stashed on runState so the
// existing finishPolling hook can pick it up.
let _pendingPostRunFilter = null;
async function _runToolThenFilter(q, form) {
  const tool = (runState.tools || []).find((t) => t.key === q.refresh_tool);
  if (!tool) {
    alert(`Refresh tool "${q.refresh_tool}" not registered`);
    return;
  }
  // Minimal args for the refresh: tool-specific. For most tools, only --site
  // is required; we read the active site from runState.sites[0] or a
  // pre-selected site if the question has one.
  const args = {};
  for (const a of tool.args) {
    if (a.type === "site") {
      // Prefer a site value already in the question's form (Q1/Q2 carry one).
      args[a.name] = form.site || (runState.sites && runState.sites[0]) || "";
    }
    // Required text args without a default — leave blank; the tool will error
    // if it really needs them. The common refresh tools (inventory, fields,
    // sheets, parameters, parse_workbook, field_lineage) all just need site.
  }
  _pendingPostRunFilter = { q, form };
  try {
    const r = await apiFetch("/api/jobs", {
      method: "POST",
      body: JSON.stringify({ tool: tool.key, args }),
    });
    const data = await r.json();
    if (!r.ok || !data.job_id) {
      alert("Refresh failed to start: " + (data.error || r.statusText));
      _pendingPostRunFilter = null;
      return;
    }
    // Switch to Run tab so the user sees the live log + progress bar.
    document.querySelectorAll(".tabs button").forEach((b) =>
      b.classList.toggle("active", b.dataset.tab === "run"));
    document.querySelectorAll(".tab-content").forEach((c) => c.classList.remove("active"));
    document.getElementById("run-view").classList.add("active");
    startPolling(data.job_id, tool);
  } catch (e) {
    alert("Refresh failed: " + e.message);
    _pendingPostRunFilter = null;
  }
}

// Inline prompt that replaces the old "no matching CSV" alert with a button
// that kicks off the underlying tool right there.
async function _offerRunMissingCsv(q, form) {
  const tool = (runState.tools || []).find((t) => t.key === q.refresh_tool);
  const eta = tool && tool.estimate_min ? `~${tool.estimate_min} min` : "varies";
  const confirmed = confirm(
    `No matching CSV in output/ for "${q.title}".\n\n` +
    `Run ${tool ? tool.label : q.refresh_tool} first (estimated ${eta})?\n\n` +
    `Click OK to start the run; Cancel to do nothing.`
  );
  if (!confirmed) return;
  // Pretend the refresh checkbox was on and re-enter the standard refresh
  // flow — same code path, same post-run hook.
  await _runToolThenFilter(q, form);
}

// ----------------------------------------------------------------------------
// Disambiguation prompt (Q2): when the same table name lives across multiple
// (database, schema, connection_type) tuples — e.g. a replicated table in
// both redshift and snowflake — ask the user which one they meant before
// running the underlying tool.
// ----------------------------------------------------------------------------

async function disambiguateTable(site, tableName) {
  let data;
  try {
    const r = await apiFetch(
      `/api/disambiguate/tables?site=${encodeURIComponent(site)}` +
      `&table=${encodeURIComponent(tableName)}`
    );
    data = await r.json();
  } catch (e) {
    // Network/auth failure — proceed without disambiguation. The tool will
    // still run; it just won't have the optional db/schema/connection filters.
    console.warn("disambiguate failed:", e);
    return {};
  }
  const matches = (data && data.matches) || [];
  if (matches.length === 0) {
    alert(`No tables named "${tableName}" on ${site}. ` +
          `Check the spelling or run the inventory first.`);
    return null;
  }
  if (matches.length === 1) {
    return matches[0];   // unambiguous, return for argument enrichment
  }
  // Multiple matches — show picker.
  return new Promise((resolve) => {
    const modal = document.createElement("div");
    modal.style.cssText = "position:fixed; inset:0; background:rgba(0,0,0,0.4); display:flex; align-items:center; justify-content:center; z-index:1000;";
    modal.innerHTML = `
      <div style="background:white; padding:20px; border-radius:6px; max-width:720px; max-height:80vh; overflow:auto; box-shadow:0 4px 16px rgba(0,0,0,0.2);">
        <h3 style="margin-top:0;">Multiple tables match "${escapeHtml(tableName)}"</h3>
        <p style="font-size:12px; color:var(--muted); margin:4px 0 14px 0;">
          Same name exists across ${matches.length} (database / schema / connection) tuples — pick one to scope the run.
        </p>
        <div>
          ${matches.map((m, i) => `
            <div style="border:1px solid var(--border); border-radius:4px; padding:10px; margin-bottom:8px; cursor:pointer;"
                 data-idx="${i}" class="dis-item">
              <div style="font-size:12px;"><b>${escapeHtml(m.connection_type)}</b>
                · ${escapeHtml(m.database)} / ${escapeHtml(m.schema)} / <b>${escapeHtml(m.table_name)}</b></div>
              <code style="font-size:10px; color:var(--muted);">${escapeHtml(m.full_name)}</code>
            </div>
          `).join("")}
        </div>
        <div style="margin-top:8px;display:flex;gap:8px;">
          <button id="dis-cancel" style="margin-left:auto; padding:5px 12px; border:1px solid var(--border); background:white; border-radius:3px; cursor:pointer;">Cancel</button>
        </div>
      </div>`;
    document.body.appendChild(modal);
    modal.querySelectorAll(".dis-item").forEach((el) => {
      el.onclick = () => {
        document.body.removeChild(modal);
        resolve(matches[parseInt(el.dataset.idx)]);
      };
    });
    document.getElementById("dis-cancel").onclick = () => {
      document.body.removeChild(modal);
      resolve(null);
    };
  });
}

// ----------------------------------------------------------------------------
// Advanced run form
// ----------------------------------------------------------------------------

function renderRunForm() {
  const form = document.getElementById("run-form");
  let html = `<label style="display:block;font-size:11px;color:var(--muted);margin:4px 0;">Tool</label>
    <select id="run-tool" style="width:100%;font-size:13px;padding:5px;border:1px solid var(--border);border-radius:3px;">
      ${runState.tools.map((t) => `<option value="${t.key}">${escapeHtml(t.label)}</option>`).join("")}
    </select>`;
  html += `<div id="run-tool-args" style="margin-top:8px;"></div>`;
  form.innerHTML = html;

  document.getElementById("run-tool").addEventListener("change", () => {
    runState.selectedTool = runState.tools.find(
      (t) => t.key === document.getElementById("run-tool").value
    );
    renderToolArgs();
  });
  runState.selectedTool = runState.tools[0];
  document.getElementById("run-tool").value = runState.selectedTool.key;
  renderToolArgs();

  document.getElementById("run-start-btn").onclick = startRunFromForm;
}

function renderToolArgs() {
  const div = document.getElementById("run-tool-args");
  const tool = runState.selectedTool;
  if (!tool) return;
  let html = "";
  for (const a of tool.args) {
    const label = `<label style="display:block;font-size:11px;color:var(--muted);margin-top:6px;">${escapeHtml(a.name)}${a.required ? " *" : ""}${a.help ? ` <span style='color:#9ca3af;'>— ${escapeHtml(a.help)}</span>` : ""}</label>`;
    if (a.type === "site") {
      html += label + `<select data-arg="${a.name}" style="width:100%;font-size:12px;padding:4px;border:1px solid var(--border);border-radius:3px;">
        ${runState.sites.map((s) => `<option value="${escapeHtml(s)}"${s === DEFAULT_SITE ? " selected" : ""}>${escapeHtml(s)}</option>`).join("")}
      </select>`;
    } else if (a.type === "checkbox") {
      html += `<label style="display:block;margin-top:6px;font-size:12px;"><input type="checkbox" data-arg="${a.name}"> ${escapeHtml(a.name.replace(/_/g, " "))}${a.help ? ` <span style='color:#9ca3af;font-size:11px;'>— ${escapeHtml(a.help)}</span>` : ""}</label>`;
    } else {
      html += label + `<input type="text" data-arg="${a.name}" placeholder="${a.required ? "(required)" : "(optional)"}" style="width:100%;font-size:12px;padding:4px;border:1px solid var(--border);border-radius:3px;">`;
    }
  }
  div.innerHTML = html;

  const est = document.getElementById("run-estimate");
  const last = findLastRunForTool(tool.key);
  if (last) {
    const lastDur = last.ended_at - last.started_at;
    est.textContent = `Last successful run: ${humanDuration(lastDur)} ago, took ${humanDuration(lastDur)}.`;
  } else if (tool.estimate_min) {
    est.textContent = `Estimated duration: ~${tool.estimate_min} min`;
  } else {
    est.textContent = "";
  }
}

async function startRunFromForm() {
  const tool = runState.selectedTool;
  if (!tool) return;
  const args = {};
  document.querySelectorAll("#run-tool-args [data-arg]").forEach((el) => {
    const name = el.dataset.arg;
    if (el.type === "checkbox") args[name] = el.checked;
    else args[name] = el.value.trim();
  });
  for (const a of tool.args) {
    if (a.required && !args[a.name]) { alert(`${a.name} is required`); return; }
  }
  document.getElementById("run-start-btn").disabled = true;
  try {
    const r = await apiFetch("/api/jobs", {
      method: "POST",
      body: JSON.stringify({ tool: tool.key, args }),
    });
    const data = await r.json();
    if (!r.ok || !data.job_id) {
      alert("Start failed: " + (data.error || r.statusText));
      return;
    }
    startPolling(data.job_id, tool);
  } finally {
    document.getElementById("run-start-btn").disabled = false;
  }
}

// ----------------------------------------------------------------------------
// Polling lifecycle
// ----------------------------------------------------------------------------

function startPolling(jobId, tool) {
  if (runState.pollingTimer) clearInterval(runState.pollingTimer);
  if (runState.elapsedTimer) clearInterval(runState.elapsedTimer);
  runState.pollingJobId = jobId;
  runState.jobStartedAt = Date.now() / 1000;
  // Initial placeholder so the panel isn't a blank rectangle while we wait
  // for the subprocess to start producing output (Python's stdout can lag
  // for the first few seconds on imports).
  document.getElementById("run-log").textContent =
    `▶ Starting ${tool && (tool.label || tool.key) || "tool"} · job ${jobId.slice(0, 8)}\n` +
    `Waiting for first output from the subprocess…\n`;
  setStatusBadge("running");
  showJobBanner("running", tool, jobId);

  // Flash the Live Log + scroll it into view so the user sees the run
  // started even if they were already on the Run tab.
  const logCard = document.getElementById("run-log");
  if (logCard) {
    const wrapper = logCard.closest(".summary-card");
    if (wrapper) {
      wrapper.classList.remove("flash-highlight");
      // Re-add on next frame so the keyframe restarts.
      requestAnimationFrame(() => wrapper.classList.add("flash-highlight"));
      wrapper.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }

  runState.elapsedTimer = setInterval(() => {
    const el = document.getElementById("run-elapsed");
    const sec = Math.round(Date.now() / 1000 - runState.jobStartedAt);
    let suffix = "";
    if (tool && tool.estimate_min) {
      const expectedSec = tool.estimate_min * 60;
      const pct = Math.min(100, Math.round((sec / expectedSec) * 100));
      suffix = `  ·  ~${pct}% of estimated ${tool.estimate_min}min`;
    }
    const txt = `started ${new Date(runState.jobStartedAt * 1000).toLocaleTimeString()} · running ${humanDuration(sec)}${suffix}`;
    if (el) el.textContent = txt;
    // Mirror to the sticky banner so it's visible everywhere.
    const bannerEl = document.getElementById("job-banner-elapsed");
    if (bannerEl) bannerEl.textContent = ` · ${humanDuration(sec)}${suffix}`;
  }, 1000);

  runState.pollingTimer = setInterval(() => pollOnce(jobId, tool), 3000);
  pollOnce(jobId, tool);
}

// Persistent banner under the main header — only shown while a job runs,
// or briefly after it finishes to indicate done/failed. Clicking the link
// jumps to the Run tab.
function showJobBanner(_status, tool, jobId) {
  const banner = document.getElementById("job-banner");
  if (!banner) return;
  banner.hidden = false;
  banner.classList.remove("done", "failed");
  // Defensive label: prefer tool.label, fall back to tool.key, then to a
  // generic 'Running…' with the job id so the user always sees something
  // identifying. Earlier versions silently showed an empty bar if the tool
  // object was missing.
  const label = (tool && (tool.label || tool.key)) || "Running…";
  const labelEl = document.getElementById("job-banner-tool");
  if (labelEl) labelEl.textContent = label;
  const elapsedEl = document.getElementById("job-banner-elapsed");
  if (elapsedEl) elapsedEl.textContent = jobId ? ` · job ${jobId.slice(0, 8)}` : "";
  const link = document.getElementById("job-banner-link");
  if (link) {
    link.onclick = (e) => {
      e.preventDefault();
      document.querySelectorAll(".tabs button").forEach((b) =>
        b.classList.toggle("active", b.dataset.tab === "run"));
      document.querySelectorAll(".tab-content").forEach((c) => c.classList.remove("active"));
      document.getElementById("run-view").classList.add("active");
      const logCard = document.getElementById("run-log");
      if (logCard) logCard.closest(".summary-card").scrollIntoView({ behavior: "smooth", block: "nearest" });
    };
  }
}

function endJobBanner(status) {
  const banner = document.getElementById("job-banner");
  if (!banner) return;
  const cls = status === "done" ? "done" : status === "cancelled" ? "cancelled" : "failed";
  banner.classList.add(cls);
  // Hide the Stop button in the banner since the job is no longer running.
  const stopBtn = document.getElementById("job-banner-stop");
  if (stopBtn) stopBtn.style.display = "none";
  // Stay visible for ~4 seconds with the final state, then hide.
  setTimeout(() => {
    if (banner.classList.contains("done") || banner.classList.contains("failed") || banner.classList.contains("cancelled")) {
      banner.hidden = true;
      banner.classList.remove("done", "failed", "cancelled");
    }
  }, 4000);
}

// Cancel the currently-polled job. Both the banner Stop button and the
// log-header Stop button route here.
async function cancelCurrentJob() {
  const jobId = runState.pollingJobId;
  if (!jobId) return;
  const stopBtns = document.querySelectorAll("#job-banner-stop, #run-stop-btn");
  stopBtns.forEach((b) => { b.disabled = true; });
  try {
    const r = await apiFetch(`/api/jobs/${jobId}/cancel`, { method: "POST" });
    const data = await r.json();
    if (!r.ok) {
      alert("Cancel failed: " + (data.error || r.statusText));
      stopBtns.forEach((b) => { b.disabled = false; });
      return;
    }
    flashToast("Run cancelled.");
    // _watch on the server side will set ended_at; the next pollOnce picks
    // up the cancelled status and finishPolling fires endJobBanner.
  } catch (e) {
    alert("Cancel failed: " + e.message);
    stopBtns.forEach((b) => { b.disabled = false; });
  }
}

async function pollOnce(jobId, tool) {
  try {
    const [statusR, logR] = await Promise.all([
      apiFetch(`/api/jobs/${jobId}`).then((r) => r.json()),
      apiFetch(`/api/jobs/${jobId}/log`).then((r) => r.json()),
    ]);
    const logEl = document.getElementById("run-log");
    const atBottom = logEl.scrollTop + logEl.clientHeight >= logEl.scrollHeight - 10;
    // Only replace the log when the subprocess has actually written output.
    // Otherwise leave the "Starting…" placeholder in place so the user sees
    // a clear status instead of '(no output yet)'.
    if (logR && logR.log) {
      logEl.textContent = logR.log;
      if (atBottom) logEl.scrollTop = logEl.scrollHeight;
    }

    if (statusR && (statusR.status === "done" || statusR.status === "failed" || statusR.status === "cancelled")) {
      finishPolling(statusR, tool);
    }
  } catch (e) {
    console.error("poll error:", e);
  }
}

async function finishPolling(status, tool) {
  if (runState.pollingTimer) { clearInterval(runState.pollingTimer); runState.pollingTimer = null; }
  if (runState.elapsedTimer) { clearInterval(runState.elapsedTimer); runState.elapsedTimer = null; }
  setStatusBadge(status.status);
  endJobBanner(status.status);
  const dur = (status.ended_at - status.started_at);
  document.getElementById("run-elapsed").textContent =
    `started ${new Date(status.started_at * 1000).toLocaleTimeString()} · finished in ${humanDuration(dur)} · exit ${status.returncode}`;
  await refreshHistory();

  // Handle cancelled jobs: clear any pending refresh-then-filter so the
  // partial CSV (if any) doesn't get auto-loaded. The Table view stays on
  // whatever was already loaded.
  if (status.status === "cancelled") {
    if (_pendingPostRunFilter) {
      flashToast(`Cancelled "${_pendingPostRunFilter.q.title}" before it could refresh.`);
      _pendingPostRunFilter = null;
    }
    renderQuickQuestions();
    return;
  }

  if (status.status === "done") {
    // If the run was kicked off by a "Refresh data first" click, we have
    // a pending question filter to apply on top of the freshly-loaded CSV.
    if (_pendingPostRunFilter) {
      const { q, form } = _pendingPostRunFilter;
      _pendingPostRunFilter = null;
      const csvName = await findFreshestMatching(q.csv_prefixes || []);
      if (csvName) {
        await _loadAndApplyFilter(q, form, csvName);  // this switches to Table view
        flashToast(`Refreshed and answered "${q.title}".`);
      } else {
        flashToast("Refresh finished but couldn't find a matching CSV.");
      }
      renderQuickQuestions();
      return;
    }
    // Default behavior: always auto-load the most-relevant CSV (which
    // switches to Table view via onDataLoaded). If the tool emitted multiple
    // CSVs, the post-run picker is shown AFTER auto-load as a non-blocking
    // "Other CSVs from this run" panel — letting the user swap to a
    // different view without first having to click through a modal.
    await autoLoadResult(tool);
    const descs = FILE_DESCRIPTIONS[tool.key] || [];
    if (descs.length > 1) {
      await showPostRunPanel(tool, status.started_at || 0);
    }
  } else if (status.status === "failed") {
    // If a refresh failed, clear the pending filter so subsequent successful
    // runs don't accidentally trigger it.
    if (_pendingPostRunFilter) {
      flashToast(`Refresh failed for "${_pendingPostRunFilter.q.title}".`);
      _pendingPostRunFilter = null;
    }
  }
}

function setStatusBadge(status) {
  const el = document.getElementById("run-status-badge");
  const progress = document.getElementById("run-progress");
  const stopBtn = document.getElementById("run-stop-btn");
  const map = {
    idle:      { bg: "#e5e7eb", fg: "#6b7280", txt: "idle" },
    running:   { bg: "#fef3c7", fg: "#92400e", txt: "running" },
    done:      { bg: "#dcfce7", fg: "#166534", txt: "done ✓" },
    failed:    { bg: "#fee2e2", fg: "#991b1b", txt: "failed ✗" },
    cancelled: { bg: "#e0e7ff", fg: "#3730a3", txt: "cancelled" },
  };
  const s = map[status] || map.idle;
  if (status === "running") {
    el.innerHTML = `<span class="spinner"></span>${s.txt}`;
    el.classList.add("pulsing");
    if (progress) progress.classList.add("active");
    if (stopBtn) stopBtn.style.display = "";
  } else {
    el.textContent = s.txt;
    el.classList.remove("pulsing");
    if (progress) progress.classList.remove("active");
    if (stopBtn) stopBtn.style.display = "none";
  }
  el.style.background = s.bg;
  el.style.color = s.fg;
}

// ----------------------------------------------------------------------------
// Post-run handling: auto-load + variant-pair prompt + file-suggestion modal
// ----------------------------------------------------------------------------

function _matchAllSubstrings(filename, patterns) {
  return patterns.every((p) => filename.includes(p));
}

function findVariantSibling(name, list) {
  for (const pair of VARIANT_PAIRS) {
    let currentVariant = null;
    let otherPattern = null;
    if (name.includes(pair.verbose)) { currentVariant = "verbose"; otherPattern = pair.deduped; }
    else if (name.includes(pair.deduped)) { currentVariant = "deduped"; otherPattern = pair.verbose; }
    if (!currentVariant) continue;
    const ts = name.match(/_(\d{8}_\d{6})\.csv$/);
    if (!ts) continue;
    const wantedTs = "_" + ts[1] + ".csv";
    const sibling = list.find((f) => f.name.includes(otherPattern) && f.name.endsWith(wantedTs));
    if (sibling) return { sibling: sibling.name, currentVariant, domain: pair.domain };
  }
  return null;
}

function promptVariantChoice(currentName, currentVariant, siblingName, domain) {
  return new Promise((resolve) => {
    const remembered = localStorage.getItem(`viewer.variant.${domain}`);
    if (remembered === "verbose" || remembered === "deduped") {
      resolve(remembered === currentVariant ? currentName : siblingName);
      return;
    }
    const modal = document.createElement("div");
    modal.style.cssText = "position:fixed; inset:0; background:rgba(0,0,0,0.4); display:flex; align-items:center; justify-content:center; z-index:1000;";
    modal.innerHTML = `
      <div style="background:white; padding:18px; border-radius:6px; max-width:480px; box-shadow:0 4px 16px rgba(0,0,0,0.2);">
        <h3 style="margin-top:0;">Two views available — pick one</h3>
        <p style="font-size:13px; color:var(--muted);">
          ${escapeHtml(domain)} has both a verbose and a deduped CSV from the same run.
          The verbose view keeps every row; the deduped view collapses duplicates.
        </p>
        <div style="margin:10px 0; font-size:12px;">
          <div><b>Verbose:</b> <code>${escapeHtml(currentVariant === "verbose" ? currentName : siblingName)}</code></div>
          <div><b>Deduped:</b> <code>${escapeHtml(currentVariant === "deduped" ? currentName : siblingName)}</code></div>
        </div>
        <div style="display:flex; gap:8px; margin-top:12px;">
          <button id="variant-verbose" style="background:var(--accent); color:white; border:none; padding:6px 14px; border-radius:3px; cursor:pointer;">Load verbose</button>
          <button id="variant-deduped" style="background:var(--accent); color:white; border:none; padding:6px 14px; border-radius:3px; cursor:pointer;">Load deduped</button>
          <label style="margin-left:auto; font-size:11px;"><input type="checkbox" id="variant-remember"> Remember for next time</label>
        </div>
      </div>`;
    document.body.appendChild(modal);
    const finish = (choice) => {
      const remember = modal.querySelector("#variant-remember").checked;
      if (remember) localStorage.setItem(`viewer.variant.${domain}`, choice);
      document.body.removeChild(modal);
      resolve(choice === currentVariant ? currentName : siblingName);
    };
    modal.querySelector("#variant-verbose").onclick = () => finish("verbose");
    modal.querySelector("#variant-deduped").onclick = () => finish("deduped");
  });
}

async function autoLoadResult(tool) {
  if (!tool) return;
  const prefixes = TOOL_OUTPUT_PREFIX[tool.key] || [];
  if (prefixes.length === 0) return;
  try {
    const list = await apiFetch("/api/outputs").then((r) => r.json());
    const matchesPattern = (name, pat) =>
      Array.isArray(pat) ? pat.every((p) => name.includes(p)) : name.includes(pat);
    let pick = null;
    for (const prefix of prefixes) {
      const match = list.find((f) => matchesPattern(f.name, prefix));
      if (match) { pick = match; break; }
    }
    if (!pick) return;

    let pickedName = pick.name;
    const variant = findVariantSibling(pickedName, list);
    if (variant) {
      pickedName = await promptVariantChoice(
        pickedName, variant.currentVariant, variant.sibling, variant.domain
      );
    }
    await loadCsvByName(pickedName, _dataLoaded);
  } catch (e) {
    console.error("auto-load failed:", e);
  }
}

async function showPostRunPanel(tool, jobStartedSec) {
  let list = [];
  try {
    list = await apiFetch("/api/outputs").then((r) => r.json());
  } catch (e) { return; }
  const cutoff = jobStartedSec - 5;
  const fresh = list.filter((f) => (f.mtime || 0) >= cutoff);
  if (fresh.length === 0) return;

  const descs = FILE_DESCRIPTIONS[tool.key] || [];
  const items = fresh.map((f) => {
    const d = descs.find((spec) => _matchAllSubstrings(f.name, spec.match));
    return { file: f, title: d ? d.title : f.name, desc: d ? d.desc : "" };
  });
  items.sort((a, b) => {
    const aIdx = descs.findIndex((spec) => _matchAllSubstrings(a.file.name, spec.match));
    const bIdx = descs.findIndex((spec) => _matchAllSubstrings(b.file.name, spec.match));
    return (aIdx < 0 ? 99 : aIdx) - (bIdx < 0 ? 99 : bIdx);
  });
  if (items.length <= 1) {
    if (items.length === 1) await loadCsvByName(items[0].file.name, _dataLoaded);
    return;
  }

  const modal = document.createElement("div");
  modal.style.cssText = "position:fixed; inset:0; background:rgba(0,0,0,0.4); display:flex; align-items:center; justify-content:center; z-index:1000;";
  modal.innerHTML = `
    <div class="modal-card" style="background:white; padding:20px; border-radius:8px; max-width:760px; max-height:80vh; overflow:auto; box-shadow:0 8px 24px rgba(50,37,88,0.18);">
      <h3 style="margin-top:0;">Other CSVs from this run</h3>
      <p style="font-size:12px; color:var(--muted); margin:4px 0 14px 0;">
        The most relevant view has already been loaded into the Table tab.
        Pick any CSV below to switch to a different view, or close to keep the current one.
      </p>
      <div id="post-run-files">
        ${items.map((it, i) => `
          <div style="border:1px solid var(--border); border-radius:4px; padding:10px; margin-bottom:8px; cursor:pointer;"
               data-idx="${i}" class="post-run-item">
            <div style="display:flex;justify-content:space-between;gap:10px;">
              <b>${escapeHtml(it.title)}</b>
              <span style="font-size:11px; color:var(--muted);">${(it.file.size / 1024).toFixed(0)} KB</span>
            </div>
            <div style="font-size:12px; color:#444; margin-top:3px;">${escapeHtml(it.desc)}</div>
            <code style="font-size:10px; color:var(--muted); display:block; margin-top:4px;">${escapeHtml(it.file.name)}</code>
          </div>
        `).join("")}
      </div>
      <div style="margin-top:8px;display:flex;gap:8px;">
        <button id="post-run-cancel" style="margin-left:auto; padding:5px 12px; border:1px solid var(--border); background:white; border-radius:3px; cursor:pointer;">Keep current view</button>
      </div>
    </div>`;
  document.body.appendChild(modal);
  modal.querySelectorAll(".post-run-item").forEach((el) => {
    el.onclick = async () => {
      const idx = parseInt(el.dataset.idx);
      const name = items[idx].file.name;
      document.body.removeChild(modal);
      await loadCsvByName(name, _dataLoaded);
    };
  });
  document.getElementById("post-run-cancel").onclick = () => document.body.removeChild(modal);
}

async function refreshHistory() {
  if (!SERVER_MODE) return;
  try {
    const list = await apiFetch("/api/jobs").then((r) => r.json());
    runState.history = list || [];
    const el = document.getElementById("run-history");
    if (!el) return;
    if (runState.history.length === 0) {
      el.innerHTML = "<em>(no jobs yet)</em>"; return;
    }
    el.innerHTML = runState.history.map((j) => {
      const status = j.status || "?";
      const dur = j.ended_at
        ? humanDuration(j.ended_at - j.started_at)
        : humanDuration(Date.now() / 1000 - j.started_at) + " so far";
      const color = status === "done" ? "#166534" : status === "failed" ? "#991b1b" : status === "running" ? "#92400e" : "#6b7280";
      const when = new Date(j.started_at * 1000).toLocaleString();
      return `<div style="padding:4px 0;border-bottom:1px solid var(--border);">
        <b>${escapeHtml(j.tool || "?")}</b> <span style="color:${color};">${status}</span> · ${dur}
        <div style="font-size:10px;color:#9ca3af;">${when} · job ${j.id}</div>
      </div>`;
    }).join("");
  } catch (e) { /* server probably down */ }
}
