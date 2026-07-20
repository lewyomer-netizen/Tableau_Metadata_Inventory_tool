"""Shared Tableau Cloud client helpers for the inventory tools.

Used by `src.main`, `src.sheets_inventory`, `src.fields_inventory`,
`src.probe`. Provides:

  * `signin_for_site(cfg, site)` — load the right entry from config.json, build
    auth + server, return them (caller signs in)
  * `query_with_retry(server, auth, query, variables)` — network-level retry
    PLUS auth-refresh on 401. Re-signs in once when Tableau Cloud's session
    times out mid-run (we saw this on a 30+ min `--xml-fallback` run).
  * `paginate_adaptive(server, auth, query, conn_key, page_size)` — paginates
    a *Connection field, halves page size on `nodeLimitExceeded`, aborts on
    other GraphQL errors.
  * `query_one(server, auth, query, variables, label)` — single-item fetch
    that logs errors and returns None on failure (so callers can keep going
    when one DS / one sheet errors out).

These are extracted from the original implementation in `src.main` so all
tools share the same defensive query pipeline. The functions here are
intended to be drop-in replacements: callers pass `auth` alongside `server`
where they previously only passed `server`.
"""
from __future__ import annotations

import json
import sys
import time
from contextlib import contextmanager

import tableauserverclient as TSC


# --------------------------------------------------------------------------- #
# Sign-in
# --------------------------------------------------------------------------- #

def _is_auth_error(exc: Exception) -> bool:
    """True when the exception message indicates an auth/session failure."""
    message = str(exc)
    return "401" in message or "Unauthorized" in message or "Sign In" in message


@contextmanager
def safe_signin(server, auth):
    """Like `server.auth.sign_in(auth)` as a context manager, but swallows
    sign-out failures on exit. Long-running runs outlast Tableau Cloud's
    session timeout (~45 min); when the session has already expired by the
    time we exit, the implicit sign_out 401s and unhelpfully raises,
    discarding all in-memory results. Swallow that specific failure so the
    CSV writes downstream still happen.
    """
    signin_cm = server.auth.sign_in(auth)
    signin_cm.__enter__()
    try:
        yield
    finally:
        try:
            signin_cm.__exit__(None, None, None)
        except Exception as exc:
            if _is_auth_error(exc):
                print(
                    f"warning: sign-out failed (session likely expired): {exc}",
                    file=sys.stderr, flush=True,
                )
            else:
                raise


def signin_for_site(cfg: dict, site_name: str):
    """Build (server, auth) for the given site key. Caller does the sign-in:

        with server.auth.sign_in(auth):
            ... do work ...

    For long-running tasks, use `safe_signin(server, auth)` instead so a
    sign-out 401 on context exit doesn't discard in-memory results.
    """
    sites = cfg.get("sites") or {}
    if site_name not in sites:
        raise ValueError(
            f"site {site_name!r} not in config.json (known: {sorted(sites.keys())})"
        )
    site_cfg = sites[site_name]
    api_version = cfg.get("api_version", "3.21")
    auth = TSC.PersonalAccessTokenAuth(
        site_cfg["pat_name"],
        site_cfg["pat_secret"],
        site_cfg["site_content_url"],
    )
    server = TSC.Server(site_cfg["server_url"])
    server.version = api_version
    return server, auth


# --------------------------------------------------------------------------- #
# Query primitives (with retry + auth refresh)
# --------------------------------------------------------------------------- #

def _looks_like_auth_failure(err: Exception) -> bool:
    """Tableau Cloud's metadata endpoint returns a JSON 401 body, which TSC
    raises as `NonXMLResponseError`. We also catch by message substring to
    be resilient to TSC version changes.
    """
    message = str(err) or ""
    error_class = err.__class__.__name__
    return (
        error_class == "NonXMLResponseError"
        or '"status":401' in message
        or "Unauthorized" in message
        or "401002" in message  # Tableau's specific code for invalid auth
    )


def query_with_retry(
    server,
    auth,
    query: str,
    variables: dict | None = None,
    max_attempts: int = 3,
) -> dict:
    """Run a Metadata API GraphQL query with retry + auth refresh.

    On a network-level exception:
      * If it looks like an auth failure (401 / NonXMLResponseError), call
        `server.auth.sign_in(auth)` once to refresh the session, then retry
        the original query immediately (no backoff — the issue is the
        token, not the network).
      * Otherwise, exponential backoff (2s, 4s, 8s) up to max_attempts.

    Returns the raw GraphQL result (caller inspects `errors` for query-level
    errors). Raises the last exception if all attempts fail.
    """
    last_err: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return server.metadata.query(query, variables=variables)
        except Exception as exc:
            last_err = exc
            if _looks_like_auth_failure(exc) and attempt < max_attempts:
                print(
                    "  session expired (401); re-signing in and retrying...",
                    file=sys.stderr,
                )
                try:
                    server.auth.sign_in(auth)
                    continue  # immediate retry, no backoff
                except Exception as resign_in_err:
                    print(f"  re-sign-in failed: {resign_in_err}", file=sys.stderr)
                    last_err = resign_in_err
            if attempt < max_attempts:
                wait_seconds = 2 ** attempt
                print(
                    f"  retry {attempt}/{max_attempts} after {wait_seconds}s: {exc}",
                    file=sys.stderr,
                )
                time.sleep(wait_seconds)
    raise last_err  # type: ignore[misc]


def query_one(
    server,
    auth,
    query: str,
    variables: dict,
    label: str,
) -> dict | None:
    """Single-item fetch. Logs and returns None on GraphQL `errors` so callers
    can continue the run when one item misbehaves. Network failures still
    raise (caller can choose to catch).
    """
    result = query_with_retry(server, auth, query, variables)
    errors = result.get("errors") or []
    if errors:
        print(f"  [{label}] errors for {variables}: {errors}", file=sys.stderr)
        return None
    return result.get("data") or {}


# --------------------------------------------------------------------------- #
# Adaptive paginated fetch
# --------------------------------------------------------------------------- #

def _is_node_limit(errors) -> bool:
    if not errors:
        return False
    errors_text = json.dumps(errors).lower()
    return any(marker in errors_text for marker in ("nodelimit", "node limit", "complexity", "exceeded"))


def paginate_adaptive(
    server,
    auth,
    query: str,
    conn_key: str,
    initial_page: int = 50,
    min_page: int = 1,
):
    """Yield nodes from a `<thing>Connection` paginated GraphQL field.

    Adaptive page size: when the server complains about node limits (deep
    nesting + too many siblings), halves the page size and retries the same
    cursor. On other GraphQL errors, raises (so callers see them rather than
    silently losing data). Auth-refresh inherited from `query_with_retry`.

    The query must declare `$first: Int!` and `$after: String` variables and
    return `pageInfo { hasNextPage endCursor } nodes { ... }` under
    `data.<conn_key>`.
    """
    cursor: str | None = None
    page_size = initial_page
    while True:
        response = query_with_retry(
            server, auth, query, {"first": page_size, "after": cursor}
        )
        errors = response.get("errors") or []
        if errors:
            if _is_node_limit(errors) and page_size > min_page:
                page_size = max(min_page, page_size // 2)
                print(
                    f"  [{conn_key}] node limit; retrying same cursor at page_size={page_size}",
                    file=sys.stderr,
                )
                continue
            raise RuntimeError(f"[{conn_key}] non-recoverable errors: {errors}")
        connection = (response.get("data") or {}).get(conn_key) or {}
        for node in connection.get("nodes") or []:
            yield node
        page_info = connection.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return
        cursor = page_info.get("endCursor")
