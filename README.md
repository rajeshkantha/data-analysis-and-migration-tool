# SF Org Analyzer

Compares a **source** and a **target** Salesforce org and reports what is already in the target and what is missing or wrongly migrated: parents, children under matched parents, Files and Attachments (Phase 1, read-only). Phase 2 then fixes the target from that analysis, after you review the plan. See [docs/DESIGN.md](docs/DESIGN.md) for the full design.

## Run with Docker

```bash
cp .env.example .env        # then fill in SF_OAUTH_CLIENT_ID if you use "Log in with Salesforce"
docker compose up -d --build
```

Open http://localhost:8000. Data (app.db, per-run databases, exports, the generated encryption key) lives in the `appdata` volume.

```bash
docker compose logs -f      # follow the logs
docker compose down         # stop (data is kept)
docker compose down -v      # stop and delete all data
```

## Run locally

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt   # Windows; use .venv/bin/pip elsewhere
.venv/Scripts/python -m app                      # http://localhost:8000
```

Tests (no live org needed): `pip install pytest httpx` then `python -m pytest`.

## Connecting orgs (design section 5)

Each org connection uses one of two methods:

| Method | Needs in the client org | Setup |
|---|---|---|
| **Log in with Salesforce** (Web Server + PKCE) | Nothing | One Connected App in *our* org: callback `http://localhost:8000/oauth/callback`, scopes `api` and `refresh_token, offline_access`, PKCE required, "Require Secret for Web Server Flow" unticked. Put its Consumer Key in `.env` as `SF_OAUTH_CLIENT_ID`. |
| **Client Credentials** | An External Client App with the Client Credentials flow and a read-only **Run As** user | Enter the org's My Domain URL, Consumer Key and Consumer Secret on the Orgs page. |

Consumer Secrets and refresh tokens are encrypted with Fernet (`APP_SECRET_KEY`, or a key generated into the data folder).

## Using it

1. **Projects** → create a project.
2. **Orgs** → connect the Source and Target orgs; "Test connection" shows org name, Id, sandbox/production and user.
3. **Id fields** → set the Reference Id (S1) and External Id (S2) fields per object, or import `id_fields.json`. The pipeline page also asks for them when a step needs them.
4. **Pipelines** → start from a template (Account + Contacts, Account + Files, or both) or build one. Strategies are written one per line, in fallback order:
   ```
   REFERENCE_ID                      S1, fields from Id field config
   EXTERNAL_ID                       S2, fields from Id field config
   FIELDS: Name, BillingCountry      S3/S4 single or composite key
   CHECKSUM | METADATA               Files and Attachments steps
   ```
   "Preview key" shows 10 sample keys from each org; "Check against orgs" verifies fields and fill rates.
5. **Run analysis** → progress and log update live; a run can be cancelled and resumed.
6. **Report** → per-step counts (with changes since the previous run), per-parent drill-down, gap and match lists, and CSV/XLSX exports (`gaps_*.csv` is the Phase 2 input; `matches_*.csv` is the Id cross-reference).
7. **Plan fixes (Phase 2)** → from a completed run's report. Planning is read-only and lists every change: create missing records/files/attachments, re-parent records migrated under the wrong parent (`WRONG_PARENT`), and link files that exist but are not linked. Duplicates and blank keys go to manual review.
8. **Apply** → pick the kinds of fix, confirm (type the org name for production). Every change is logged; failed ones can be retried, and a verification analysis runs afterwards. **Roll back** undoes exactly what the fix applied.

Phase 2 writes with the optional **Target — write access** connection on the Orgs page (falls back to the Target connection), and only to the target org. See [docs/DESIGN.md §16](docs/DESIGN.md).
