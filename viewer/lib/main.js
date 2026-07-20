// Entry point. Wires the modular feature files together and handles
// cross-cutting concerns (tab switching, file input, the onDataLoaded
// callback that re-builds every dependent view).

import { state, SERVER_MODE, setRunToken } from "./state.js";
import { updateServerStatus } from "./api.js";
import { bindFileInput } from "./loader.js";
import { renderStats, buildSummaryTab } from "./summary.js";
import { buildTable, bindTableControls, applyExclusions } from "./table.js";
import { buildGraph, renderCy, populateNodeSelect } from "./lineage.js";
import { initRunTab, setDataLoadedHandler, bindStopButtons } from "./run.js";

// ----- Server-mode bootstrap -----
// Run tab only works when served by viewer_server (so /api/* exists).
if (SERVER_MODE) {
  const url = new URL(window.location.href);
  const token = url.searchParams.get("token") || sessionStorage.getItem("token") || "";
  if (token) sessionStorage.setItem("token", token);
  setRunToken(token);
  const btn = document.getElementById("run-tab-btn");
  if (btn) btn.style.display = "";
  setInterval(updateServerStatus, 5000);
  updateServerStatus();
}

// ----- onDataLoaded: re-build every dependent view when a fresh CSV lands -----
function onDataLoaded() {
  // Switch to the Table view exclusively. If the user was on Run / Summary /
  // Lineage when a CSV loaded (auto-load after a job, or clicking Choose CSV
  // from a non-Table tab), the previous tab kept rendering on top of the new
  // table — that's why we clear every .tab-content first.
  document.querySelectorAll(".tab-content").forEach((c) => c.classList.remove("active"));
  document.getElementById("table-view").classList.add("active");
  document.querySelectorAll(".tabs button").forEach((b) =>
    b.classList.toggle("active", b.dataset.tab === "table"));
  renderStats();
  buildTable();
  applyExclusions();
  buildGraph();
  populateNodeSelect();
  const sel = document.getElementById("start-node");
  if (sel.options.length > 0) {
    sel.selectedIndex = 0;
    renderCy();
  }
}

// File-input + drag/drop + run-tab cross-references plug into the same
// callback — wire it once at startup.
bindFileInput(onDataLoaded);
setDataLoadedHandler(onDataLoaded);

// ----- Tab buttons -----
document.querySelectorAll(".tabs button").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tabs button").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const tab = btn.dataset.tab;
    document.querySelectorAll(".tab-content").forEach((c) => c.classList.remove("active"));
    // Run tab works without a CSV (it's how you produce one); the other tabs
    // require data loaded first.
    if (tab !== "run" && state.rawRows.length === 0) {
      document.getElementById("empty-state").classList.add("active");
      return;
    }
    if (tab === "table") {
      document.getElementById("table-view").classList.add("active");
      if (state.dataTable) state.dataTable.redraw();
    } else if (tab === "summary") {
      document.getElementById("summary-view").classList.add("active");
      buildSummaryTab();
    } else if (tab === "lineage") {
      document.getElementById("lineage-view").classList.add("active");
      if (state.cy) state.cy.resize();
    } else if (tab === "run") {
      document.getElementById("run-view").classList.add("active");
      initRunTab();
    }
  });
});

// ----- Table tab toolbar -----
// Bind after DOM is ready (which it is here — script type="module" defers).
bindTableControls();

// ----- Stop buttons (banner + log header) — one-time wiring -----
bindStopButtons();

// ----- Lineage controls -----
// Mode dropdown re-runs the builder (different node/edge shape per CSV).
document.getElementById("graph-mode").addEventListener("change", () => {
  buildGraph();
  populateNodeSelect();
  renderCy();
});
document.getElementById("start-type").addEventListener("change", () => {
  populateNodeSelect(); renderCy();
});
document.getElementById("node-search").addEventListener("input", populateNodeSelect);
document.getElementById("start-node").addEventListener("change", renderCy);
document.getElementById("direction").addEventListener("change", renderCy);
document.getElementById("depth").addEventListener("change", renderCy);
document.getElementById("layout-select").addEventListener("change", () => {
  if (!state.cy) return;
  state.cy.layout({
    name: document.getElementById("layout-select").value,
    directed: true,
    spacingFactor: 0.6,
    padding: 24,
    nodeDimensionsIncludeLabels: true,
    avoidOverlap: true,
    animate: false,
  }).run();
});
document.getElementById("fit-graph").addEventListener("click", () => {
  if (state.cy) state.cy.fit(undefined, 30);
});
document.getElementById("export-png").addEventListener("click", () => {
  if (!state.cy) return;
  const png = state.cy.png({ scale: 2, full: true, bg: "#ffffff" });
  const a = document.createElement("a");
  a.href = png;
  a.download = "lineage.png";
  a.click();
});
