"""Tableau Metadata API field-availability probe.

Run one or many GraphQL queries against the configured site to verify which
fields exist before wiring them into inventory queries. Useful any time the
schema is ambiguous (`isHidden`? `hidden`? `published`?) and we'd otherwise
write code that fails validation at runtime.

Usage:
    # Single inline query (label is optional)
    python -m src.probe --site oldSite --query \\
        'query { sheetsConnection(first:1) { nodes { id name isHidden } } }'

    python -m src.probe --site oldSite --label "Sheet.isHidden" --query \\
        'query { sheetsConnection(first:1) { nodes { id name isHidden } } }'

    # Batch from a JSON file: list of {label, query}
    python -m src.probe --site oldSite --queries-file probes/sheets.json

    # Batch over multiple sites
    python -m src.probe --queries-file probes/sheets.json  # all sites in config

Probes JSON shape:
    [
      {"label": "Sheet.isHidden", "query": "query { ... }"},
      {"label": "Sheet.path",     "query": "query { ... }"}
    ]

Output per probe:
    SITE   LABEL                                   OK/FAIL   sample-or-error
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from src.tableau_client import query_with_retry, signin_for_site

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"


def _load_queries(args) -> list[tuple[str, str]]:
    """Return [(label, query)] gathered from the CLI args.

    Both --queries-file (a JSON list of {label, query}) and an inline --query
    may be supplied; entries from both sources are concatenated.
    """
    collected_probes: list[tuple[str, str]] = []
    if args.queries_file:
        file_entries = json.loads(Path(args.queries_file).read_text())
        if not isinstance(file_entries, list):
            raise ValueError("--queries-file must contain a JSON list")
        for index, entry in enumerate(file_entries):
            entry_label = entry.get("label") or f"query #{index + 1}"
            entry_query = entry.get("query")
            if not entry_query:
                print(f"warning: skipping entry {index} — no 'query' field", file=sys.stderr)
                continue
            collected_probes.append((entry_label, entry_query))
    if args.query:
        inline_label = args.label or "inline query"
        collected_probes.append((inline_label, args.query))
    if not collected_probes:
        raise SystemExit("provide --query or --queries-file (or both)")
    return collected_probes


def _print_result(site: str, label: str, result: dict, max_sample: int = 220) -> None:
    """Pretty-print one probe result on a single line."""
    errors = result.get("errors") or []
    if errors:
        error_message = (errors[0].get("message") or "").split("@", 1)[0]
        print(f"  [{site}] {label:55s}  FAIL  {error_message[:max_sample]}")
        return
    data = result.get("data") or {}
    # Best-effort first sample: walk one level, grab nodes[0] or the first scalar.
    top_key = next(iter(data), None)
    top_value = data.get(top_key) if top_key else None
    sample = None
    if isinstance(top_value, dict):
        node_list = top_value.get("nodes")
        if isinstance(node_list, list) and node_list:
            sample = node_list[0]
        elif isinstance(top_value, dict):
            sample = top_value
    elif isinstance(top_value, list) and top_value:
        sample = top_value[0]
    sample_str = json.dumps(sample) if sample is not None else "(empty)"
    if len(sample_str) > max_sample:
        sample_str = sample_str[:max_sample] + "..."
    print(f"  [{site}] {label:55s}  OK    {sample_str}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Probe Tableau Metadata API fields.")
    parser.add_argument("--site", default="", help="Site key from config.json (default: every site).")
    parser.add_argument("--query", help="Single GraphQL query string.")
    parser.add_argument("--label", help="Label for the inline --query.")
    parser.add_argument("--queries-file", help="Path to a JSON file: [{label, query}, ...].")
    args = parser.parse_args()

    cfg = json.loads(CONFIG_PATH.read_text())
    sites = cfg.get("sites") or {}
    if args.site:
        if args.site not in sites:
            print(f"site {args.site!r} not in config (known: {sorted(sites)})", file=sys.stderr)
            return 2
        sites = {args.site: sites[args.site]}

    probes = _load_queries(args)

    for site_name in sites:
        server, auth = signin_for_site(cfg, site_name)
        with server.auth.sign_in(auth):
            for label, query in probes:
                try:
                    result = query_with_retry(server, auth, query, variables=None)
                    _print_result(site_name, label, result)
                except Exception as exc:
                    print(f"  [{site_name}] {label:55s}  EXCEPT  {str(exc)[:120]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
