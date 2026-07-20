// Shared mutable state across viewer modules.
//
// Why an object: ES modules export bindings, not values. Mutating
// `state.rawRows = newArray` from one module is visible to all importers;
// rebinding `let rawRows = newArray` would not be.
//
// Anything that's mutated in more than one place lives here.

export const state = {
  rawRows: [],
  columns: [],
  dataTable: null,
  cy: null,
};

export const runState = {
  tools: [],                        // [{key,label,args,estimate_min}]
  sites: [],
  selectedTool: null,
  pollingJobId: null,
  pollingTimer: null,
  elapsedTimer: null,
  jobStartedAt: null,
  history: [],
};

// Detect server mode vs file:// open. Run tab only works when served by
// src.viewer_server (it needs /api/* endpoints).
export const SERVER_MODE = window.location.protocol.startsWith("http");

// RUN_TOKEN is mutable but only set once at init. Wrap it so other modules
// don't import a stale value.
let _runToken = "";
export function getRunToken() { return _runToken; }
export function setRunToken(t) { _runToken = t; }
