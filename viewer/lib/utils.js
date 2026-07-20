// Pure helpers — no DOM, no state, no side effects beyond a transient toast.

export function escapeHtml(s) {
  return (s || "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
  );
}

export function humanDuration(seconds) {
  if (seconds == null || !isFinite(seconds)) return "?";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  const m = Math.floor(seconds / 60);
  const s = Math.round(seconds % 60);
  return `${m}m ${s}s`;
}

// True iff `name` contains every substring in `patterns`. Patterns can be a
// single string or an array; arrays mean ALL must match (useful when one
// substring isn't unique — see TOOL_OUTPUT_PREFIX entries for
// connection_inventory).
export function matchAnyPattern(name, pattern) {
  return Array.isArray(pattern)
    ? pattern.every((p) => name.includes(p))
    : name.includes(pattern);
}

// Brief bottom-right notification, ~3 seconds. Used for one-off status
// messages (e.g. "Standard exclusions applied").
export function flashToast(msg) {
  const t = document.createElement("div");
  t.textContent = msg;
  t.style.cssText =
    "position:fixed; bottom:20px; right:20px; background:var(--accent); " +
    "color:white; padding:10px 16px; border-radius:4px; font-size:13px; " +
    "z-index:1500; box-shadow:0 2px 8px rgba(0,0,0,0.2);";
  document.body.appendChild(t);
  setTimeout(() => t.remove(), 3000);
}
