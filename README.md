# Medical PACS (FastAPI)

A lightweight Medical PACS-style web application for uploading imaging studies, managing patient records and radiology reports, and sharing signed patient-facing access via QR codes. The system is built with **FastAPI + Jinja2 + SQLAlchemy** and is designed for deployable, test-verified operation on **SQLite (local/dev)** or **managed PostgreSQL (production)** with durable file storage.

**Status:** production-hardened baseline with **205 automated tests passing** (T01–T08 + storage/DB readiness + security hardening), covering core workflows, security controls, and deployment contracts.

---

## 1. System Overview & Architecture

### What the application does
- **Role-based workflows:** authenticated access for **admin/doctor**, **secretary**, and **technician** users (session-backed login) to manage records, uploads, reporting, archiving, and downloads.
- **Study intake:** technicians upload imaging files (standard images and/or DICOM). DICOM inputs are processed with `pydicom`/`NumPy`/`Pillow` to produce web-viewable PNG previews while preserving a stable record of stored assets.
- **Reporting & sharing:** staff can create/save diagnostic reports; each record can be accessed via a **signed, non-enumerable patient URL/QR**. Patient views render study/report context with token-authorized asset access.
- **Retention & operations:** optional, gated retention purge; lightweight liveness probe at `/health`.

### Architecture (high level)
- **Web/API layer:** FastAPI app (`main.py`, app object `main:app`) with server-rendered Jinja2 templates (`templates/`) and form/route handlers for staff, patient, and operational endpoints.
- **Persistence:** SQLAlchemy ORM (`PatientRecord`) with `SessionLocal` request/session management and startup schema bootstrap via `Base.metadata.create_all(bind=engine)`.
- **Database portability:** `DATABASE_URL` seam with automatic scheme normalization (`postgres://` → `postgresql://`), SQLite-only `connect_args={"check_same_thread": False}`, and `pool_pre_ping=True` for non-SQLite engines.
- **File storage:** configurable filesystem roots for PHI-bearing assets (uploads and generated QR PNGs) with **stable public URL/DB contracts** (`/static/uploads/...`, `/static/qrs/...`).
- **Static/asset serving:**
  - Public, non-PHI branding assets: mounted from `static/image` (when present).
  - **PHI-bearing assets** (`/static/uploads/*`, `/static/qrs/*`): served only through guarded handlers (not public static mounts).

### “Dual-Engine” workflow (diagnostic + preview)
- **Diagnostic/source handling:** uploaded studies (including DICOM where provided) are ingested and processed server-side; pixel data is normalized/converted to image output suitable for clinical review workflows in the app.
- **Preview/delivery path:** web-friendly PNG previews (and related assets) are written to the configured uploads store and referenced by stable `/static/uploads/...` URLs in the record; patient/staff UIs render previews (gallery/lightbox) while access to underlying files remains authorization-gated. QR artifacts for patient access are generated into the configured QR store and served via guarded `/static/qrs/...` endpoints.

> Note: this application provides web preview/report distribution workflows and does **not** replace a certified diagnostic workstation or full DICOM network stack.

---

## 2. Security & Hardening Highlights

Implemented and test-verified controls include:

- **Authentication hardening:** PBKDF2 password hashing and verification for configured users; per-user passwords can be set with `USER_PASSWORD_<NAME>` (a warning is logged while demo defaults remain). Session secret sourced from `SESSION_SECRET` (insecure published fallback is warned at startup if unset). Unknown usernames still run the password KDF to avoid timing-based user enumeration. Role-gated access for staff routes/actions.
- **Session hardening:** signed cookie sessions are `HttpOnly`, `SameSite=Lax`, have an explicit `Max-Age`, and gain the `Secure` flag whenever the effective request scheme is HTTPS. Login rotates the session (clears fixation) and records absolute/issued and idle timestamps so expired or idle sessions are logged out.
- **CSRF & same-origin writes:** state-changing requests (`/login`, report save, deletes, uploads) carry a per-session CSRF token. Browser requests with an `Origin`/`Referer` must be same-origin and present a matching token; tokens are validated whenever supplied.
- **Signed patient access (anti-enumeration):** patient links/QR payloads use **signed tokens** (itsdangerous) minted per record; legacy numeric `/patient/{id}` compatibility is available behind `LEGACY_PATIENT_URLS` (redirect + logged) for migration.
- **PHI asset access control:** uploads and QR images are **not anonymously retrievable**. Access requires an authenticated staff session **or** a valid, record-scoped `?patient_token=` credential; path resolution is constrained to the configured base directories (traversal-safe checks).
- **Upload hardening:** extension allow-list plus actual-byte validation (Pillow for raster images, Pydicom for DICOM), generated ASCII-only filenames, atomic writes, per-file/total/count limits, pixel caps, modality enforcement, and cleanup on failure. Dangerous declared content types and executable/HTML payloads are rejected.
- **Security headers:** `X-Content-Type-Options`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, a conservative `Permissions-Policy`, COOP/CORP, and a CSP compatible with the app’s inline scripts/styles and its Font Awesome/DWV CDNs. HTML and report downloads are `no-store`; HSTS is emitted on HTTPS.
- **Abuse controls:** failure-only login throttling per IP+username and a coarse write-request throttle (both in-process; see multi-worker caveat). API docs (`/docs`, `/redoc`, `/openapi.json`) are disabled unless `ENABLE_DOCS` is set.
- **XSS protections:** Jinja2 autoescaping for template rendering and explicit escaping for inline HTML builders/f-string contexts in hardened paths to prevent stored/reflected script injection in reviewed surfaces.
- **Report/write-path integrity:** unified, authorized report-save flow with safe redirect handling, single-commit behavior, and length limits.
- **Operational safeguards:** optional retention purge is **opt-in** (`PURGE_ENABLED`) and logged; `/health` returns a minimal, non-sensitive liveness response (no secrets/PHI). Proxy headers are trusted from `TRUSTED_HOSTS` (default `*` for PaaS/proxy deployments; set a specific proxy IP/host for stricter control).

**Production note:** provision strong secrets, serve exclusively over HTTPS, set `ENVIRONMENT=production`, and review residual hosting items (firewall/WAF, backup encryption, credential lifecycle, multi-worker rate-limit storage, and CSP tightening as inline scripts are migrated) per your threat model and compliance requirements.

---

## 3. Environment Variables (Configuration Reference)

| Variable | Default | Purpose / Behavior |
|---|---|---|
| `SESSION_SECRET` | *published insecure fallback if unset* | Secret key for session middleware. **Must be set to a strong, private value in production.** If unset, app logs: `auth: SESSION_SECRET is unset…` and uses a built-in fallback. |
| `QR_SIGNING_SECRET` | falls back to `SESSION_SECRET` | Secret used to sign patient QR tokens (read per use). **Set explicitly in production** to decouple rotation from sessions. If unset, app logs: `qr: QR_SIGNING_SECRET is unset…`. Rotating invalidates previously issued QR/patient tokens. |
| `ENVIRONMENT` (or `APP_ENV`) | `development` | Set to `production`/`prod` to enable production defaults (currently `Secure` session cookies unless overridden). |
| `SESSION_COOKIE_NAME` | `medical_pacs_session` | Session cookie name. |
| `SESSION_MAX_AGE_SECONDS` | `28800` (8h) | Absolute session lifetime. Expired sessions are cleared and the user is sent back to `/login`. |
| `SESSION_IDLE_TIMEOUT_SECONDS` | `3600` (1h) | Idle timeout; activity refreshes the idle clock. |
| `SESSION_COOKIE_SECURE` | on when `ENVIRONMENT=production`, else off | Force the `Secure` cookie flag. HTTPS requests also receive `Secure` automatically via middleware. |
| `TRUSTED_HOSTS` | `*` | Comma-separated proxies allowed to supply `X-Forwarded-*` (or `*`). Default is `*` so Render/PaaS HTTPS proxy headers work out of the box; restrict to known proxy addresses when possible. |
| `USER_PASSWORD_<NAME>` | demo password `123` | Per-user password override, e.g. `USER_PASSWORD_SAMER`, `USER_PASSWORD_CT_USER`. A warning lists accounts still using the demo password. |
| `ENABLE_DOCS` | off | Enables `/docs`, `/redoc`, and `/openapi.json`. Leave off on internet-facing deployments. |
| `LOGIN_MAX_FAILURES` | `10` | Failed logins per IP+username before temporary lockout. |
| `LOGIN_WINDOW_SECONDS` | `300` | Window for the login failure counter. |
| `REQUEST_RATE_LIMIT` | `600` | Maximum state-changing requests per client IP per window. |
| `REQUEST_RATE_WINDOW_SECONDS` | `60` | Window for the write-request throttle. |
| `MAX_UPLOAD_FILES` | `5000` | Maximum files in one technician upload (high default for multi-slice CT/MRI studies; total-bytes limit still applies). |
| `MAX_UPLOAD_FILE_BYTES` | `52428800` (50 MB) | Maximum size of a single uploaded file. |
| `MAX_UPLOAD_TOTAL_BYTES` | `2147483648` (2 GB) | Maximum combined upload size per request. |
| `MAX_IMAGE_PIXELS` | `50000000` | Decoded pixel cap for uploaded images and DICOM previews. |
| `MAX_REPORT_CHARS` | `20000` | Maximum stored report length; longer submissions are rejected with HTTP 400. |
| `CONTENT_SECURITY_POLICY` | built-in policy | Override the CSP if you add assets/CDNs. The default allows inline scripts/styles and `cdnjs.cloudflare.com` / `cdn.jsdelivr.net`. |
| `HSTS_MAX_AGE_SECONDS` | `31536000` | HSTS `max-age` emitted on HTTPS; set `0` to disable the header. |
| `DATABASE_URL` | `sqlite:///./medical_pacs.db` | SQLAlchemy database URL. Supports SQLite and PostgreSQL; `postgres://` is normalized to `postgresql://`. SQLite uses `check_same_thread=False`; non-SQLite engines enable `pool_pre_ping=True`. For durable Render SQLite use an absolute disk path (e.g. `sqlite:////var/data/medical_pacs.db`). |
| `STORAGE_DIR` | *(unset)* | Base directory for persistent assets. When set (and explicit overrides not provided), resolves to `UPLOADS_DIR=$STORAGE_DIR/uploads`, `QRS_DIR=$STORAGE_DIR/qrs`. Recommended for Render Disk mounts (e.g. `/var/data`). |
| `UPLOADS_DIR` | `static/uploads` (or `$STORAGE_DIR/uploads`) | Filesystem path for uploaded/converted scan files. **URL/DB values remain** `/static/uploads/...`. Takes precedence over `STORAGE_DIR` derivation. |
| `QRS_DIR` | `static/qrs` (or `$STORAGE_DIR/qrs`) | Filesystem path for generated QR PNGs. **URL/DB values remain** `/static/qrs/...`. Takes precedence over `STORAGE_DIR` derivation. |
| `PUBLIC_BASE_URL` | *(unset)* | Public origin for QR/patient links (e.g. `https://your-app.onrender.com`). Recommended on Render so QR links do not depend on an internal upstream `Host` header. |
| `PURGE_ENABLED` | off | Opt-in retention purge (records older than `RETENTION_DAYS`, default 21): hard-deletes the DB row plus every server file (previews, original DICOMs, QRs). A background sweep checks daily at startup and every 24h while enabled; the admin dashboard also sweeps on visit. Truthy: `1`, `true`, `yes` (case-insensitive). Destructive; enable deliberately per retention policy. |
| `RETENTION_DAYS` | `21` | Age (in days) beyond which records become eligible for the retention purge. |
| `LEGACY_PATIENT_URLS` | on (`true`) | When enabled, numeric `/patient/<id>` requests are logged and redirected (303) to the signed patient URL for backward compatibility with previously printed labels. Disable only after migration evidence. |
| `PORT` | *(platform-provided)* | Bind port for Uvicorn/Procfile on Render (`0.0.0.0:$PORT`). Do not hardcode in production platforms that inject it. |

**Do not commit secrets.** Generate strong values, e.g. `python -c "import secrets; print(secrets.token_urlsafe(48))"`.

---

## 4. Local Development & Testing

### Prerequisites
- Python **3.11.x** (project runtime pinned via `runtime.txt`: `python-3.11.9`)
- Windows PowerShell examples below use the repo’s `.venv` layout (adapt for macOS/Linux shells as needed)

### Setup
```powershell
# from repository root
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
```

(Optional) configure local env vars (PowerShell):
```powershell
$env:SESSION_SECRET = "dev-session-secret"
$env:QR_SIGNING_SECRET = "dev-qr-secret"
# $env:USER_PASSWORD_SAMER = "choose-a-real-password"
# $env:DATABASE_URL = "sqlite:///./medical_pacs.db"        # default
# $env:STORAGE_DIR = "$PWD\.data"                           # optional durable local paths
# $env:PURGE_ENABLED = "false"
# $env:LEGACY_PATIENT_URLS = "true"
```

### Run tests
```powershell
.\.venv\Scripts\python.exe -m pytest tests/ -q
```
Expected: **205 passed** (dependency `on_event` deprecation warnings are non-fatal).

### Run locally (Uvicorn)
```powershell
.\.venv\Scripts\python.exe -m uvicorn main:app --reload --host 127.0.0.1 --port 8000
```
- App: `http://127.0.0.1:8000/`
- Health: `http://127.0.0.1:8000/health` → `{"status":"ok","service":"medical-pacs"}`
- Default DB/storage (when unset): local `medical_pacs.db`, `static/uploads/`, `static/qrs/`.

---

## 5. Render Production Deployment Guide

### 5.1 Service configuration
1. **Create** a Render **Web Service** from this repository/branch.
2. **Runtime:** Python (honors `runtime.txt`, `python-3.11.9`).
3. **Build command:**
   ```bash
   pip install -r requirements.txt
   ```
4. **Start command:** use the `Procfile` or set explicitly:
   ```bash
   uvicorn main:app --host 0.0.0.0 --port $PORT
   ```
   (`Procfile`: `web: uvicorn main:app --host 0.0.0.0 --port $PORT`)
5. **Health check path:** `/health` (expects HTTP 200 with minimal JSON).
6. **Instance sizing:** for SQLite-on-disk and local file storage, run a **single instance** sharing the same persistent disk.

### 5.2 Persistent Disk (uploads/QRs and optional SQLite)
Attach a **Render Persistent Disk** (example mount: `/var/data`) sized for imaging assets and QR files.

- **Assets (required for persistence):** set `STORAGE_DIR=/var/data` so uploads/QRs are stored under `/var/data/uploads` and `/var/data/qrs` while URLs/DB values remain `/static/uploads/...` and `/static/qrs/...`.
  - (Alternative: set `UPLOADS_DIR=/var/data/uploads` and `QRS_DIR=/var/data/qrs` explicitly.)
- **SQLite on disk (simple durable option):** `DATABASE_URL=sqlite:////var/data/medical_pacs.db`
- **Important:** without a persistent disk (and correct env paths), the container filesystem is ephemeral and uploads/QRs/SQLite data will be lost on redeploy/restart.

### 5.3 Managed PostgreSQL (Render Postgres)
1. Provision a **Render PostgreSQL** instance and copy its **Internal Database URL**.
2. Set `DATABASE_URL` to that value. The app accepts `postgres://` and normalizes to `postgresql://`; `psycopg2-binary` is included in `requirements.txt`.
3. On a **fresh** database, startup `create_all` will create required tables.
4. Keep assets on a **persistent disk/object storage strategy** appropriate for your deployment (`STORAGE_DIR` covers disk-backed assets).

> **Migration note:** `create_all` does not perform schema migrations on existing databases and does not migrate data from SQLite. For live schema evolution or data moves, use an explicit migration/ETL process (e.g. Alembic + verified export/import) and back up before changes.

### 5.4 Environment variables (production checklist)
Set in Render → **Environment** (minimum recommended):

```text
ENVIRONMENT=production
SESSION_SECRET=<strong-random-secret>
QR_SIGNING_SECRET=<separate-strong-random-secret>
DATABASE_URL=sqlite:////var/data/medical_pacs.db   # or Render Postgres URL
STORAGE_DIR=/var/data                              # with attached persistent disk
PURGE_ENABLED=false                                # enable deliberately per policy
LEGACY_PATIENT_URLS=true                           # until printed-label migration complete
TRUSTED_HOSTS=*   # or restrict to your proxy address(es)
USER_PASSWORD_SAMER=<real-admin-password>
USER_PASSWORD_SECRETARY=<real-secretary-password>
USER_PASSWORD_CT_USER=<real-technician-password>
# ...one USER_PASSWORD_<NAME> per account
```

### 5.5 Deploy, verify, and monitor
1. **Deploy** and confirm startup logs do **not** show secret-fallback warnings in production configuration.
2. **Liveness:** `GET https://<service>.onrender.com/health` → `200 {"status":"ok","service":"medical-pacs"}`.
3. **Smoke test:** authenticate, upload a study, generate/save report, open signed patient page/QR, and verify guarded asset access works.
4. **Persistence check:** redeploy/restart and confirm DB records and scan/QR files persist on the disk (and in Postgres if used).
5. **Observability:** monitor application logs for retention actions (when enabled) and legacy numeric patient URL usage during migration.

### 5.6 Operational caveats
- **Serve over HTTPS only.** The reverse proxy/load balancer must terminate TLS and forward `X-Forwarded-Proto: https`; only then will session cookies carry `Secure` and HSTS be sent. Set `TRUSTED_HOSTS` to the proxy address(es).
- **Rate limiting is in-process.** With multiple workers/instances, each process has its own counters. Put a shared limiter (Redis, proxy/WAF rate limits) in front of the app for a real brute-force control. The in-memory limits are a floor, not a distributed guarantee.
- **CSP still allows inline scripts/styles** because the current templates use them. Tighten `CONTENT_SECURITY_POLICY` after moving inline handlers into `static/js/`.
- Rotate `QR_SIGNING_SECRET`/session secrets with awareness that issued tokens/labels may be invalidated. Rotate user passwords with `USER_PASSWORD_<NAME>`; the fallback demo password should never be used for real accounts.
- Keep `.env*`, key material, SQLite files, DICOM studies, and `static/uploads`/`static/qrs` out of Git (covered by `.gitignore`).
- Enforce backups/snapshots for disk and database per PHI/compliance policy, and review that no report/PHI is cached by shared proxies (`no-store` is set on HTML and report downloads).
- Review and complete residual hardening (credential lifecycle, least-privilege scoping, token transport, CSP tightening) before broad PHI exposure.

---

## Repository pointers
- **App entrypoint:** `main.py` (`app = FastAPI()`, `main:app`)
- **Templates:** `templates/`
- **Tests:** `tests/` (pytest; shared fixtures in `tests/conftest.py`)
- **Deploy manifests:** `Procfile`, `runtime.txt`, `requirements.txt`, `requirements-dev.txt`
- **Ops artifacts/history:** `.scratch/` (tickets/specs/reviews/baselines, when present)
