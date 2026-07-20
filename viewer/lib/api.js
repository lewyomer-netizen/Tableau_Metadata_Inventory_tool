// HTTP wrapper + /api/outputs helpers. Anything that talks to viewer_server
// or to the static output/ folder goes through here.

import { SERVER_MODE, getRunToken } from "./state.js";

export function apiFetch(path, init) {
  init = init || {};
  init.headers = Object.assign({}, init.headers || {}, {
    "X-Auth-Token": getRunToken(),
    "Content-Type": "application/json",
  });
  return fetch(path, init);
}

export async function updateServerStatus() {
  if (!SERVER_MODE) return;
  const el = document.getElementById("server-status");
  if (!el) return;
  try {
    const r = await fetch("/health");
    if (r.ok) el.textContent = "🟢 server connected";
    else el.textContent = "🟡 server returned " + r.status;
  } catch {
    el.textContent = "🔴 server unreachable";
  }
}

// Locate the freshest CSV in output/ matching any of the listed patterns.
// `prefixes` items can be strings or arrays-of-substrings (all must match).
export async function findFreshestMatching(prefixes) {
  const list = await apiFetch("/api/outputs").then((r) => r.json());
  const _match = (name, pat) =>
    Array.isArray(pat) ? pat.every((p) => name.includes(p)) : name.includes(pat);
  for (const pat of prefixes) {
    const m = list.find((f) => _match(f.name, pat));
    if (m) return m.name;
  }
  return null;
}
