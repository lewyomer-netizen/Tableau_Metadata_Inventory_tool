---
name: tableau-api-probe
description: Run a Tableau Metadata API GraphQL query (or a batch of them) against the configured site(s) to verify which fields exist before adding them to inventory queries. Invoke whenever you're about to write a query that uses an unfamiliar field or fragment — Tableau's schema varies by API version and tenant, so probe-before-code beats getting a Validation error at runtime. Also useful for ad-hoc lineage questions ("does this field expose downstreamWorkbooks?").
---

# Tableau API Probe

Defensive scouting for the Metadata API. Each probe is a small GraphQL
query you want to verify works on the live site; the tool prints OK/FAIL
with a sample of the response so you can confirm the shape before writing
a real query in `src/main.py` / `src/sheets_inventory.py` / etc.

## When invoked, do this

### 1. Identify what you're verifying
- A single field on a known type (`Sheet.isHidden`? does it exist?)
- A new fragment on an interface (`... on CombinedField { dataType }`)
- An entire connection's structure (`fieldsConnection { totalCount nodes { ... } }`)
- A new filter argument (`databaseTables(filter: { schema: "..." })`)

### 2. Compose the query
Wrap it in a minimal selection — small queries probe faster and avoid
node-limit noise. Use `first: 1` on connections.

### 3. Run
Run with the virtualenv active (`python -m venv .venv`; then
`source .venv/bin/activate` on macOS/Linux or `.venv\Scripts\activate` on
Windows; `pip install -r requirements.txt`).

**Single inline query:**
```
python -m src.probe --site oldSite \
  --label "Sheet.isHidden" \
  --query 'query { sheetsConnection(first:1) { nodes { id name isHidden } } }'
```

**Batch (preferred when adding several at once):**
Write a small JSON file like `probes/sheets_visibility.json`:
```json
[
  {"label": "Sheet.isHidden",          "query": "query { sheetsConnection(first:1) { nodes { id name isHidden } } }"},
  {"label": "Sheet.published",         "query": "query { sheetsConnection(first:1) { nodes { id name published } } }"},
  {"label": "Sheet.path",              "query": "query { sheetsConnection(first:1) { nodes { id name path } } }"}
]
```

Then:
```
python -m src.probe --site oldSite --queries-file probes/sheets_visibility.json
```

Omit `--site` to probe all sites in `config.json`.

### 4. Interpret the output

Each line is one of:
- `OK  <sample-json>` — the field exists; sample shows actual shape on the
  live site. Use this to confirm types (string vs. int, nullable, etc.).
- `FAIL <message>` — typically `Validation error (FieldUndefined)` or
  `Validation error (WrongType)`. The field name is wrong, the type doesn't
  exist on the parent, or your fragment is on the wrong type.
- `EXCEPT <message>` — network / auth failure. The query never reached
  the validator.

### 5. Report findings
- Confirmed available fields (with type hints from the sample).
- Confirmed unavailable fields (so we know to look for alternatives or
  fall back to XML parsing).

## Notes / gotchas

- **Inline fragment names** must match the GraphQL concrete type exactly.
  E.g., `BinField` not `Bin`. When unsure, query `__typename` first to see
  what the API returns:
    `query { fieldsConnection(first:5) { nodes { __typename } } }`
- **Filter arguments** are case-sensitive: `filter: {luid: "..."}` works,
  `filter: {LUID: "..."}` does not.
- **`fieldsConnection` totalCount = 90 756** on oldSite — connections can be
  large; always use `first: 1` (or `first: 5`) when probing.
- Probe is read-only (only runs GraphQL queries, never mutations).

## When NOT to invoke this skill

- If you've already verified the field works in another probe within the
  same session, no need to re-probe.
- For schema documentation you need first: the official reference is
  `https://help.tableau.com/current/api/metadata_api/en-us/reference/` —
  docs may lag the actual server, in which case probe is the source of
  truth.
