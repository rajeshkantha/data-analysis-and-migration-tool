# Salesforce Org Data Analyzer & Migrator — Design Document

|                             |                                                                                        |
| --------------------------- | -------------------------------------------------------------------------------------- |
| **Status**            | Draft v0.1 — for review                                                               |
| **Date**              | 2026-12-16                                                                             |
| **Scope of this doc** | Phase 1 (Analysis) and Phase 2 (Fixes from the analysis output, §16)                    |
| **Stack**             | Python 3.11+ · FastAPI · Jinja2 + HTMX · SQLite · simple-salesforce / Bulk API 2.0 |

---

## 1. Problem & Goal

We have two Salesforce orgs:

- **Source org** (e.g. Org 1): where the data comes from.
- **Target org** (e.g. Org 2): where the data should end up, which may already hold part of it from an earlier migration.

Before we migrate anything we need to know **what is already in the target and what is missing**, at the parent level and at the child level:

> "Org 1 has 100 Accounts. 90 exist in Org 2, 10 do not. For the 90 that exist: Contacts 450/500 matched, Files 1,200/1,310 matched, Attachments 80/80 matched."

The tool does this in two phases:

| Phase             | Mode               | Writes to Salesforce? | Output                                                        |
| ----------------- | ------------------ | --------------------- | ------------------------------------------------------------- |
| **Phase 1** | **Analysis** | ❌ Never (read-only)  | Match report + gap lists (CSV/Excel)                          |
| Phase 2           | Fix                | ✅ Target org only    | Fixes what the analysis found: creates missing records/files, re-parents wrongly linked records, adds missing file links (§16) |

**Phase 1 ships only analysis.** It is read-only, so it is safe to run against production.

---

## 2. Phase 1 Scope

### In scope

1. Run a simple Python web server locally: `python -m app` → http://localhost:8000.
2. Create **Projects**, and connect a **Source** and a **Target** Salesforce org to each one.
3. Create **Pipelines** inside a project. A pipeline is an ordered set of object comparisons, e.g. *Account → Contact → Files → Attachments*.
4. Configure a **match key** for each object. Options are in §6.
5. **Run** a pipeline in *Analysis* mode, which:
   - matches parent records between the orgs,
   - matches child records **only under matched parents**,
   - matches files (**ContentVersion / ContentDocumentLink**) and legacy **Attachments** for each parent.
6. View the **report**: summary counts, drill-down per parent, and the list of unmatched records.
7. **Export** gap lists to CSV/Excel. Phase 2 uses these lists as input.

### Out of scope for Phase 1

- Creating, updating or deleting any records.
- Field-by-field value diffs. This is optional and kept for Phase 1.5 (§11).
- Multi-user accounts, roles and hosting. Phase 1 runs on one machine.
- Scheduling and automatic re-runs.

---

## 3. Core Concepts (Domain Model)

```
Project  ──┬── Org Connection (role = SOURCE)
           ├── Org Connection (role = TARGET)
           └── Pipeline ──┬── Step 1: Account          (root object)
                          ├── Step 2: Contact          (child of Step 1, via AccountId)
                          ├── Step 3: Files            (child of Step 1, via ContentDocumentLink)
                          ├── Step 4: Attachments      (child of Step 1, via ParentId)
                          └── Run (many) ── Step Results ── Record Matches
```

| Concept                  | What it is                                                                                                                                                                                   |
| ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Project**        | A container for one migration engagement, e.g. "Showpad – EU org consolidation".                                                                                                            |
| **Org Connection** | An authenticated link to one Salesforce org. It has the role `SOURCE` or `TARGET` within the project.                                                                                    |
| **Pipeline**       | A saved, reusable analysis definition: which objects to compare, in what order, and how to match them. A project can have many pipelines, e.g. "Accounts + Contacts" and "Accounts + Files". |
| **Step**           | One object in the pipeline. It holds the object API name, an optional SOQL `WHERE` filter, a **match strategy**, and an optional **parent step** with its relationship field.  |
| **Run**            | One execution of a pipeline in a mode. Phase 1 has only `ANALYSIS`. Each run keeps its results, so you can compare one run with another later.                                             |
| **Step Result**    | Counts for each step in a run: matched, missing, duplicates and so on.                                                                                                                       |
| **Record Match**   | One row per source record, with its status and the target Id it matched (if any).                                                                                                            |

The reference tool (sf-mcdm) uses a similar idea: plans made of steps, each step being an SObject, an optional SOQL query and a key strategy. We add three things it does not have: a **parent → child step hierarchy**, **file handling**, and an **analysis mode** with reports.

---

## 4. Architecture

```
┌──────────────────────────────── Browser ────────────────────────────────┐
│  Projects · Orgs · Pipeline builder · Run progress · Reports · Export     │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │ HTTP (server-rendered pages + HTMX)
┌───────────────────────────────▼─────────────────────────────────────────┐
│ FastAPI app                                                              │
│  ├─ web/        routes + Jinja2 templates                                │
│  ├─ services/   project, org, pipeline services                          │
│  ├─ engine/     analysis engine (extract → normalise → match → report)   │
│  ├─ sf/         Salesforce client (auth, SOQL, Bulk 2.0, describe)       │
│  └─ worker      background thread pool that runs pipelines               │
└──────────┬──────────────────────────────────────────┬───────────────────┘
           │                                          │
   ┌───────▼────────┐                       ┌─────────▼─────────┐
   │ SQLite app.db  │  metadata + results   │ Salesforce orgs   │
   │ + run_<id>.db  │  extracted key data   │ (REST / Bulk 2.0) │
   └────────────────┘                       └───────────────────┘
```

### Technology choices

| Concern         | Choice                                                                                        | Why                                                                       |
| --------------- | --------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| Web framework   | **FastAPI**                                                                             | Simple, async-friendly, built-in OpenAPI docs for a future API or CLI.    |
| UI              | **Jinja2 templates + HTMX** (+use Tailwind CDN)                                         | No JS build step and no Node.js. The whole project stays Python.          |
| DB              | **SQLite** via **SQLModel** (SQLAlchemy)                                          | Zero setup. Easily holds 100K–1M key rows.                               |
| Salesforce API  | **simple-salesforce** (REST, describe) + **Bulk API 2.0 query** for large objects | 100K Accounts with Bulk 2.0 is a few API calls instead of 50+ REST pages. |
| Background jobs | `concurrent.futures.ThreadPoolExecutor` in-process                                          | Phase 1 is single-user. No Celery or Redis needed.                        |
| Export          | `csv` stdlib + **openpyxl**                                                           | Gap lists for Excel users.                                                |
| Secrets         | **cryptography.Fernet**, with the key in `.env`                                       | Consumer Secrets and refresh tokens are encrypted at rest.                |
| Packaging       | `pyproject.toml`, run with `uv run` or `pip install -e .`                               | Simple.                                                                   |

**Alternative considered:** Streamlit. It is faster for a demo, but it handles multi-page CRUD (projects, pipelines, runs) and background jobs poorly. FastAPI + HTMX stays simple and scales to Phase 2.

---

## 5. Design Options — Connecting to Salesforce

| Option                                                                                  | How                                                                                                                                                                                                                                                                                                                                                    | Pros                                                                                                                                                                                         | Cons                                                                                                                                                                        |
| --------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **A. OAuth 2.0 Client Credentials flow** *(supported)*                          | The user enters the org's My Domain URL, Consumer Key and Consumer Secret. The app POSTs `grant_type=client_credentials` to `https://<mydomain>.my.salesforce.com/services/oauth2/token` and gets an access token.                                                                                                                                 | No browser login and no CLI. Server-to-server, so it suits unattended and long runs. Permissions come from a dedicated **run-as user**, so read-only access is enforced by Salesforce. | Needs an External Client App or Connected App in **each** org, with the flow enabled and a run-as user set. Must use the My Domain URL, not `login.salesforce.com`. |
| **B. OAuth 2.0 Web Server flow + PKCE, one shared Connected App** *(supported)* | We create **one** Connected App in our own org. An "Authorize Org" button redirects to Salesforce login (`login.salesforce.com`, `test.salesforce.com` or a My Domain). The user logs in to the client org and comes back to `localhost:8000/oauth/callback` with a code, which the app exchanges for an access token and a refresh token. | **Nothing to create in the client orgs.** This is the way Workbench, Data Loader and the Salesforce CLI work. The refresh token keeps long runs going.                                 | Runs with the permissions of the person who logged in, so read-only access depends on that user. Orgs that restrict uninstalled connected apps must allow ours (see §5.3). |

**Decision:** the app supports **both A and B**, and each org connection picks one.

- Use **B (Web Server)** when we cannot get an app created in the client's org, or to get started quickly. It only needs someone to log in.
- Use **A (Client Credentials)** when the client's admin can create an app and a read-only integration user. This is the preferred setup for production orgs and for unattended runs.

`sf/auth.py` defines one `AuthProvider` interface (`get_session() → (instance_url, access_token)`) with `ClientCredentialsProvider` and `WebServerOAuthProvider`. The rest of the app does not care which one a connection uses.

**Why B needs no app in the client org but A does:** a Connected App created in one org can be used to log in to **any** org, because Salesforce's login servers are shared. That is how Workbench works without you creating anything. Client Credentials has no login screen, so Salesforce must be told which user to act as. That **Run As** user can only be set on an app inside the target org.

### 5.1 Option A: Client Credentials — org setup (one time, in each org)

1. Setup → **External Client App Manager** → New External Client App. A Connected App also works in older orgs.
2. Enable OAuth. Scopes: `api` (add `refresh_token` only if the org requires it; this flow does not use it).
3. Tick **Enable Client Credentials Flow**.
4. In the app's policies, set **Run As** to an integration user.
   - Phase 1: a **read-only integration user**, e.g. the *Salesforce Integration* licence with "View All" on Account, Contact, ContentDocument/ContentVersion and Attachment, or "View All Data".
   - Phase 2: a separate user with create rights on the target only.
5. Copy the **Consumer Key** and **Consumer Secret**, plus the org's **My Domain URL**.

### 5.2 Option A: how the app uses it

```http
POST https://acme--uat.sandbox.my.salesforce.com/services/oauth2/token
Content-Type: application/x-www-form-urlencoded

grant_type=client_credentials&client_id=<consumer key>&client_secret=<consumer secret>
```

- The response gives `access_token` and `instance_url`. These are passed to simple-salesforce: `Salesforce(instance_url=..., session_id=...)`.
- **No refresh token** comes back. The app caches the access token in memory. When a call returns `401 INVALID_SESSION_ID`, it requests a new token and retries once. This keeps long Bulk runs going.
- **Test connection** requests a token, then calls `/services/oauth2/userinfo` and a `SELECT Id, Name, IsSandbox FROM Organization` query. The UI then shows the org Id, org name, sandbox or production, and the run-as username, so you can confirm you connected the right org with the right user.
- The **Consumer Secret is encrypted** with Fernet before it is stored. It is never shown again in the UI or written to logs.

### 5.3 Option B: Web Server flow — setup (one time, in **our** org only)

1. In our own org (a free Developer Edition is enough), go to Setup → App Manager → **New Connected App**. Use a classic Connected App: an External Client App is local to its own org unless it is packaged, so it cannot log in to other orgs.
2. Enable OAuth. Callback URL: `http://localhost:8000/oauth/callback`. Scopes: `api`, `refresh_token, offline_access`.
3. Tick **Require Proof Key for Code Exchange (PKCE)**. Untick **Require Secret for Web Server Flow**, so that no secret has to ship with the app.
4. Put the Consumer Key in the app's `.env` as `SF_OAUTH_CLIENT_ID`. It is the same for every org connection.

**What the client org may need:** nothing in most orgs. If the org restricts uninstalled connected apps (API Access Control, or the 2025 connected-app usage restrictions), then either the logging-in user needs the **"Approve Uninstalled Connected Apps"** or **"Use Any API Client"** permission, or an admin installs or allows our Connected App. Test connection shows a clear message when Salesforce returns this error.

### 5.4 Option B: how the app uses it

1. The user picks the login host for the connection: Production (`login.salesforce.com`), Sandbox (`test.salesforce.com`) or a My Domain URL.
2. "Authorize Org" generates a PKCE `code_verifier`, `code_challenge` and `state`, then redirects to:

   ```
   https://<login host>/services/oauth2/authorize?response_type=code&client_id=<key>
     &redirect_uri=http://localhost:8000/oauth/callback&code_challenge=<challenge>
     &code_challenge_method=S256&state=<state>&prompt=login
   ```

   `prompt=login` forces a fresh login, so a browser session for another org is not reused by mistake.
3. `/oauth/callback` checks `state`, then exchanges the code:

   ```http
   POST https://<login host>/services/oauth2/token
   Content-Type: application/x-www-form-urlencoded

   grant_type=authorization_code&code=<code>&client_id=<key>&redirect_uri=<callback>&code_verifier=<verifier>
   ```
4. The response gives `access_token`, `refresh_token`, `instance_url` and `id`. The **refresh token is encrypted** with Fernet and stored, and the access token is kept in memory only.
5. On `401 INVALID_SESSION_ID`, the app POSTs `grant_type=refresh_token&refresh_token=<token>&client_id=<key>` to `<instance_url>/services/oauth2/token` and retries once. If the refresh token has been revoked or has expired, the connection is marked **Needs re-authorization**.
6. Test connection is the same as for option A. The UI shows the **logged-in username**, so the user can confirm they used the intended (ideally read-only) account.

**Read-only in option B:** the Phase 1 client is still read-only by construction (§13). Where possible, log in as a read-only user as well.

---

## 6. Design Options — Record Matching (the core)

Each step has a **match strategy**. A record's *match key* is computed the same way in both orgs, and records with the same key are paired.

### 6.1 Strategies

| #            | Strategy                                          | Example key                                                                           | Best when                                                        | Caveats                                                                                                                       |
| ------------ | ------------------------------------------------- | ------------------------------------------------------------------------------------- | ---------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| **S1** | **Reference Id (Legacy / Source-Id) field** | Target *(configured field, e.g. `Legacy_Id__c`)* = Source `Id`                  | Earlier migration loads stamped the source Id on target records. | **Most reliable.** Only works if the field exists and was populated. Field names come from the Id field config (§6.4). |
| **S2** | **External ID field**                       | Source *(configured field)* = Target *(configured field)*, e.g. `ERP_Number__c` | Both orgs share a business key.                                  | The field must be populated and unique. Field names come from the Id field config (§6.4).                                    |
| **S3** | **Single field**                            | `Account.Name`                                                                      | Quick check, small data.                                         | Names are often not unique. Duplicates get flagged (§6.3).                                                                   |
| **S4** | **Composite key**                           | `Name + BillingCountry + BillingPostalCode`                                         | No single unique field.                                          | Pick the fields carefully.                                                                                                    |
| **S5** | **Fuzzy** *(Phase 1.5)*                   | Name similarity ≥ 90% within the same country                                        | Data was cleaned or edited after migration.                      | Slower, and gives "probable" rather than certain matches. Uses `rapidfuzz`.                                                 |

**Normalisation** can be set per step and is applied to every key field before comparing: trim, lower-case, collapse whitespace, strip punctuation, and treat empty as NULL. For example, "ACME  Corp." matches "acme corp".

**Fallback chain:** a step can list strategies in order, e.g. `S1 → S2 → S4`. Each record is matched by the first strategy that produces a unique match, and the report shows *which* strategy matched it.

### 6.2 Child matching (parent-scoped)

Child records are **matched only inside a matched parent pair**. This is what makes "Contacts of the same Account" meaningful and avoids false matches across Accounts.

```
child_key = (resolved_parent_pair_id, child match key)

Contact example:
  source: (Acc-pair-17, "john.smith@acme.com")
  target: (Acc-pair-17, "john.smith@acme.com")  → MATCHED
```

- If the parent is **MISSING_IN_TARGET**, all its children are counted as **PARENT_MISSING**. They are certainly missing, but we report them separately so the counts are not double-counted as "gaps".
- A child that is missing under its own matched parent, but whose key is unique among the target's children under **another** parent, is **WRONG_PARENT** (on by default for child steps; option "Detect WRONG_PARENT"). To find these, child steps read the target's children under any parent, not only under matched parents.
- Default child keys:
  - Contact: `Email`, fallback `FirstName + LastName`.
  - Opportunity: `Name + CloseDate`.
  - Generic: S1 if available, else a key chosen by the user.

### 6.3 Match statuses

| Status                              | Meaning                                                                                        |
| ----------------------------------- | ---------------------------------------------------------------------------------------------- |
| `MATCHED`                         | Exactly one target record has the same key.                                                    |
| `MISSING_IN_TARGET`               | No target record with this key. **This is the gap; Phase 2 creates these.**              |
| `WRONG_PARENT`                    | Child record that exists in the target, but under a different parent than its source parent maps to. It was migrated, but linked to the wrong record. Phase 2 re-parents it. |
| `PARENT_MISSING`                  | Child record whose parent is missing in the target.                                            |
| `DUPLICATE_IN_SOURCE`             | Several source records share the key, so they cannot be matched safely.                        |
| `AMBIGUOUS_IN_TARGET`             | Several target records share the key.                                                          |
| `KEY_EMPTY`                       | The key fields are blank on the source record.                                                 |
| `EXTRA_IN_TARGET` *(optional)*  | Target record with no source match. Useful for seeing what was created directly in the target. |
| `PROBABLE_MATCH` *(fuzzy only)* | Fuzzy score above the threshold. Needs review.                                                 |

### 6.4 Id field configuration (Reference Id and External Id)

No Reference Id or External Id field name is hard-coded. Each org names these fields differently, so they are **configured per project and per object**, and the app asks for them when they are missing.

| Setting                       | Meaning                                                                                                                                       | Example                                                                          |
| ----------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| **Reference Id** (S1)   | `source_field`: the source field whose value was stamped on the target, usually `Id`. `target_field`: the target field that holds it.   | Account: `Id` → `Legacy_Id__c`; Contact: `Id` → `Source_Contact_Id__c` |
| **External Id** (S2)    | `source_field` and `target_field`: the shared business key. The names may differ between the orgs.                                        | Account: `ERP_Number__c` → `ERP_Account_No__c`                              |
| **Id length** (S1 only) | Whether the stored value is a 15-character or 18-character Salesforce Id. The app compares both as 18-character Ids so either format matches. | `auto` (default), `15`, `18`                                               |

**How it is set**

- **Project → Id fields** page: for each object, pick the fields from a list loaded from describe. The target list shows text fields and fields marked *External ID* or *Unique* first.
- **Pipeline builder:** when a step uses S1 or S2 and the object has no Id field config yet, the builder **asks for it** in place and saves it to the project. A step can also override the project setting.
- **Pipeline import or template:** a template only names the strategy (`REFERENCE_ID`, `EXTERNAL_ID`), never the field. On import the app fills in the project's config, or asks for each missing object.
- **Config file:** the same settings can be exported and imported as JSON (`id_fields.json`) so they can be reused across projects:
  ```json
  {
    "Account": {
      "reference_id": {"source_field": "Id", "target_field": "Legacy_Id__c", "id_length": "auto"},
      "external_id":  {"source_field": "ERP_Number__c", "target_field": "ERP_Account_No__c"}
    },
    "Contact": {
      "reference_id": {"source_field": "Id", "target_field": "Source_Contact_Id__c"}
    }
  }
  ```

**Checks before a run** (also shown by "Preview key")

- Both fields exist in their org and the run user can read them.
- The target field is a text type long enough for the value (18+ characters for a Reference Id).
- How many target records have the field filled. If it is mostly blank, the UI warns that S1 or S2 will produce few matches and suggests a fallback strategy.
- A run will not start while a step uses S1 or S2 for an object with no Id field config.

---

## 7. Design Options — Files & Attachments

Salesforce has two file models. We support both, plus the case where **an Attachment in the source was migrated as a File in the target**.

### 7.1 Legacy Attachments

```sql
SELECT Id, ParentId, Name, ContentType, BodyLength, CreatedDate
FROM Attachment WHERE ParentId IN (:matched_source_parent_ids)
```

Attachment has **no checksum field**, so there are two match levels:

| Level                              | Key                                 | Cost                                                                                         |
| ---------------------------------- | ----------------------------------- | -------------------------------------------------------------------------------------------- |
| **Quick** *(default)*      | `parent pair + Name + BodyLength` | Metadata only. Fast.                                                                         |
| **Deep verify** *(toggle)* | `parent pair + MD5(Body)`         | Downloads every body. Slow and uses a lot of API calls. Use it on a sample or a small scope. |

### 7.2 Salesforce Files (ContentDocument / ContentVersion / ContentDocumentLink)

How the objects relate:
`Account ←(LinkedEntityId)— ContentDocumentLink —(ContentDocumentId)→ ContentDocument —(LatestPublishedVersionId)→ ContentVersion`

Extraction for each parent batch:

```sql
-- 1. links for the parents
SELECT ContentDocumentId, LinkedEntityId, ShareType, Visibility
FROM ContentDocumentLink WHERE LinkedEntityId IN (:parent_ids)   -- chunks of ~200 Ids

-- 2. latest version metadata
SELECT ContentDocumentId, Title, FileExtension, PathOnClient, ContentSize, Checksum, VersionNumber
FROM ContentVersion WHERE ContentDocumentId IN (:doc_ids) AND IsLatest = true
```

> ContentDocumentLink must be filtered by `LinkedEntityId` or `ContentDocumentId`, and its Bulk API support is limited. We use **REST SOQL in chunks** for links, and Bulk 2.0 for the large parent objects.

**ContentVersion has a `Checksum` field (MD5 of the file content)**, which stays the same across orgs. So file matching can be exact **without downloading any files**:

| Level                         | Key                                                                                       |
| ----------------------------- | ----------------------------------------------------------------------------------------- |
| **Exact** *(default)* | `parent pair + Checksum`                                                                |
| Metadata                      | `parent pair + Title + FileExtension + ContentSize`                                     |
| Also report                   | Version count difference, and link `ShareType`/`Visibility` differences, as info only |

One file linked to several parents is checked **separately for each parent link**. A file can exist in the target but be **missing its link** to the matched Account; that gets the status `FILE_EXISTS_LINK_MISSING`. This matters because Phase 2 then only needs to create a ContentDocumentLink, not re-upload the file.

### 7.3 Cross-type: Attachment (source) → File (target)

This is common when a migration converts Attachments to Files. It is enabled per pipeline step.

- Quick: `parent pair + Name ≈ Title + BodyLength = ContentSize`
- Exact: `parent pair + MD5(Attachment.Body) = ContentVersion.Checksum`. This needs the attachment bodies, so it uses the deep-verify cost.

---

## 8. Analysis Engine — How a Run Works

```
For each step in pipeline order:
  1. EXTRACT   Source & target: query Id + key fields + parent field
               (Bulk 2.0 if > 2,000 rows expected, else REST), stream into run_<id>.db
               Child steps only query children of MATCHED parents (and, for counts, of missing parents)
  2. NORMALISE Build match_key per record using the step's strategy and normalisation rules
  3. MATCH     SQL joins in SQLite on (parent_pair_id, match_key);
               detect duplicates with GROUP BY ... HAVING COUNT(*) > 1
  4. RECORD    Write record_match rows + step_result counts; update progress (HTMX polls)
```

**Why extract to SQLite and join locally:** comparing 100K × 100K records in Python dictionaries is fine, but SQLite gives us restartable runs, drill-down queries for the UI and simple exports for free. We pull **only key fields and Ids**, not whole records, so 100K Accounts is a few MB.

**API budget:** 100K Accounts takes about 2 Bulk jobs per org. 500K Contacts under matched Accounts takes 2 Bulk jobs per org with a semi-join filter (`AccountId IN (SELECT Id FROM Account WHERE …)`). File links take about 500 REST calls for 100K parents. The run page shows an estimate before starting.

**Resilience:** every step checkpoints. A failed run can be **resumed** from the last completed step, an idea borrowed from sf-mcdm's "Resume Job".

---

## 9. Reports & UI

### 9.1 Pages

| Page                           | Content                                                                                                                                                                                                                                                                                                                                   |
| ------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Projects**             | List and create projects.                                                                                                                                                                                                                                                                                                                 |
| **Project → Orgs**      | Connect the Source and Target. For each, choose **Client Credentials** (My Domain URL, Consumer Key, Consumer Secret), **Log in with Salesforce** (pick Production, Sandbox or My Domain, then click "Authorize Org"). "Test connection" shows the org name, org Id, sandbox or production, and the run-as or logged-in user. |
| **Project → Id fields** | For each object, set the Reference Id and External Id fields in the source and target, picked from describe (§6.4). Import or export as `id_fields.json`.                                                                                                                                                                              |
| **Project → Pipelines** | List, create, clone and edit pipelines.                                                                                                                                                                                                                                                                                                   |
| **Pipeline builder**     | Add steps: object picker (from describe), parent step plus relationship field, filter, match strategy, key fields (field picker), normalisation, file options. "Preview key" shows 10 sample keys from each org.                                                                                                                          |
| **Run**                  | Start an analysis, see progress per step, a live log, and Cancel/Resume.                                                                                                                                                                                                                                                                  |
| **Report**               | Summary, drill-down and export (below).                                                                                                                                                                                                                                                                                                   |
| **Run history**          | Earlier runs, with "compare with previous run" to show what changed since the last load.                                                                                                                                                                                                                                                  |

### 9.2 Report layout

```
Pipeline: Accounts + Contacts + Files        Run #12  ·  2026-12-16 14:02  ·  Analysis

┌ Account ───────────────┐ ┌ Contact ───────────────┐ ┌ Files ─────────────────┐
│ Source        100,000  │ │ Source        480,000  │ │ Source         62,400  │
│ Matched        99,990  │ │ Matched       471,200  │ │ Matched        60,950  │
│ Missing            10  │ │ Missing         8,700  │ │ Missing         1,300  │
│ Duplicates          0  │ │ Parent missing    100  │ │ Link missing      150  │
└────────────────────────┘ └────────────────────────┘ └────────────────────────┘

Per-Account drill-down (filter: "has gaps")
Account (src)     | Target match | Contacts  | Files      | Attachments
Acme Corp         | 001Xx…ABC    | 12/12  ✓  | 30/34  ⚠ 4 | 5/5  ✓
Globex            | — MISSING    | 0/8 (PM)  | 0/3 (PM)   | 0/1 (PM)
```

### 9.3 Exports

- `gaps_<object>.csv`: source Id, key, status, parent source Id, parent target Id. **This is the Phase 2 input.**
- `matches_<object>.csv`: source Id ↔ target Id map. This is the **Id cross-reference** Phase 2 needs to set lookups.
- `report.xlsx`: one sheet per step, plus a summary sheet.

---

## 10. Data Model (SQLite `app.db`)

```text
project          (id, name, description, created_at)
org_connection   (id, project_id, role[SOURCE|TARGET], label,
                  auth_type[CLIENT_CREDENTIALS|WEB_SERVER],
                  my_domain_url, client_id, enc_client_secret,   -- CLIENT_CREDENTIALS
                  login_host, enc_refresh_token, auth_status,    -- WEB_SERVER (client_id from .env)
                  instance_url, org_id, org_name, is_sandbox, run_as_username,
                  api_version, last_tested_at)
id_field_config  (id, project_id, object_api_name, kind[REFERENCE_ID|EXTERNAL_ID],
                  source_field, target_field, id_length[AUTO|15|18], updated_at)
pipeline         (id, project_id, name, description, created_at, updated_at)
pipeline_step    (id, pipeline_id, seq, object_api_name, step_type[RECORD|FILES|ATTACHMENTS],
                  parent_step_id, parent_field, soql_filter,
                  match_strategies JSON,      -- [{type:"REFERENCE_ID"}, {type:"EXTERNAL_ID"}, ...]
                                              --   fields come from id_field_config; optional per-step override:
                                              --   {type:"REFERENCE_ID", source:"Id", target:"Old_Org_Id__c"}
                  normalisation JSON,         -- {trim:true, lower:true, ...}
                  options JSON)               -- {deep_verify:false, cross_type:true, extra_in_target:false}
run              (id, pipeline_id, mode[ANALYSIS|MIGRATION], status, started_at, finished_at,
                  error, run_db_path)
step_result      (id, run_id, step_id, status, source_count, target_count, matched,
                  missing, parent_missing, dup_source, ambiguous_target, key_empty, extra_target,
                  link_missing, wrong_parent, started_at, finished_at)
fix_run          (id, analysis_run_id, pipeline_id, status, options JSON, applied_types JSON,
                  planned_at, apply_started_at, finished_at, target_org_id, target_org_name,
                  applied_by, verify_run_id, db_path, error, log)
```

Per-run detail in `data/runs/run_<id>.db`, kept separate so it can be large and easy to delete:

```text
src_record (sf_id, parent_sf_id, match_key, strategy_used, raw_keys JSON)
tgt_record (sf_id, parent_sf_id, match_key, raw_keys JSON)
record_match (step_id, source_id, target_id, parent_pair_id, status, strategy_used, score, actual_parent_id)
```

Per-fix detail in `data/fixes/fix_<id>.db`: one row per action, with its payload, the value it replaces (`before`), its status and the Id it created. This is the audit trail and the rollback log.

---

## 11. Project Structure

```
showpad-file-migration-app/
├─ pyproject.toml
├─ .env.example               # APP_SECRET_KEY, DATA_DIR, SF_API_VERSION
├─ docs/DESIGN.md
├─ app/
│  ├─ __main__.py             # uvicorn launcher
│  ├─ main.py                 # FastAPI app factory
│  ├─ config.py
│  ├─ db.py                   # SQLModel engine/session
│  ├─ models.py               # tables from §10
│  ├─ sf/
│  │  ├─ auth.py              # ClientCredentialsProvider, WebServerOAuthProvider (PKCE)
│  │  ├─ client.py            # SOQL, describe, chunked IN queries
│  │  └─ bulk.py              # Bulk API 2.0 query → CSV stream
│  ├─ engine/
│  │  ├─ runner.py            # orchestrates steps, checkpoints, progress
│  │  ├─ extract.py
│  │  ├─ keys.py              # strategies + normalisation
│  │  ├─ match.py             # SQL join logic, statuses
│  │  ├─ files.py             # ContentDocumentLink / ContentVersion / Attachment
│  │  └─ report.py            # counts, drill-down queries, CSV/XLSX export
│  ├─ web/
│  │  ├─ routes/              # projects, orgs, pipelines, runs, reports
│  │  ├─ templates/
│  │  └─ static/
│  └─ templates/pipelines/    # starter pipelines (JSON): account_contact, account_files
├─ data/                      # app.db, runs/, exports/   (git-ignored)
└─ tests/                     # unit tests for keys/match with fixture data; no live org needed
```

---

## 12. Starter Pipeline Templates

| Template                     | Steps                                                                       |
| ---------------------------- | --------------------------------------------------------------------------- |
| **Account + Contacts** | Account (S1→S2→Name+BillingCountry) → Contact (Email → First+Last)      |
| **Account + Files**    | Account → Files (Checksum) → Attachments (Name+BodyLength, cross-type on) |
| **Custom**             | Empty pipeline, built by the user                                           |

Templates are JSON, so pipelines can be **exported and imported** between projects, like sf-mcdm's plan import/export. Templates name only the strategy (S1, S2), not the field. The Reference Id and External Id fields come from the project's Id field config, and the app asks for any that are missing (§6.4).

---

## 13. Security & Safety

- **Read-only in Phase 1.** The Salesforce client exposes only query and describe methods, so analysis cannot write by construction rather than by convention. Phase 2 uses a separate write client (`sf/writer.py`) that is built only when applying a fix, and only for the target org.
- **Phase 2 writes only after review.** Planning is read-only; applying needs an explicit confirmation, and for a production org the org name typed in. Every write is logged with the new Id or the replaced value, so it can be rolled back. The write connection must be the same org as the Target connection.
- Consumer Secrets and refresh tokens are encrypted with Fernet. The key is in `.env`, which is never committed. Access tokens are kept in memory only.
- Option A: use a **separate External Client App and run-as user per org and per phase**. In Phase 1 the run-as user is read-only, so Salesforce itself blocks writes on top of the app's own read-only client.
- Option B: the OAuth callback checks `state` and uses PKCE. It only listens on `localhost`. Since access depends on who logs in, use a read-only account for Phase 1 where the client can provide one.
- The server binds to `127.0.0.1` by default.
- Exported CSVs may contain PII (emails, names). They are stored under `data/exports/`, and the UI warns before export.

---

## 14. Delivery Plan

| Milestone                        | Deliverable                                                                                                                                                                                   | Est.      |
| -------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------- |
| **M0 – Skeleton**         | FastAPI + HTMX shell, SQLite models, Projects CRUD                                                                                                                                            | 2–3 days |
| **M1 – Org connections**  | Client Credentials auth (token, retry on 401, encrypted secret), Web Server + PKCE auth (authorize/callback, encrypted refresh token, re-authorize), test connection, describe & field picker | 3–4 days |
| **M2 – Pipeline builder** | Id field config (page, prompt in builder, JSON import/export, checks), steps, parent/child, strategies, normalisation, key preview                                                            | 3–4 days |
| **M3 – Record analysis**  | Extract (REST + Bulk 2.0), match engine, statuses, Account+Contact working end to end                                                                                                         | 4–5 days |
| **M4 – Files analysis**   | ContentDocumentLink/ContentVersion checksum matching, Attachments, cross-type                                                                                                                 | 3–4 days |
| **M5 – Reports**          | Summary, drill-down, CSV/XLSX export, run history, resume                                                                                                                                     | 3 days    |
| **M6 – Hardening**        | Unit tests with fixtures, 100K volume test in sandboxes, README                                                                                                                               | 2–3 days |

**Phase 1 done when:** on two sandboxes, the *Account + Contacts + Files* pipeline runs against 100K Accounts. It reports matched, missing and duplicate counts per object and per Account, and exports gap lists, with zero writes to either org.

### Phase 2 (Fixes)

Phase 2 fixes the target org from the output of an analysis run. See §16.

---

## 15. Decisions Needed From You

1. ~~**Auth**~~ — **Decided:** support both Client Credentials (A) and Web Server + PKCE with one shared Connected App (B) (§5). Still to confirm per org: can the client's admin create an External Client App and a read-only run-as user (→ A)? If not, which user will log in for option B, and does the org restrict uninstalled connected apps?
2. **Reference Id / External Id fields:** these are configured in the app (§6.4), so nothing is hard-coded. To pre-fill the config, we still need to know: for each object, which target field holds the source Id (if any), and which External Id fields the two orgs share. Where a Reference Id field exists, S1 becomes the default for that object.
3. **Account match key** when there is no legacy Id: Name only, or Name + Billing Country/Postal Code, or an ERP/External Id?
4. **Contact match key:** Email, or First + Last Name, or something else?
5. **Files:** is checksum-exact matching enough, or do you also need metadata-only matching (Title + size)?
6. **Attachments:** were source Attachments converted to Files in the target? This decides whether cross-type matching is on by default.
7. **EXTRA_IN_TARGET:** do you want records that exist only in the target reported as well?
8. **Other objects** in Phase 1 beyond Account, Contact, Files and Attachments, e.g. Opportunity or Case?

---

## 16. Phase 2 — Fix the Target from the Analysis Output

Phase 2 takes a **completed analysis run** and fixes what it found in the **target** org. It never writes to the source.

### 16.1 From analysis status to fix

| Analysis status | Fix action | What it does |
|---|---|---|
| `MISSING_IN_TARGET` (record) | **CREATE_RECORD** | Copies the record: fields that exist and are createable in both orgs, except Ids, owner, audit and system fields and any excluded fields. Lookups are remapped to target Ids using the analysis matches and the records this fix creates; a lookup with no target match is left empty and noted. Record types are mapped by DeveloperName. The source Id is stamped into the configured Reference Id field (§6.4). |
| `PARENT_MISSING` (record, file, attachment) | Same as above | Planned only if the parent is created by the same fix; it is created after its parent and linked to it. Otherwise it goes to manual review. |
| `WRONG_PARENT` | **UPDATE_PARENT** | Sets the relationship field (e.g. `AccountId`) to the correct target parent. Skipped if the target value changed since the plan. |
| `FILE_EXISTS_LINK_MISSING` | **CREATE_LINK** | Creates only the ContentDocumentLink (share type and visibility copied from the source), no re-upload. |
| `MISSING_IN_TARGET` (file) | **CREATE_FILE** | Downloads the latest ContentVersion from the source and uploads it (multipart) with `FirstPublishLocationId` = target parent. A file linked to several parents is uploaded once and linked to the others. |
| `MISSING_IN_TARGET` (attachment) | **CREATE_ATTACHMENT** | Copies the body as an Attachment, or as a File when the step uses cross-type matching (or always/never, by option). |
| `DUPLICATE_IN_SOURCE`, `AMBIGUOUS_IN_TARGET`, `KEY_EMPTY` | **MANUAL_REVIEW** | Never changed automatically; listed with the reason. |

### 16.2 Flow

```
Analysis run (COMPLETED) ──► Plan fixes ──► Review ──► Apply ──► Verify ──► (Rollback)
                             read-only       plan.csv   writes    re-analysis  undo writes
```

1. **Plan** (read-only): choose which kinds of fix to plan and any fields not to copy. The planner reads the source values and file metadata and writes the action list to `fix_<id>.db`.
2. **Review**: counts per step and action type; every action with its values, old → new parent, notes; `plan.csv` download.
3. **Apply**: choose the action types to apply, tick the confirmation and, for a production org, type its name. Actions run in pipeline order (parents before children), in batches of 200 through the sObject Collections API. Each action ends `DONE`, `ERROR` (with the Salesforce message) or `SKIPPED`. Apply is resumable: `DONE` actions are never repeated, and failed ones can be retried.
4. **Verify**: a new analysis run starts automatically after applying; it should show the gaps closed.
5. **Rollback**: undoes `DONE` actions in reverse order: deletes the records, files and links the fix created, and puts re-parented records back under their previous parent. It never touches anything else.

### 16.3 Write connection

Phase 2 writes with the optional **Target — write access** connection (Orgs page), so the Phase 1 Target connection can stay read-only (§5.1). If it is not set, Phase 2 uses the Target connection. The app refuses to apply if the write connection is a different org from the Target, or if the target changed since the plan.

### 16.4 Not in Phase 2 yet

- Field-value differences on matched records (e.g. a wrong Phone). The analysis does not compare values yet (Phase 1.5).
- Mapping record owners between orgs; created records are owned by the writing user.
- Deleting `EXTRA_IN_TARGET` records or duplicates in the target.
