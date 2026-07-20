"""Local-only HTTP server for the viewer UI and the inventory job API.

The server binds to loopback (127.0.0.1) only and protects every API
endpoint with a random per-session token, supplied either as a
``?token=...`` query argument or an ``X-Auth-Token`` header. The only
unauthenticated routes are the ``/health`` liveness probe, the
``/api/version`` build stamp, and the static UI assets. The viewer page
reads its token from the initial URL and caches it in sessionStorage for
later API calls. POST requests additionally validate the Origin header to
block cross-site request forgery from other pages the browser has open.

Usage:
    python -m src.viewer_server [--port 8765] [--no-browser]

At startup the server prints the full URL (including the token) to stdout
and opens the browser unless ``--no-browser`` is given. ``--token`` can
override the generated token, e.g. to keep a stable URL across restarts
during development.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
VIEWER_DIR = ROOT / "viewer"
OUTPUT_DIR = ROOT / "output"
JOBS_DIR = OUTPUT_DIR / ".jobs"
HISTORY_FILE = OUTPUT_DIR / ".jobs_history.json"
CONFIG_PATH = ROOT / "config.json"

# Tools the Run tab can launch. Each entry:
#   module          — python -m <module>
#   label           — UI display name
#   args            — ordered list of {name, type, flag, required, help}
#                     type: "site" | "checkbox" | "text" | "file" | "select"
#   estimate_min    — rough wall-clock estimate so the UI can show "this
#                     usually takes ~N minutes" (clients can also fall back
#                     to the previous-run duration from history)
TOOLS = {
    "inventory": {
        "module": "src.main",
        "label": "Inventory (asset → datasource → table)",
        "args": [
            {"name": "site", "type": "site", "flag": "--site", "required": True},
            {"name": "xml_fallback", "type": "checkbox", "flag": "--xml-fallback",
             "help": "Supplement empty/partial lineage by downloading workbook XML (adds ~30 min on full site)."},
            {"name": "names_csv", "type": "text", "flag": "--names-csv",
             "help": "Path to a CSV scoping to specific workbooks/datasources."},
        ],
        "estimate_min": 20,
    },
    "downstream": {
        "module": "src.downstream",
        "label": "Downstream impact of a specific table",
        "args": [
            {"name": "site", "type": "site", "flag": "--site", "required": True},
            {"name": "database", "type": "text", "flag": "--database", "required": True},
            {"name": "schema", "type": "text", "flag": "--schema", "required": True},
            {"name": "table", "type": "text", "flag": "--table", "required": True},
            {"name": "connection_type", "type": "text", "flag": "--connection-type",
             "help": "redshift, snowflake, bigquery, postgres, etc."},
        ],
        "estimate_min": 2,
    },
    "sheets": {
        "module": "src.sheets_inventory",
        "label": "Sheets + dashboards inventory (with is_visible)",
        "args": [
            {"name": "site", "type": "site", "flag": "--site", "required": True},
            {"name": "no_visibility", "type": "checkbox", "flag": "--no-visibility",
             "help": "Skip the workbook XML pass that derives is_visible (~20 min faster)."},
            {"name": "names_csv", "type": "text", "flag": "--names-csv"},
        ],
        "estimate_min": 26,
    },
    "fields": {
        "module": "src.fields_inventory",
        "label": "Fields + calc-field formulas inventory",
        "args": [
            {"name": "site", "type": "site", "flag": "--site", "required": True},
            {"name": "sheet_fields_csv", "type": "text", "flag": "--sheet-fields-csv",
             "help": "Path to tableau_sheet_fields_*.csv (auto-picks latest if omitted)."},
            {"name": "no_resume", "type": "checkbox", "flag": "--no-resume"},
        ],
        "estimate_min": 30,
    },
    "table_dashboards": {
        "module": "src.table_dashboards",
        "label": "Table → dashboards / workbooks / sheets (Metadata API)",
        "args": [
            {"name": "site", "type": "site", "flag": "--site", "required": True},
            {"name": "table", "type": "text", "flag": "--table", "required": True,
             "help": "Exact table name (e.g. rpt_braze_pp__referrals_campaigns_results)"},
            {"name": "schema", "type": "text", "flag": "--schema",
             "help": "Optional. Disambiguates same-name tables across schemas."},
            {"name": "database", "type": "text", "flag": "--database",
             "help": "Optional. Disambiguates same-name tables across databases."},
            {"name": "connection_type", "type": "text", "flag": "--connection-type",
             "help": "Optional. e.g. redshift / snowflake / athena — disambiguates same-name replicas across engines."},
        ],
        "estimate_min": 0,
    },
    "connection_inventory": {
        "module": "src.connection_inventory",
        "label": "Connection-scoped inventory (from CSVs; XML chain inference)",
        "args": [
            {"name": "site", "type": "site", "flag": "--site", "required": True},
            {"name": "connection", "type": "text", "flag": "--connection", "required": True,
             "help": "Substring match against connection_type. Follows PDS chains via "
                     "the cached XML lineage — catches workbooks the API didn't index."},
        ],
        "estimate_min": 1,
    },
    "connection_inventory_api": {
        "module": "src.connection_inventory_api",
        "label": "Connection-scoped inventory (live Metadata API — fresher, no XML needed)",
        "args": [
            {"name": "site", "type": "site", "flag": "--site", "required": True},
            {"name": "connection", "type": "text", "flag": "--connection", "required": True,
             "help": "Exact connectionType (athena, redshift, snowflake, bigquery, mysql, ...). "
                     "Queries databasesConnection(connectionTypeWithin) directly."},
        ],
        "estimate_min": 1,
    },
    "parameters": {
        "module": "src.parameters_inventory",
        "label": "Parameters inventory (from cached XMLs)",
        "args": [
            {"name": "site", "type": "site", "flag": "--site", "required": True},
            {"name": "no_server", "type": "checkbox", "flag": "--no-server",
             "help": "Skip server lookup; emit rows with empty luid/project_path. Faster."},
        ],
        "estimate_min": 2,
    },
    "field_lineage": {
        "module": "src.field_lineage",
        "label": "Field lineage (join fields × field_columns × sheets)",
        "args": [
            {"name": "fields", "type": "text", "flag": "--fields",
             "help": "Path to tableau_fields_*.csv (auto-picks freshest if omitted)."},
            {"name": "field_columns", "type": "text", "flag": "--field-columns",
             "help": "Path to tableau_field_columns_*.csv."},
            {"name": "sheet_fields", "type": "text", "flag": "--sheet-fields",
             "help": "Path to tableau_sheet_fields_*.csv."},
            {"name": "sheets", "type": "text", "flag": "--sheets",
             "help": "Path to tableau_sheets_*.csv."},
        ],
        "estimate_min": 1,
    },
    "parse_workbook": {
        "module": "src.parse_workbook_xml",
        "label": "Workbook/datasource XML + filter inventory",
        "args": [
            {"name": "site", "type": "site", "flag": "--site"},
            {"name": "all_workbooks", "type": "checkbox", "flag": "--all-workbooks",
             "help": "Walk every workbook on the site (heavy; ~3 hr sitewide)."},
            {"name": "all_datasources", "type": "checkbox", "flag": "--all-datasources",
             "help": "Walk every published datasource on the site."},
            {"name": "no_filters", "type": "checkbox", "flag": "--no-filters",
             "help": "Skip filter extraction (only emits workbook_xml CSV)."},
            {"name": "workbook_luid", "type": "text", "flag": "--workbook-luid",
             "help": "Target a single workbook by LUID."},
            {"name": "datasource_luid", "type": "text", "flag": "--datasource-luid",
             "help": "Target a single published datasource by LUID."},
            {"name": "names_csv", "type": "text", "flag": "--names-csv",
             "help": "CSV scoping to specific workbooks/datasources."},
            {"name": "file", "type": "text", "flag": "--file",
             "help": "Local .twb/.twbx/.tds/.tdsx path (skips download)."},
        ],
        "estimate_min": 3,
    },
}


# --------------------------------------------------------------------------- #
# Table disambiguation + job state
# --------------------------------------------------------------------------- #

def _disambiguate_tables(site: str, table_name: str) -> dict:
    """Look up every databaseTables match for `table_name` on the given site.

    Returns a dict with a "matches" list carrying the database, schema, and
    connection_type of each match, so the UI can prompt the user when the same
    table name exists across multiple engines (e.g. a redshift + snowflake
    replica).
    """
    import json as _json
    config = _json.loads(CONFIG_PATH.read_text())
    # Import here to avoid pulling Tableau Server Client into the module-load
    # path for unrelated requests.
    from src.tableau_client import safe_signin, signin_for_site, query_with_retry
    server, auth = signin_for_site(config, site)
    matches: list[dict] = []
    with safe_signin(server, auth):
        query = """
        query($name: String!) {
          databaseTables(filter: {name: $name}) {
            id
            name
            fullName
            schema
            database { name connectionType }
          }
        }
        """
        response = query_with_retry(server, auth, query, {"name": table_name})
        for table_node in (response.get("data") or {}).get("databaseTables") or []:
            database_node = table_node.get("database") or {}
            matches.append({
                "table_id": table_node.get("id") or "",
                "table_name": table_node.get("name") or "",
                "schema": table_node.get("schema") or "",
                "database": database_node.get("name") or "",
                "connection_type": (database_node.get("connectionType") or "").lower(),
                "full_name": table_node.get("fullName") or "",
            })
    return {"site": site, "table": table_name, "matches": matches}


class JobManager:
    """Tracks running jobs, their per-job log files, and a history of completed
    jobs.

    Each launched tool runs as a subprocess whose stdout/stderr stream to a log
    file under output/.jobs/. Completed jobs are appended to an on-disk history
    (JSON under output/) so previous-run durations survive server restarts,
    which powers the Run tab's "last run took X" hint.
    """

    def __init__(self) -> None:
        self.jobs: dict[str, dict] = {}
        self.history: list[dict] = self._load_history()
        self._lock = threading.Lock()

    def _load_history(self) -> list[dict]:
        if HISTORY_FILE.exists():
            try:
                data = json.loads(HISTORY_FILE.read_text())
                if isinstance(data, list):
                    return data
            except Exception:
                pass
        return []

    def _save_history(self) -> None:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        HISTORY_FILE.write_text(json.dumps(self.history, indent=2))

    def start(self, tool: str, args: dict) -> str:
        """Launch `tool` as a subprocess and return its generated job id.

        The command line is assembled from the tool's arg specs in TOOLS:
        checkbox args contribute their flag only when truthy, all other
        populated args contribute their flag followed by the stringified value.
        """
        if tool not in TOOLS:
            raise ValueError(f"unknown tool: {tool}")
        command = [sys.executable, "-m", TOOLS[tool]["module"]]
        for arg_spec in TOOLS[tool]["args"]:
            value = args.get(arg_spec["name"])
            if value is None or value == "":
                continue
            if arg_spec["type"] == "checkbox":
                if value:
                    command.append(arg_spec["flag"])
            else:
                command.extend([arg_spec["flag"], str(value)])

        job_id = secrets.token_urlsafe(8)
        JOBS_DIR.mkdir(parents=True, exist_ok=True)
        log_path = JOBS_DIR / f"{job_id}.log"
        # buffering=1 is line-buffered, so polling clients see fresh output
        # during long runs. Force UTF-8 in the child so it can print non-ASCII
        # names (workbook titles, etc.) to the redirected log — otherwise
        # Windows defaults the child to cp1252 and raises UnicodeEncodeError.
        log_file = log_path.open("w", buffering=1, encoding="utf-8")
        child_env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        process = subprocess.Popen(
            command,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            cwd=str(ROOT),
            env=child_env,
        )
        with self._lock:
            self.jobs[job_id] = {
                "id": job_id,
                "tool": tool,
                "args": args,
                "cmd": " ".join(command),
                "started_at": time.time(),
                "ended_at": None,
                "returncode": None,
                "log_path": str(log_path),
                "_process": process,
                "_log_fp": log_file,
            }
        threading.Thread(target=self._watch, args=(job_id,), daemon=True).start()
        return job_id

    def _watch(self, job_id: str) -> None:
        """Block until the job's subprocess exits, then finalize its state.

        Runs on a daemon thread per job. On exit it closes the log file,
        records the end time and return code, and prepends a serializable copy
        to the history (without the live process/file handles).
        """
        job = self.jobs[job_id]
        return_code = job["_process"].wait()
        with self._lock:
            try:
                job["_log_fp"].close()
            except Exception:
                pass
            job["ended_at"] = time.time()
            job["returncode"] = return_code
            # Slim copy for history (drop the un-serializable process refs).
            self.history.insert(0, {
                "id": job_id, "tool": job["tool"], "args": job["args"],
                "started_at": job["started_at"], "ended_at": job["ended_at"],
                "returncode": return_code, "log_path": job["log_path"],
                "_cancelled": bool(job.get("_cancelled", False)),
            })
            self.history = self.history[:50]
            self._save_history()

    def _public(self, job: dict) -> dict:
        """Drop non-serializable fields and compute status."""
        if job.get("ended_at") is None:
            status = "running"
        elif job.get("_cancelled"):
            status = "cancelled"
        elif (job.get("returncode") or 0) == 0:
            status = "done"
        else:
            status = "failed"
        return {
            "id": job["id"], "tool": job["tool"], "args": job.get("args", {}),
            "started_at": job["started_at"], "ended_at": job["ended_at"],
            "returncode": job["returncode"], "status": status,
            "log_path": job.get("log_path"),
            "cancelled": bool(job.get("_cancelled", False)),
        }

    def cancel(self, job_id: str) -> dict:
        """Stop a running subprocess.

        First asks the process to stop via Popen.terminate(); if it hasn't
        exited within ~2 s, forces it down via Popen.kill(). Both are the
        portable subprocess methods (they work on Windows and macOS). The
        _watch thread observes the exit and writes the history entry; here we
        only mark the job as cancelled so the UI can tell a deliberate cancel
        apart from a real failure.

        Returns the public job state after cancelling. Errors raise ValueError.
        """
        with self._lock:
            job = self.jobs.get(job_id)
        if job is None:
            raise ValueError(f"no such running job: {job_id}")
        if job.get("ended_at") is not None:
            raise ValueError(f"job already ended: {job_id}")
        process = job.get("_process")
        if process is None:
            raise ValueError(f"job has no subprocess handle: {job_id}")
        with self._lock:
            job["_cancelled"] = True
        try:
            process.terminate()
        except Exception:
            pass
        # Give it a couple seconds to exit cleanly; if not, force it down.
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except Exception:
                pass
            try:
                process.wait(timeout=2)
            except Exception:
                pass
        return self._public(job)

    def status(self, job_id: str) -> dict | None:
        """Return the public state of a job (live or historical), or None."""
        with self._lock:
            if job_id in self.jobs:
                return self._public(self.jobs[job_id])
            for history_entry in self.history:
                if history_entry["id"] == job_id:
                    return self._public(history_entry)
        return None

    def list_recent(self, limit: int = 50) -> list[dict]:
        """Return public state for live jobs followed by history, de-duplicated.

        Live jobs come first; history entries whose ids already appeared as
        live jobs are skipped so each job shows up once.
        """
        with self._lock:
            seen_ids = set()
            results = []
            for active_job in list(self.jobs.values()):
                results.append(self._public(active_job))
                seen_ids.add(active_job["id"])
            for history_entry in self.history:
                if history_entry["id"] in seen_ids:
                    continue
                results.append(self._public(history_entry))
            return results[:limit]

    def log(self, job_id: str) -> str:
        """Return the current contents of a job's log file (empty if missing)."""
        log_path = JOBS_DIR / f"{job_id}.log"
        if log_path.exists():
            try:
                return log_path.read_text(errors="replace")
            except Exception:
                pass
        return ""


# --------------------------------------------------------------------------- #
# HTTP handler factory
# --------------------------------------------------------------------------- #

def make_handler(token: str, jobs: JobManager):
    """Return a BaseHTTPRequestHandler subclass closed over `token` + `jobs`."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:  # quieter default log
            sys.stderr.write("  " + (fmt % args) + "\n")

        # --- security ---
        def _check_origin(self) -> bool:
            origin = self.headers.get("Origin", "")
            if not origin:
                return True  # same-origin requests usually omit Origin
            return origin.startswith(("http://127.0.0.1:", "http://localhost:"))

        def _check_token(self) -> bool:
            parsed = urlparse(self.path)
            query_params = parse_qs(parsed.query)
            provided_token = query_params.get("token", [""])[0] or self.headers.get("X-Auth-Token", "")
            return provided_token == token

        # --- response helpers ---
        def _json(self, status: int, payload) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _static(self, rel: str) -> None:
            file_path = (VIEWER_DIR / rel).resolve()
            # Reject paths that escape VIEWER_DIR (path traversal) or don't exist.
            if not str(file_path).startswith(str(VIEWER_DIR.resolve())) or not file_path.is_file():
                return self._json(404, {"error": "not found"})
            content_type, _ = mimetypes.guess_type(str(file_path))
            content_type = content_type or "application/octet-stream"
            data = file_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        # --- routes ---
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            # Public (no token required): liveness probe + static UI assets.
            # The HTML/JS shell carries no Tableau data; the actual data lives
            # under /api/* and is token-checked below. Browsers only carry
            # query strings on the initial URL; relative script-tag requests
            # ('/lib/papaparse.min.js') don't auto-propagate ?token=, so
            # token-checking static assets would 401 every page load.
            if path in ("/health", "/api/health"):
                return self._json(200, {"status": "ok", "version": 1})
            # Build-stamp endpoint. Unauthenticated like /health — it's the
            # first thing the viewer fetches on load so the user can confirm
            # they're looking at the latest checked-in code (SHA + date).
            if path == "/api/version":
                def _git(*a: str) -> str:
                    try:
                        return subprocess.check_output(
                            ["git", *a], cwd=str(ROOT), stderr=subprocess.DEVNULL, timeout=2
                        ).decode().strip()
                    except Exception:
                        return ""
                short_sha = _git("rev-parse", "--short", "HEAD")
                sha = _git("rev-parse", "HEAD")
                date_iso = _git("log", "-1", "--format=%cI")
                message = _git("log", "-1", "--format=%s")
                branch = _git("rev-parse", "--abbrev-ref", "HEAD")
                status = _git("status", "--porcelain")
                return self._json(200, {
                    "short_sha": short_sha,
                    "sha": sha,
                    "date": date_iso,
                    "message": message,
                    "branch": branch,
                    "dirty": bool(status),
                })
            if path in ("/", "/index.html"):
                return self._static("index.html")
            if path == "/styles.css":
                return self._static("styles.css")
            if path.startswith("/lib/"):
                return self._static(path.lstrip("/"))
            # Everything below is /api/* — requires the token.
            if not self._check_token():
                return self._json(401, {"error": "missing or invalid token"})
            if path == "/api/sites":
                config = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}
                return self._json(200, {
                    "sites": list((config.get("sites") or {}).keys()),
                    "api_version": config.get("api_version", "3.21"),
                })
            if path == "/api/tools":
                return self._json(200, [
                    {"key": tool_key, **{field: field_value for field, field_value in tool_spec.items()
                                         if field in ("label", "args", "estimate_min")}}
                    for tool_key, tool_spec in TOOLS.items()
                ])
            if path == "/api/jobs":
                return self._json(200, jobs.list_recent())
            if path.startswith("/api/jobs/"):
                job_subpath = path[len("/api/jobs/"):]
                if job_subpath.endswith("/log"):
                    job_id = job_subpath[:-len("/log")]
                    return self._json(200, {"log": jobs.log(job_id)})
                return self._json(200, jobs.status(job_subpath) or {"error": "no such job"})
            if path == "/api/disambiguate/tables":
                # Pre-run check used by Q2 (table → dashboards). Returns every
                # databaseTables match for the given name so the UI can prompt
                # when the same table exists across redshift + snowflake etc.
                query_params = parse_qs(parsed.query)
                site = (query_params.get("site") or [""])[0]
                table = (query_params.get("table") or [""])[0]
                if not site or not table:
                    return self._json(400, {"error": "site and table are required"})
                try:
                    return self._json(200, _disambiguate_tables(site, table))
                except Exception as exc:
                    return self._json(500, {"error": str(exc)})
            if path == "/api/outputs":
                csv_files = []
                if OUTPUT_DIR.exists():
                    for csv_path in OUTPUT_DIR.glob("*.csv"):
                        stats = csv_path.stat()
                        csv_files.append({"name": csv_path.name, "size": stats.st_size, "mtime": stats.st_mtime})
                csv_files.sort(key=lambda entry: -entry["mtime"])
                return self._json(200, csv_files)
            if path.startswith("/api/outputs/"):
                filename = path[len("/api/outputs/"):]
                file_path = (OUTPUT_DIR / filename).resolve()
                # Reject paths that escape OUTPUT_DIR (path traversal) or don't exist.
                if not str(file_path).startswith(str(OUTPUT_DIR.resolve())) or not file_path.is_file():
                    return self._json(404, {"error": "no such file"})
                data = file_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            return self._json(404, {"error": "not found"})

        def do_POST(self) -> None:
            if not self._check_token() or not self._check_origin():
                return self._json(401, {"error": "unauthorized"})
            content_length = int(self.headers.get("Content-Length", "0"))
            try:
                body = json.loads(self.rfile.read(content_length)) if content_length else {}
            except Exception:
                return self._json(400, {"error": "invalid JSON body"})
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/api/jobs":
                try:
                    job_id = jobs.start(body.get("tool"), body.get("args") or {})
                    return self._json(200, {"job_id": job_id, "status": jobs.status(job_id)})
                except Exception as exc:
                    return self._json(400, {"error": str(exc)})
            # POST /api/jobs/<job_id>/cancel — terminate a running subprocess.
            if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                job_id = path[len("/api/jobs/"):-len("/cancel")]
                try:
                    return self._json(200, jobs.cancel(job_id))
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                except Exception as exc:
                    return self._json(500, {"error": str(exc)})
            return self._json(404, {"error": "not found"})

    return Handler


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1",
                        help="Bind address. ANYTHING OTHER THAN 127.0.0.1 exposes the server "
                             "beyond localhost — only do this on a trusted network.")
    parser.add_argument("--token", default=None,
                        help="Override the session token (default: random 32-byte URL-safe).")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    token = args.token or secrets.token_urlsafe(32)
    jobs = JobManager()
    handler = make_handler(token, jobs)
    httpd = ThreadingHTTPServer((args.host, args.port), handler)

    url = f"http://{args.host}:{args.port}/?token={token}"
    print(
        "\n  Tableau Metadata Viewer — local server\n"
        f"  URL:     {url}\n"
        f"  Bound:   {args.host}:{args.port}  (loopback only — safe for single-user dev)\n"
        f"  Token:   {token}\n"
        f"  Tools:   {', '.join(TOOLS.keys())}\n"
        "  Ctrl+C to stop.\n",
        flush=True,
    )
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
    return 0


if __name__ == "__main__":
    sys.exit(main())
