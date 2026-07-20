// CSV loading — file picker, drag/drop, and load-by-name (used by post-run
// panel + quick-questions). Calls a caller-provided `onLoaded` hook so we
// don't have a circular import to onDataLoaded in main.js.

import { state } from "./state.js";
import { apiFetch } from "./api.js";

export function loadFile(file, onLoaded) {
  const fileNameEl = document.getElementById("file-name");
  fileNameEl.textContent = file.name;
  Papa.parse(file, {
    header: true,
    skipEmptyLines: true,
    dynamicTyping: false,
    complete: (results) => {
      state.rawRows = results.data;
      state.columns = results.meta.fields || Object.keys(state.rawRows[0] || {});
      if (onLoaded) onLoaded();
    },
    error: (err) => alert("CSV parse error: " + err.message),
  });
}

// Load a CSV by filename from the server's output/ dir.
export async function loadCsvByName(name, onLoaded) {
  try {
    const text = await apiFetch(`/api/outputs/${encodeURIComponent(name)}`)
      .then((r) => r.text());
    return new Promise((resolve) => {
      Papa.parse(text, {
        header: true,
        skipEmptyLines: true,
        dynamicTyping: false,
        complete: (results) => {
          state.rawRows = results.data;
          state.columns = results.meta.fields || Object.keys(state.rawRows[0] || {});
          document.getElementById("file-name").textContent = name + " (loaded)";
          if (onLoaded) onLoaded();
          resolve();
        },
      });
    });
  } catch (e) {
    console.error("loadCsvByName failed", e);
  }
}

// Drag/drop + file-picker wiring. Called once at startup.
export function bindFileInput(onLoaded) {
  const input = document.getElementById("csv-input");
  const empty = document.getElementById("empty-state");
  input.addEventListener("change", (e) => {
    const f = e.target.files && e.target.files[0];
    if (f) loadFile(f, onLoaded);
  });
  empty.addEventListener("dragover", (e) => {
    e.preventDefault();
    empty.classList.add("dragover");
  });
  empty.addEventListener("dragleave", () => empty.classList.remove("dragover"));
  empty.addEventListener("drop", (e) => {
    e.preventDefault();
    empty.classList.remove("dragover");
    const f = e.dataTransfer.files && e.dataTransfer.files[0];
    if (f) loadFile(f, onLoaded);
  });
}
