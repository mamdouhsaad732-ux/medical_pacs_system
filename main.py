from fastapi import FastAPI, Depends, Request, Form, HTTPException, status, UploadFile, File
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from starlette.datastructures import MutableHeaders
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from jinja2 import Environment, FileSystemLoader, pass_context, select_autoescape
from sqlalchemy import create_engine, Column, Integer, String, true
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from fastapi.templating import Jinja2Templates
from itsdangerous import BadData, URLSafeTimedSerializer
import hashlib
import hmac
import html
import asyncio
import logging
import os
import re
import secrets
import shutil
import datetime
import threading
import time
import uuid
import qrcode
from pathlib import Path
from PIL import Image
from typing import List
from urllib.parse import urlsplit
import pydicom
import numpy as np
import io
import zipfile


DEFAULT_DATABASE_URL = "sqlite:///./medical_pacs.db"


def _normalize_database_url(url: str) -> str:
    """Normalize provider URL schemes for SQLAlchemy/driver compatibility.

    Render and some managed providers supply ``postgres://`` or ``postgresql://`` URLs that
    should use the modern SQLAlchemy dialect name; keep SQLite and other schemes unchanged.
    """
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://"):]
    return url


SQLALCHEMY_DATABASE_URL = _normalize_database_url(os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL))

# Persistent storage (Render Disk): set STORAGE_DIR=/var/data or UPLOADS_DIR/QRS_DIR explicitly.
# Filesystem locations are configurable for durable disks, while public URL paths and stored DB
# values remain stable (/static/uploads/... and /static/qrs/...) for compatibility.
_STORAGE_DIR = os.getenv("STORAGE_DIR")
_DEFAULT_UPLOADS_DIR = "static/uploads"
_DEFAULT_QRS_DIR = "static/qrs"
UPLOADS_DIR = os.getenv("UPLOADS_DIR") or (
    os.path.join(_STORAGE_DIR, "uploads") if _STORAGE_DIR else _DEFAULT_UPLOADS_DIR
)
QRS_DIR = os.getenv("QRS_DIR") or (
    os.path.join(_STORAGE_DIR, "qrs") if _STORAGE_DIR else _DEFAULT_QRS_DIR
)

# `check_same_thread` is a SQLite-only connect argument. The DATABASE_URL seam accepts any
# scheme, and create_engine() raises TypeError on a connect arg the dialect doesn't know.
_IS_SQLITE = SQLALCHEMY_DATABASE_URL.startswith("sqlite")
CONNECT_ARGS = {"check_same_thread": False} if _IS_SQLITE else {}
ENGINE_KWARGS = {"pool_pre_ping": True} if not _IS_SQLITE else {}

engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args=CONNECT_ARGS, **ENGINE_KWARGS)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S.%f"
LEGACY_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
TRUTHY_VALUES = frozenset({"1", "true", "yes"})

# Insecure fallback: published in source and used only when no env secret is provided.
_DEFAULT_SESSION_SECRET = "medical-pacs-super-secret-production-key-2026"
SESSION_SECRET = os.getenv("SESSION_SECRET") or _DEFAULT_SESSION_SECRET
QR_TOKEN_SALT = "qr-v1"

logger = logging.getLogger(__name__)


def _configure_logging() -> None:
    """Make this module's INFO output visible when the host app configured nothing.

    uvicorn configures its own loggers and leaves the root logger without handlers, so a
    library logger's INFO records are dropped in deployment while still being captured by
    pytest's caplog. Install a root handler only when there isn't one, so a host app's
    logging configuration (and caplog) always wins.
    """
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )


_configure_logging()

if SESSION_SECRET == _DEFAULT_SESSION_SECRET:
    logger.warning(
        "auth: SESSION_SECRET is unset — using the built-in fallback session secret, which is "
        "published in this repository. Set SESSION_SECRET before handling real sessions or PHI."
    )

if not os.getenv("QR_SIGNING_SECRET"):
    logger.warning(
        "qr: QR_SIGNING_SECRET is unset — patient QR tokens are being signed with the "
        "session secret. Set QR_SIGNING_SECRET before printing labels for real patients."
    )


# --- environment-driven security configuration ------------------------------------
# All security knobs are environment-first so a deployment can tighten them without
# editing source. Defaults are deliberately usable locally and documented in README.md.


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    """Read a positive integer env var, falling back safely on malformed input."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("config: %s=%r is not an integer; using %d", name, raw, default)
        return default
    if value < minimum:
        logger.warning("config: %s=%r is below %d; using %d", name, raw, minimum, default)
        return default
    return value


def _env_bool(name: str, default: bool) -> bool:
    """Read a boolean env var using the project's truthy vocabulary."""
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in TRUTHY_VALUES:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    logger.warning("config: %s=%r is not a boolean; using %s", name, raw, default)
    return default


ENVIRONMENT = (os.getenv("ENVIRONMENT") or os.getenv("APP_ENV") or "development").strip().lower()
IS_PRODUCTION = ENVIRONMENT in {"production", "prod"}

# Sessions: short absolute lifetime + idle timeout, rotating the cookie on every login.
SESSION_COOKIE_NAME = os.getenv("SESSION_COOKIE_NAME") or "medical_pacs_session"
SESSION_MAX_AGE_SECONDS = _env_int("SESSION_MAX_AGE_SECONDS", 8 * 60 * 60, minimum=300)
SESSION_IDLE_TIMEOUT_SECONDS = _env_int("SESSION_IDLE_TIMEOUT_SECONDS", 60 * 60, minimum=60)
SESSION_COOKIE_SECURE = _env_bool("SESSION_COOKIE_SECURE", IS_PRODUCTION)

# Reverse proxy: trust X-Forwarded-* only from known proxy hops. Render/managed
# platforms sit behind a load balancer, so the default is "*" (trust the immediate proxy).
# Set TRUSTED_HOSTS to a comma-separated allow-list for stricter deployments.
_trusted_hosts_raw = (os.getenv("TRUSTED_HOSTS") or "*").strip()
TRUSTED_PROXY_HOSTS: list[str] | str
if _trusted_hosts_raw == "*":
    TRUSTED_PROXY_HOSTS = "*"
else:
    TRUSTED_PROXY_HOSTS = [host.strip() for host in _trusted_hosts_raw.split(",") if host.strip()] or "*"

# Public base URL used for QR/patient links. Prefer explicit config on Render so
# generated links never depend on an internal upstream Host header.
PUBLIC_BASE_URL = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")

# CSRF: token stored in the signed session cookie; compared in constant time.
CSRF_SESSION_KEY = "_csrf_token"
CSRF_FORM_FIELD = "csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"
_CSRF_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})

# Rate limiting (in-process; a multi-worker deployment should use a shared store).
LOGIN_MAX_FAILURES = _env_int("LOGIN_MAX_FAILURES", 10, minimum=1)
LOGIN_WINDOW_SECONDS = _env_int("LOGIN_WINDOW_SECONDS", 5 * 60, minimum=10)
REQUEST_RATE_LIMIT = _env_int("REQUEST_RATE_LIMIT", 600, minimum=10)
REQUEST_RATE_WINDOW_SECONDS = _env_int("REQUEST_RATE_WINDOW_SECONDS", 60, minimum=5)

# Upload limits. Generous by default so ordinary DICOM stacks still work.
# File-count cap is intentionally high for multi-slice CT/MRI studies; total-bytes remains enforced.
MAX_UPLOAD_FILES = _env_int("MAX_UPLOAD_FILES", 5000, minimum=1)
MAX_UPLOAD_FILE_BYTES = _env_int("MAX_UPLOAD_FILE_BYTES", 50 * 1024 * 1024, minimum=1024)
MAX_UPLOAD_TOTAL_BYTES = _env_int(
    "MAX_UPLOAD_TOTAL_BYTES", 2 * 1024 * 1024 * 1024, minimum=MAX_UPLOAD_FILE_BYTES
)
MAX_IMAGE_PIXELS = _env_int("MAX_IMAGE_PIXELS", 50_000_000, minimum=1_000_000)
MAX_REPORT_CHARS = _env_int("MAX_REPORT_CHARS", 20_000, minimum=100)
MAX_PATIENT_NAME_CHARS = 200
MAX_USERNAME_CHARS = 64
MAX_PASSWORD_CHARS = 256

# Documentation endpoints are off unless explicitly enabled: they describe every route
# and schema to anonymous visitors and are not needed by the hospital staff.
DOCS_ENABLED = _env_bool("ENABLE_DOCS", False)

# CSP allows the inline script/style blocks and event handlers this app already uses,
# plus the two CDNs it loads Font Awesome and DWV from. Removing 'unsafe-inline' would
# require moving every inline handler into static JS; that is tracked as future work.
DEFAULT_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data: https://cdnjs.cloudflare.com; "
    "connect-src 'self'; "
    "worker-src 'self' blob: https://cdn.jsdelivr.net; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "object-src 'none'"
)
CONTENT_SECURITY_POLICY = os.getenv("CONTENT_SECURITY_POLICY") or DEFAULT_CONTENT_SECURITY_POLICY
HSTS_MAX_AGE_SECONDS = _env_int("HSTS_MAX_AGE_SECONDS", 31_536_000, minimum=0)


def created_at_default() -> str:
    """Return a fresh timestamp for each insert.

    Always a ``str`` in ``TIMESTAMP_FORMAT``: the column is ``String``, ``parse_timestamp``
    inverts it, and the archive pages slice ``created_at[:10]``. ``str(datetime)`` would
    silently drop the microseconds whenever they are zero, breaking that guarantee.
    """
    return datetime.datetime.now().strftime(TIMESTAMP_FORMAT)


def parse_timestamp(value: str) -> datetime.datetime:
    """Inverse of ``created_at_default``, tolerant of older rows written without microseconds."""
    try:
        return datetime.datetime.strptime(value, TIMESTAMP_FORMAT)
    except ValueError:
        return datetime.datetime.strptime(value, LEGACY_TIMESTAMP_FORMAT)


def purge_enabled() -> bool:
    """Retention is opt-in: deleting patient data by accident is worse than not at all."""
    return os.getenv("PURGE_ENABLED", "").strip().lower() in TRUTHY_VALUES


def qr_signing_secret() -> str:
    """Signing key for patient QR tokens.

    Read per call, so rotating the key takes effect without a restart. Until Ticket 04
    lands, the fallback is the same literal the session cookie signs with — rotating one
    rotates both, which mints new tokens and invalidates every printed label at once.
    """
    return os.getenv("QR_SIGNING_SECRET") or SESSION_SECRET


def _qr_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(qr_signing_secret(), salt=QR_TOKEN_SALT)


def mint_patient_token(record_id: int) -> str:
    """A signed QR credential: unforgeable without the QR secret, but not opaque (ADR-0001)."""
    return _qr_serializer().dumps(record_id)


def read_patient_token(token: str) -> int:
    """Verify a QR credential and return the record id it authorises.

    Raises ``itsdangerous.BadData`` for a tampered, foreign-keyed or truncated token.
    """
    return int(_qr_serializer().loads(token, max_age=None))


def public_base_url(request: Request) -> str:
    """Public origin for QR/patient links.

    Prefer PUBLIC_BASE_URL (explicit Render/external URL). Otherwise use forwarded
    host/proto when present (uvicorn ProxyHeadersMiddleware does not rewrite Host),
    then fall back to the request's effective base URL.
    """
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL

    forwarded_host = _sanitize_header_value(request.headers.get("x-forwarded-host"))
    if forwarded_host:
        forwarded_host = forwarded_host.split(",")[0].strip()
    host = forwarded_host or _sanitize_header_value(request.headers.get("host"))
    proto = _sanitize_header_value(request.headers.get("x-forwarded-proto"))
    if proto:
        proto = proto.split(",")[0].strip().lower()
    if proto not in {"http", "https"}:
        proto = request.url.scheme if request.url.scheme in {"http", "https"} else "https"
    if host:
        return f"{proto}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


def patient_url(record_id: int, base_url: str) -> str:
    """The canonical, unsigned-out patient link: the only place a QR target is built."""
    return f"{base_url.rstrip('/')}/patient/{mint_patient_token(record_id)}"


def write_qr(record_id: int, base_url: str) -> str:
    """Mint the patient URL, render its QR into ``static/qrs`` (configurable), return the filename.

    The single writer for both call sites. ``fit=True`` sizes the grid to the payload,
    which is longer than the numeric paths this replaced.
    """
    payload = patient_url(record_id, base_url)
    qr = qrcode.QRCode(version=2, box_size=10, border=5)
    qr.add_data(payload)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")

    filename = f"qr_{record_id}.png"
    os.makedirs(QRS_DIR, exist_ok=True)
    path = os.path.join(QRS_DIR, filename)
    image.save(path)
    return filename


def legacy_patient_urls_enabled() -> bool:
    """Labels printed before signed URLs existed keep working until the flag is retired."""
    return os.getenv("LEGACY_PATIENT_URLS", "true").strip().lower() in TRUTHY_VALUES


# Dashboards and report pages show patient data that changes on every save. Browsers and
# intermediary proxies must never serve a stale copy after a report is written.
_NO_STORE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}


def _html_no_store(content: str, status_code: int = 200) -> HTMLResponse:
    """HTML response that forbids caching (stale reports were being shown to users)."""
    return HTMLResponse(content=content, status_code=status_code, headers=_NO_STORE_HEADERS)


def safe_next_path(next_url: str, fallback: str) -> str:
    """Redirect target for a form submission, which is attacker-controlled input.

    Only same-origin relative paths are allowed. Anything with a scheme, a protocol-relative
    prefix, a backslash (browsers normalise ``/\\host`` to ``//host``), a space, or a control
    character is discarded in favour of ``fallback`` rather than rejected with an error.
    """
    if not next_url.startswith("/") or next_url.startswith("//") or "\\" in next_url:
        return fallback
    if any(ord(character) < 0x20 or ord(character) == 0x7F or character == " " for character in next_url):
        return fallback
    return next_url


class PatientRecord(Base):
    __tablename__ = "patient_records"

    id = Column(Integer, primary_key=True, index=True)
    patient_name = Column(String, index=True)
    birth_date = Column(String)
    modality = Column(String)
    image_path = Column(String)
    report = Column(String, default="بانتظار كتابة التقرير الطبي من السكرتارية...")
    qr_code = Column(String)
    created_at = Column(String, default=created_at_default)
    dicom_file=Column(String,nullable=true)

Base.metadata.create_all(bind=engine)


# --- CSRF / same-origin helpers ----------------------------------------------------


def _ensure_csrf_token(request: Request) -> str:
    """Return this session's CSRF token, minting one on first use."""
    token = request.session.get(CSRF_SESSION_KEY)
    if not isinstance(token, str) or len(token) < 32:
        token = secrets.token_urlsafe(32)
        request.session[CSRF_SESSION_KEY] = token
    return token


@pass_context
def _csrf_template_token(context) -> str:
    """Jinja context function: ``{{ csrf_token }}`` in every rendered form."""
    request = context.get("request")
    return _ensure_csrf_token(request) if request is not None else ""


def _csrf_token_matches(request: Request, supplied: str | None) -> bool:
    expected = request.session.get(CSRF_SESSION_KEY)
    supplied = (supplied or "").strip()
    if not isinstance(expected, str) or not supplied:
        return False
    return hmac.compare_digest(expected, supplied)


def _request_origin_value(request: Request) -> str | None:
    """The browser-supplied origin/referer, or ``None`` for non-browser clients.

    Test clients and API callers do not send these headers; browser form posts do. A
    present header means "this is a browser request" and unlocks strict validation.
    """
    origin = (request.headers.get("origin") or "").strip()
    if origin:
        return origin
    referer = (request.headers.get("referer") or "").strip()
    return referer or None


def _sanitize_header_value(value: str | None, *, limit: int = 200) -> str:
    """Return a log-safe single-line header value (no secrets expected here)."""
    raw = (value or "").strip().replace("\r", "").replace("\n", "")
    if len(raw) > limit:
        return raw[:limit] + "..."
    return raw


def _effective_host_values(request: Request) -> list[str]:
    """Host values to compare against browser Origin/Referer.

    Uvicorn's ProxyHeadersMiddleware applies X-Forwarded-Proto/For but not
    X-Forwarded-Host, so behind a trusted proxy (e.g. Render) the raw Host header may
    be the internal upstream host while the browser Origin is the public host. Accept
    the forwarded host as an equivalent candidate when present.
    """
    hosts: list[str] = []
    host = _sanitize_header_value(request.headers.get("host")).lower()
    if host:
        hosts.append(host)
    forwarded = _sanitize_header_value(request.headers.get("x-forwarded-host")).lower()
    if forwarded:
        # X-Forwarded-Host may be a comma-separated chain; the left-most is the original.
        first = forwarded.split(",")[0].strip()
        if first and first not in hosts:
            hosts.append(first)
    return hosts


def _origin_is_null(request: Request) -> bool:
    return (request.headers.get("origin") or "").strip().lower() == "null"


def _same_origin_source(source: str, request: Request) -> bool:
    try:
        parsed = urlsplit(source)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    origin_netloc = parsed.netloc.strip().lower()
    hosts = _effective_host_values(request)
    return bool(hosts) and origin_netloc in hosts


def _origin_null_sec_fetch_fallback_allowed(request: Request) -> bool:
    """Narrow fallback for opaque Origin when Referrer is suppressed.

    Sec-Fetch-* headers are browser-controlled request metadata. Allow only the
    same-origin top-level navigation/form-post case. CSRF token validation still applies.
    """
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    sec_fetch_mode = (request.headers.get("sec-fetch-mode") or "").strip().lower()
    return sec_fetch_site == "same-origin" and sec_fetch_mode == "navigate"


def _same_origin_request(request: Request) -> bool:
    origin = (request.headers.get("origin") or "").strip()
    referer = (request.headers.get("referer") or "").strip()
    if origin:
        if origin.lower() == "null":
            # Narrow fallbacks for opaque Origin ("null"):
            # 1) Referer is present and strictly same-origin.
            # 2) Referrer suppressed but browser metadata asserts same-origin top-level navigation.
            if referer and _same_origin_source(referer, request):
                return True
            if _origin_null_sec_fetch_fallback_allowed(request):
                return True
            return False
        return _same_origin_source(origin, request)
    if not referer:
        return True
    return _same_origin_source(referer, request)


def csrf_token_error(request: Request, form_token: str | None = None) -> str | None:
    """Validate a state-changing request; return an error string or ``None``.

    Two layers protect writes:
    * the signed session cookie is ``SameSite=Lax`` and is never sent on a cross-site
      POST, so an attacker cannot supply a matching token;
    * browser requests (Origin/Referer present) must be same-origin and carry the
      session's token, either as a form field or ``X-CSRF-Token``.

    Requests without browser headers (tests, scripts, health probes) keep working when
    they carry no token; this is what preserves the existing CLI/API contract. A token
    that *is* supplied is always validated.
    """
    supplied = (form_token or request.headers.get(CSRF_HEADER_NAME) or "").strip()
    browser_request = _request_origin_value(request) is not None

    if browser_request and not _same_origin_request(request):
        return "cross-origin request rejected"
    if not browser_request and not supplied:
        return None
    if not _csrf_token_matches(request, supplied):
        return "missing or invalid CSRF token"
    return None


def _origin_rejection_reason(request: Request) -> str:
    if _origin_is_null(request):
        referer = (request.headers.get("referer") or "").strip()
        if not referer:
            sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
            if sec_fetch_site and sec_fetch_site != "same-origin":
                return "origin_null_sec_fetch_not_same_origin"
            if not sec_fetch_site:
                return "origin_null_no_referer_no_sec_fetch"
            return "origin_null_no_referer"
        return "origin_null_referer_mismatch"
    return "origin_mismatch"


def _login_403_reason(request: Request, *, supplied_token: str = "") -> str:
    origin = _request_origin_value(request)
    browser_request = origin is not None
    same_origin = _same_origin_request(request) if browser_request else None
    has_session_cookie = SESSION_COOKIE_NAME in request.cookies
    has_session_csrf = isinstance(request.session.get(CSRF_SESSION_KEY), str)
    supplied = (supplied_token or request.headers.get(CSRF_HEADER_NAME) or "").strip()
    if browser_request and same_origin is False:
        return _origin_rejection_reason(request)
    if not has_session_cookie or not has_session_csrf:
        return "missing_session_cookie"
    if not supplied:
        return "missing_csrf_token"
    return "csrf_mismatch"


def _csrf_error_response(
    request: Request,
    status_code: int = status.HTTP_403_FORBIDDEN,
    *,
    reason: str | None = None,
):
    """Generic CSRF rejection: no internals, JSON when the caller expects JSON."""
    if request.url.path == "/login":
        log_reason = reason or _login_403_reason(request)
        origin = _request_origin_value(request)
        browser_request = origin is not None
        origin_header = _sanitize_header_value(request.headers.get("origin"))
        referer_header = _sanitize_header_value(request.headers.get("referer"))
        host_header = _sanitize_header_value(request.headers.get("host"))
        xfh_header = _sanitize_header_value(request.headers.get("x-forwarded-host"))
        logger.warning(
            "login: 403 response reason=%s handler=%s browser_request=%s same_origin=%s has_session_cookie=%s has_session_csrf=%s scheme=%s host=%s x_forwarded_host=%s origin=%s referer=%s sec_fetch_site=%s sec_fetch_mode=%s origin_present=%s path=%s",
            log_reason,
            "_csrf_error_response",
            browser_request,
            _same_origin_request(request) if browser_request else None,
            SESSION_COOKIE_NAME in request.cookies,
            isinstance(request.session.get(CSRF_SESSION_KEY), str),
            request.url.scheme,
            host_header,
            xfh_header,
            origin_header,
            referer_header,
            _sanitize_header_value(request.headers.get("sec-fetch-site")),
            _sanitize_header_value(request.headers.get("sec-fetch-mode")),
            bool(origin),
            request.url.path,
        )
        try:
            request.state.login_403_logged = True
        except Exception:
            pass
    wants_json = "application/json" in request.headers.get("accept", "").lower()
    if wants_json or request.url.path.startswith("/save-report"):
        return JSONResponse(
            status_code=status_code,
            content={"ok": False, "error": "تعذر التحقق من الطلب. حدّث الصفحة ثم حاول مرة أخرى."},
        )
    return HTMLResponse(
        status_code=status_code,
        content=(
            "<div dir='rtl' style='font-family:Tahoma; padding:30px; color:#b91c1c;'>"
            "<h3>تم رفض الطلب لأسباب أمنية</h3>"
            "<p>حدّث الصفحة ثم حاول مرة أخرى.</p></div>"
        ),
    )


# --- small in-process rate limits ---------------------------------------------------


class _RateLimiter:
    """Thread-safe fixed-window counter used for login and write-request throttling."""

    def __init__(self) -> None:
        self._events: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, window: int, now: float) -> list[float]:
        entries = self._events.get(key)
        if not entries:
            return []
        cutoff = now - window
        entries = [stamp for stamp in entries if stamp > cutoff]
        if entries:
            self._events[key] = entries
        else:
            self._events.pop(key, None)
        return entries

    def is_limited(self, key: str, limit: int, window: int) -> bool:
        now = time.monotonic()
        with self._lock:
            return len(self._prune(key, window, now)) >= limit

    def hit(self, key: str, limit: int, window: int) -> bool:
        """Record one hit, returning ``False`` when the limit was already reached."""
        now = time.monotonic()
        with self._lock:
            entries = self._prune(key, window, now)
            if len(entries) >= limit:
                return False
            entries.append(now)
            self._events[key] = entries
            return True

    def reset(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._events.clear()


_request_limiter = _RateLimiter()
_login_failure_limiter = _RateLimiter()


def _client_key(request: Request) -> str:
    client = request.client
    return client.host if client and client.host else "unknown"


def _login_failure_key(request: Request, username: str) -> str:
    return f"{_client_key(request)}|{username.strip().lower()[:MAX_USERNAME_CHARS]}"


def _reset_rate_limits_for_tests() -> None:
    """Test seam: clear in-process counters between cases."""
    _request_limiter.clear()
    _login_failure_limiter.clear()


# --- security middleware ------------------------------------------------------------


_SESSION_PUBLIC_PREFIXES = ("/static/", "/patient/")
_SESSION_PUBLIC_PATHS = {"/", "/login", "/logout", "/health", "/favicon.ico"}


def _security_html(status_code: int, title: str, message: str) -> HTMLResponse:
    return HTMLResponse(
        status_code=status_code,
        content=(
            "<div dir='rtl' style='font-family:Tahoma; padding:30px; color:#b91c1c;'>"
            f"<h3>{html.escape(title)}</h3><p>{html.escape(message)}</p></div>"
        ),
    )


class SecurityMiddleware:
    """Session expiry, CSRF-origin checks, write throttling, and response headers.

    Installed *inside* ``SessionMiddleware`` so ``scope['session']`` is available.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        path = scope.get("path", "")
        method = (scope.get("method") or "GET").upper()
        session = scope.get("session") or {}
        now = time.time()

        # 1) Enforce absolute + idle session lifetime. Public pages/static assets must
        #    keep working with an expired cookie, so clear it and continue anonymously.
        user = session.get("user") if hasattr(session, "get") else None
        if user:
            try:
                issued_at = float(session.get("issued_at") or 0)
                last_seen = float(session.get("last_seen") or issued_at or 0)
            except (TypeError, ValueError):
                issued_at = last_seen = 0
            expired = (
                not issued_at
                or now - issued_at > SESSION_MAX_AGE_SECONDS
                or now - last_seen > SESSION_IDLE_TIMEOUT_SECONDS
            )
            if expired:
                session.clear()
                if path in _SESSION_PUBLIC_PATHS or path.startswith(_SESSION_PUBLIC_PREFIXES):
                    pass
                elif "application/json" in request.headers.get("accept", "").lower():
                    response = JSONResponse(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        content={"ok": False, "error": "انتهت الجلسة. سجّل الدخول من جديد."},
                    )
                    await response(scope, receive, send)
                    return
                else:
                    response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
                    await response(scope, receive, send)
                    return
            elif now - last_seen > 60:
                session["last_seen"] = now

        # 2) Block cross-origin writes and clearly invalid CSRF header tokens. Form
        #    tokens are validated in the route where the body is parsed.
        if method not in _CSRF_SAFE_METHODS:
            if not _same_origin_request(request):
                response = _csrf_error_response(request, reason=_origin_rejection_reason(request))
                await response(scope, receive, send)
                return
            # Narrow diagnostics: Origin:null accepted only via strict fallback.
            if _origin_is_null(request):
                referer = (request.headers.get("referer") or "").strip()
                if referer and _same_origin_source(referer, request):
                    logger.warning(
                        "security: accepted Origin:null with same-origin Referer fallback path=%s host=%s x_forwarded_host=%s referer=%s scheme=%s",
                        path,
                        _sanitize_header_value(request.headers.get("host")),
                        _sanitize_header_value(request.headers.get("x-forwarded-host")),
                        _sanitize_header_value(referer),
                        request.url.scheme,
                    )
                elif _origin_null_sec_fetch_fallback_allowed(request):
                    logger.warning(
                        "security: accepted Origin:null with Sec-Fetch-Site same-origin fallback path=%s host=%s x_forwarded_host=%s sec_fetch_site=%s sec_fetch_mode=%s scheme=%s",
                        path,
                        _sanitize_header_value(request.headers.get("host")),
                        _sanitize_header_value(request.headers.get("x-forwarded-host")),
                        _sanitize_header_value(request.headers.get("sec-fetch-site")),
                        _sanitize_header_value(request.headers.get("sec-fetch-mode")),
                        request.url.scheme,
                    )
            header_token = request.headers.get(CSRF_HEADER_NAME)
            if header_token and not _csrf_token_matches(request, header_token):
                response = _csrf_error_response(request, reason="csrf_header_mismatch")
                await response(scope, receive, send)
                return

            # 3) Coarse write throttle (login has a stricter, failure-only limit).
            key = f"write|{_client_key(request)}"
            if not _request_limiter.hit(key, REQUEST_RATE_LIMIT, REQUEST_RATE_WINDOW_SECONDS):
                response = _security_html(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "طلبات كثيرة جداً",
                    "تم إيقاف الطلبات مؤقتاً. انتظر قليلاً ثم حاول مرة أخرى.",
                )
                response.headers["Retry-After"] = str(REQUEST_RATE_WINDOW_SECONDS)
                await response(scope, receive, send)
                return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                status_code = message.get("status")
                if path == "/login" and status_code == 403 and not getattr(request.state, "login_403_logged", False):
                    # Fallback diagnostic: catches any 403 for /login not produced by our CSRF helper
                    # (e.g. framework/proxy-injected responses or future handlers).
                    origin = _request_origin_value(request)
                    browser_request = origin is not None
                    logger.warning(
                        "login: 403 response reason=%s handler=%s browser_request=%s same_origin=%s has_session_cookie=%s has_session_csrf=%s scheme=%s host=%s x_forwarded_host=%s origin=%s referer=%s sec_fetch_site=%s sec_fetch_mode=%s origin_present=%s path=%s",
                        "unclassified_403",
                        "SecurityMiddleware.send_wrapper",
                        browser_request,
                        _same_origin_request(request) if browser_request else None,
                        SESSION_COOKIE_NAME in request.cookies,
                        isinstance(request.session.get(CSRF_SESSION_KEY), str),
                        request.url.scheme,
                        _sanitize_header_value(request.headers.get("host")),
                        _sanitize_header_value(request.headers.get("x-forwarded-host")),
                        _sanitize_header_value(request.headers.get("origin")),
                        _sanitize_header_value(request.headers.get("referer")),
                        _sanitize_header_value(request.headers.get("sec-fetch-site")),
                        _sanitize_header_value(request.headers.get("sec-fetch-mode")),
                        bool(origin),
                        path,
                    )
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Referrer-Policy", "no-referrer")
                headers.setdefault(
                    "Permissions-Policy",
                    "camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()",
                )
                headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
                headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
                headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
                headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
                if "text/html" in headers.get("content-type", "").lower():
                    headers.setdefault(
                        "Cache-Control",
                        "no-store, no-cache, must-revalidate, max-age=0",
                    )
                    headers.setdefault("Pragma", "no-cache")
                    headers.setdefault("Expires", "0")
                if scope.get("scheme") == "https" and HSTS_MAX_AGE_SECONDS:
                    headers.setdefault(
                        "Strict-Transport-Security",
                        f"max-age={HSTS_MAX_AGE_SECONDS}; includeSubDomains",
                    )
            await send(message)

        await self.app(scope, receive, send_wrapper)


class HttpsCookieMiddleware:
    """Add ``Secure`` to cookies whenever the effective request scheme is HTTPS.

    ``SessionMiddleware`` is configured once at import, but tests (and local HTTP) must
    still receive a usable cookie. This wrapper makes the Secure flag depend on the
    actual scheme after proxy headers have been applied instead of on a static env flag.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("scheme") != "https":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start" and message.get("headers"):
                rewritten = []
                for name, value in message["headers"]:
                    if name.lower() == b"set-cookie" and b"; secure" not in value.lower():
                        value = value + b"; Secure"
                    rewritten.append((name, value))
                message["headers"] = rewritten
            await send(message)

        await self.app(scope, receive, send_wrapper)


app = FastAPI(
    debug=False,
    docs_url="/docs" if DOCS_ENABLED else None,
    redoc_url="/redoc" if DOCS_ENABLED else None,
    openapi_url="/openapi.json" if DOCS_ENABLED else None,
)
templates = Jinja2Templates(directory="templates")


# Last-added middleware is outermost: proxy -> secure-cookie -> session -> security.
app.add_middleware(SecurityMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    session_cookie=SESSION_COOKIE_NAME,
    max_age=SESSION_MAX_AGE_SECONDS,
    same_site="lax",
    https_only=SESSION_COOKIE_SECURE,
)
app.add_middleware(HttpsCookieMiddleware)
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=TRUSTED_PROXY_HOSTS)

os.makedirs(UPLOADS_DIR, exist_ok=True)
os.makedirs(QRS_DIR, exist_ok=True)
os.makedirs("templates", exist_ok=True)

# PHI-bearing subtrees (uploads, qrs) are served by guarded handlers below, not as public static files.
if os.path.isdir("static/image"):
    app.mount("/static/image", StaticFiles(directory="static/image"), name="static-image")
if os.path.isdir("static/js"):
    app.mount("/static/js", StaticFiles(directory="static/js"), name="static-js")


env = Environment(
    loader=FileSystemLoader("templates"),
    autoescape=select_autoescape(["html", "xml"]),
)
env.globals["csrf_token"] = _csrf_template_token


_PASSWORD_HASH_ITERATIONS = 200_000


def hash_password(plain: str, *, iterations: int = _PASSWORD_HASH_ITERATIONS) -> str:
    """Return a salted, non-reversible password hash suitable for `USERS` storage."""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt.encode("utf-8"), iterations)
    return f"pbkdf2_sha256${iterations}${salt}${digest.hex()}"


def verify_password(plain: str, stored: str) -> bool:
    """Constant-time verification against a hash produced by `hash_password`."""
    try:
        scheme, iterations, salt, expected = stored.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", plain.encode("utf-8"), salt.encode("utf-8"), int(iterations)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), expected)


def _user_password(username: str) -> tuple[str, bool]:
    """Password for a demo user: env override first, documented default last.

    Returns ``(password, is_default)``. Existing deployments keep working with the demo
    password, but every user can be given a real password without a code change, and a
    warning is emitted whenever a default is still in use.
    """
    env_name = f"USER_PASSWORD_{username.upper().replace('-', '_')}"
    override = (os.getenv(env_name) or "").strip()
    if override:
        return override, False
    return "123", True


_USER_DEFINITIONS = {
    "ct_user": {"role": "technician", "modality": "CT", "name": "فني الطبقي المحوري"},
    "mri_user": {"role": "technician", "modality": "MRI", "name": "فني الرنين المغناطيسي"},
    "xray_user": {"role": "technician", "modality": "X-Ray", "name": "فني الأشعة السينية"},
    "echo_user": {"role": "technician", "modality": "Echo", "name": "فني الأمواج فوق الصوتية"},
    "secretary": {"role": "secretary", "name": "موظف الاستقبال والسكرتارية"},
    "samer": {"role": "admin", "name": "الدكتور سامر (الأدمن المطلق)"},
}

USERS: dict[str, dict] = {}
_DEFAULT_PASSWORD_USERS: list[str] = []
for _username, _details in _USER_DEFINITIONS.items():
    _plain, _is_default = _user_password(_username)
    USERS[_username] = {**_details, "password": hash_password(_plain)}
    if _is_default:
        _DEFAULT_PASSWORD_USERS.append(_username)
del _username, _details, _plain, _is_default

if _DEFAULT_PASSWORD_USERS:
    logger.warning(
        "auth: demo password is still enabled for %s — set USER_PASSWORD_<NAME> "
        "(for example USER_PASSWORD_SAMER) before exposing this app to real users.",
        ", ".join(_DEFAULT_PASSWORD_USERS),
    )

# A fixed dummy hash makes unknown-user logins cost the same as wrong-password logins.
_DUMMY_PASSWORD_HASH = hash_password(secrets.token_hex(32))


def public_user(username: str, user: dict) -> dict:
    """Session-safe view of a user: never copy the password hash into the cookie."""
    return {
        "username": username,
        "role": user.get("role"),
        "modality": user.get("modality"),
        "name": user.get("name"),
    }

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def cleanup_old_records(db: Session) -> int:
    """Delete records older than RETENTION_DAYS (default 21), returning how many were purged.

    Destructive by nature, so callers must gate it on ``purge_enabled()``. Records are
    logged only after the commit succeeds: a rolled-back delete is not a deletion.
    """
    purged = 0
    try:
        threshold_date = datetime.datetime.now() - datetime.timedelta(days=RETENTION_DAYS)
        for record in db.query(PatientRecord).all():
            if not record.created_at:
                continue
            try:
                record_date = parse_timestamp(record.created_at)
            except (TypeError, ValueError):
                logger.warning(
                    "retention: skipping record id=%s with unparseable created_at=%r",
                    record.id,
                    record.created_at,
                )
                continue
            if record_date >= threshold_date:
                continue
            try:
                record_id, record_created_at = record.id, record.created_at
                asset_paths = _record_asset_fs_paths(record)
                db.delete(record)
                db.commit()
            except Exception:
                db.rollback()
                # DB failure on one record must not abort the sweep, but it must not be
                # silent either: the record stays and the next sweep retries.
                logger.warning("retention: could not purge record id=%s", record.id, exc_info=True)
                continue
            for root_dir, fs_path in asset_paths:
                _remove_if_inside(root_dir, fs_path)
            purged += 1
            logger.info("retention: purged record id=%s created_at=%s", record_id, record_created_at)
    except Exception:
        db.rollback()
        logger.exception("retention: sweep failed")
        return purged
    if purged:
        logger.info("retention: sweep removed %d record(s) older than %d days", purged, RETENTION_DAYS)
    return purged


# Retention window in days (the sweep itself checks daily; the age does the real gating).
DEFAULT_RETENTION_DAYS = 21
RETENTION_DAYS = (
    int(os.getenv("RETENTION_DAYS", str(DEFAULT_RETENTION_DAYS)) or str(DEFAULT_RETENTION_DAYS))
    or DEFAULT_RETENTION_DAYS
)
RETENTION_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60


async def _retention_sweep_loop() -> None:
    """Background sweep: hard-delete records older than RETENTION_DAYS, checked daily.

    Gated on ``purge_enabled()`` exactly like the on-visit sweep — automated deletion of
    patient data stays opt-in. The first check runs at startup, so a restart catches up on
    missed sweeps without waiting a full day.
    """
    while True:
        if purge_enabled():
            db = SessionLocal()
            try:
                cleanup_old_records(db)
            finally:
                db.close()
        await asyncio.sleep(RETENTION_SWEEP_INTERVAL_SECONDS)


@app.on_event("startup")
async def start_retention_sweep() -> None:
    app.state.retention_task = asyncio.create_task(_retention_sweep_loop())


@app.on_event("shutdown")
async def stop_retention_sweep() -> None:
    task = getattr(app.state, "retention_task", None)
    if task is not None:
        task.cancel()


def _resolve_protected_static_path(base_dir: str, file_path: str) -> Path | None:
    base = Path(base_dir).resolve()
    try:
        candidate = (base / file_path).resolve()
    except (OSError, ValueError):
        return None
    if base == candidate or base in candidate.parents:
        return candidate
    return None


def _upload_fs_path(stored_entry: str) -> str | None:
    """Map a stored/upload URL entry to its filesystem path under UPLOADS_DIR.

    Stored values are URL-style (e.g. ``/static/uploads/name.png`` or legacy forms that still
    reference ``static/uploads``). We extract the name portion to resolve against the configured
    uploads root so durable storage can live outside the app tree while DB/URLs stay stable.
    """
    normalized = (stored_entry or "").strip().replace("\\", "/")
    for prefix in ("/static/uploads/", "static/uploads/"):
        if normalized.startswith(prefix):
            name = normalized[len(prefix):]
            if name:
                return os.path.join(UPLOADS_DIR, name)
    if normalized.startswith("/"):
        normalized = normalized.lstrip("/")
    return os.path.join(UPLOADS_DIR, normalized) if normalized else None


def _qr_fs_path(qr_code: str) -> str | None:
    name = (qr_code or "").strip().replace("\\", "/").split("/")[-1]
    return os.path.join(QRS_DIR, name) if name else None


def qr_src(qr_code: str) -> str:
    """Public URL for a QR image with a cache-busting version.

    Saving a report regenerates ``qr_<id>.png`` under the same filename, so browsers
    otherwise keep showing the previous image. The file mtime changes on every write and
    gives us a cheap, auth-neutral version without adding state to the database.
    """
    name = (qr_code or "").strip().replace("\\", "/").split("/")[-1]
    if not name:
        return ""
    src = f"/static/qrs/{name}"
    try:
        version = os.stat(os.path.join(QRS_DIR, name)).st_mtime_ns
    except OSError:
        return src
    return f"{src}?v={version}"


env.globals["qr_src"] = qr_src


# Records created before the report is written carry a system placeholder in `report`.
# The editor used to preload that placeholder into the textarea, so typing appended the
# real report *after* it (e.g. "بانتظار كتابة التقرير الطبي من السكرتارية...SADASD").
# Treat the sentinel as "no report" and recover the user-written tail, but only when the
# sentinel is followed by its own punctuation (or nothing) so a real sentence beginning
# with the same words is never truncated.
_PENDING_REPORT_PREFIXES = (
    "بانتظار كتابة التقرير الطبي من السكرتارية",
    "بانتظار كتابة التقرير الطبي",
)
_PENDING_REPORT_TEXT = "بانتظار كتابة التقرير الطبي…"


def clean_report_text(value: str | None) -> str:
    """Return the report a human actually wrote, trimmed and without the placeholder.

    Saving must persist this value so the dashboard, print preview and patient page all
    agree. Leading/trailing whitespace is dropped for a stable stored representation.
    """
    text = (value or "").strip()
    for prefix in _PENDING_REPORT_PREFIXES:
        if text == prefix:
            return ""
        if text.startswith(prefix):
            tail = text[len(prefix):]
            if tail.startswith("...") or tail.startswith("…"):
                return tail.lstrip(" .…\t\r\n").strip()
    return text


def report_is_pending(value: str | None) -> bool:
    """True only when the record has no human-written report text."""
    return not clean_report_text(value)


env.globals["report_clean"] = clean_report_text
env.globals["report_pending"] = report_is_pending


def _remove_if_inside(root_dir: str, fs_path: str) -> bool:
    """Delete ``fs_path`` only when it resolves inside ``root_dir``; report success.

    Stored DB values reach ``os.remove`` through user uploads, so containment is checked
    at the filesystem boundary: a stored ``../`` path must never delete outside the root.
    """
    try:
        resolved = Path(fs_path).resolve()
        root = Path(root_dir).resolve()
    except (OSError, ValueError):
        return False
    if root != resolved and root not in resolved.parents:
        logger.warning("files: refused to delete %r — outside root %r", fs_path, root_dir)
        return False
    if resolved.is_file():
        try:
            resolved.unlink()
            return True
        except OSError:
            logger.warning("files: could not delete %r", resolved, exc_info=True)
    return False


def _record_asset_fs_paths(record: PatientRecord) -> list[tuple[str, str]]:
    """Return (root_dir, fs_path) pairs for every on-disk asset owned by a record.

    The result is derived only from the record's own stored fields so callers can
    remove files after a successful DB commit without risking cross-record deletion.
    """
    entries: list[str] = []
    if record.image_path:
        entries.extend(p.strip() for p in record.image_path.split(",") if p.strip())
    if record.dicom_file:
        entries.extend(p.strip() for p in record.dicom_file.split(",") if p.strip())

    assets: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in entries:
        fs_path = _upload_fs_path(entry)
        if not fs_path:
            continue
        key = os.path.normcase(os.path.abspath(fs_path))
        if key in seen:
            continue
        seen.add(key)
        assets.append((UPLOADS_DIR, fs_path))

    if record.qr_code and record.qr_code != "temp.png":
        qr_path = _qr_fs_path(record.qr_code)
        if qr_path:
            key = os.path.normcase(os.path.abspath(qr_path))
            if key not in seen:
                assets.append((QRS_DIR, qr_path))

    return assets


def _delete_record_assets(record: PatientRecord) -> int:
    """Hard-delete every server file belonging to a record; return how many were removed.

    ``image_path`` holds preview PNGs (plus, for legacy uploads, the original when preview
    generation failed); ``dicom_file`` holds the original DICOM stack. Both must go, or a
    "permanent delete" leaves PHI sitting on disk. QR ``temp.png`` placeholders never exist
    on disk and are skipped.
    """
    removed = 0
    for root_dir, fs_path in _record_asset_fs_paths(record):
        if _remove_if_inside(root_dir, fs_path):
            removed += 1

    if removed:
        logger.info("files: removed %d asset file(s) for record id=%s", removed, record.id)
    return removed


# Raster extensions a browser <img> can actually render; used to keep `.dcm` fallback
# entries (stored when preview generation failed) out of image galleries.
_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})


def _is_raster_image_entry(entry: str) -> bool:
    name = (entry or "").strip().replace("\\", "/").split("/")[-1]
    return os.path.splitext(name)[1].lower() in _IMAGE_EXTENSIONS


# DWV-compatible fingerprint fields: slices must agree on all of these to share one stack
# (mirrors what DWV enforces when appending slices — orientation, spacing, geometry, depth).
# Floats are rounded to 4 decimals so harmless scanner-level noise doesn't split a series.


def _dicom_series_metadata(fs_path: str) -> dict | None:
    """Read the DWV-relevant metadata of one DICOM file, or ``None`` if unreadable.

    Returns ``{"fingerprint": (orientation, spacing, rows, columns, bits), "series_uid",
    "description", "series_number", ...geometry fields...}``. ``fingerprint`` mirrors what
    DWV enforces when appending slices; a missing pixel-data-bearing field makes the file
    unusable for the viewer (corrupt/legacy), so it is reported as unreadable.
    Geometry fields (ImagePositionPatient/ImageOrientationPatient/PixelSpacing/SliceThickness)
    are returned for frontend spatial sync/reference-line features when available.
    """
    try:
        ds = pydicom.dcmread(fs_path, stop_before_pixels=True, force=True)
    except Exception:
        return None

    orientation = getattr(ds, "ImageOrientationPatient", None)
    pixel_spacing = getattr(ds, "PixelSpacing", None)
    rows = getattr(ds, "Rows", None)
    columns = getattr(ds, "Columns", None)
    bits = getattr(ds, "BitsAllocated", None)
    image_position = getattr(ds, "ImagePositionPatient", None)
    slice_thickness = getattr(ds, "SliceThickness", None)

    required = (orientation, pixel_spacing, rows, columns, bits)
    if any(value is None for value in required):
        return None
    try:
        fingerprint = (
            tuple(round(float(v), 4) for v in orientation),
            tuple(round(float(v), 4) for v in pixel_spacing),
            int(rows),
            int(columns),
            int(bits),
        )
    except (TypeError, ValueError):
        return None

    series_uid = str(getattr(ds, "SeriesInstanceUID", "") or "").strip() or None
    description = str(getattr(ds, "SeriesDescription", "") or "").strip() or None
    try:
        series_number = int(getattr(ds, "SeriesNumber", None))
    except (TypeError, ValueError):
        series_number = None

    def _to_float_list(value):
        if value is None:
            return None
        try:
            return [float(v) for v in value]
        except (TypeError, ValueError):
            return None

    slice_thickness_value = None
    if slice_thickness is not None:
        try:
            slice_thickness_value = float(slice_thickness)
        except (TypeError, ValueError):
            slice_thickness_value = None

    return {
        "fingerprint": fingerprint,
        "series_uid": series_uid,
        "description": description,
        "series_number": series_number,
        "imagePositionPatient": _to_float_list(image_position),
        "imageOrientationPatient": _to_float_list(orientation),
        "pixelSpacing": _to_float_list(pixel_spacing),
        "sliceThickness": slice_thickness_value,
        "rows": int(rows),
        "columns": int(columns),
    }


def _dicom_series_fingerprint(fs_path: str) -> dict | None:
    """Return a hashable fingerprint of DWV-relevant DICOM fields, or ``None`` if unreadable.

    Fields: ``ImageOrientationPatient`` (rounded to 4 decimals), ``PixelSpacing``,
    ``Rows``, ``Columns``, ``BitsAllocated``.
    """
    metadata = _dicom_series_metadata(fs_path)
    if metadata is None:
        return None
    orientation, spacing, rows, columns, bits = metadata["fingerprint"]
    return {
        "orientation": orientation,
        "spacing": spacing,
        "rows": rows,
        "columns": columns,
        "bits": bits,
    }


def _group_dicom_series(dicom_urls: list[str], record_id: int) -> tuple[list[dict], int]:
    """Group DICOM URLs into DWV-loadable series; return ``(series, unreadable_count)``.

    Files are grouped first by ``SeriesInstanceUID`` (a real study series), then split by
    the DWV compatibility fingerprint, so every returned group is safe to append as one
    stack. Files that cannot be read/fingerprinted are counted, logged once, and excluded.

    Each series dict: ``{"urls", "count", "uid", "label", "index"}`` — sorted largest
    first, so index 0 is the best default. When *nothing* is fingerprintable, every file
    is returned as one defensive group (the frontend per-file error handler remains the
    last line of defence).
    """
    if not dicom_urls:
        return [], 0

    by_uid: dict[str, dict[tuple, list[str]]] = {}
    by_fingerprint: dict[tuple, list[str]] = {}
    unreadable: list[str] = []
    metadata_by_url: dict[str, dict] = {}

    for url in dicom_urls:
        fs_path = _upload_fs_path(url)
        metadata = _dicom_series_metadata(fs_path) if fs_path and os.path.isfile(fs_path) else None
        if metadata is None:
            unreadable.append(url)
            continue
        metadata_by_url[url] = metadata
        fingerprint = metadata["fingerprint"]
        if metadata["series_uid"]:
            by_uid.setdefault(metadata["series_uid"], {}).setdefault(fingerprint, []).append(url)
        else:
            by_fingerprint.setdefault(fingerprint, []).append(url)

    series: list[dict] = []

    def _slice_geometry(url: str) -> dict:
        meta = metadata_by_url.get(url) or {}
        return {
            "url": url,
            "imagePositionPatient": meta.get("imagePositionPatient"),
            "imageOrientationPatient": meta.get("imageOrientationPatient"),
            "pixelSpacing": meta.get("pixelSpacing"),
            "sliceThickness": meta.get("sliceThickness"),
            "rows": meta.get("rows"),
            "columns": meta.get("columns"),
        }

    def _add_group(urls: list[str], uid: str | None, description: str | None, number: int | None) -> None:
        series.append({
            "urls": urls,
            "count": len(urls),
            "uid": uid,
            "description": description,
            "number": number,
            "slices": [_slice_geometry(url) for url in urls],
        })

    # Real series: each UID, then each compatible sub-group within it (geometry changes
    # inside one UID would otherwise still poison DWV's stack).
    for uid, fingerprint_groups in by_uid.items():
        for urls in sorted(fingerprint_groups.values(), key=len, reverse=True):
            first = metadata_by_url[urls[0]]
            _add_group(urls, uid, first.get("description"), first.get("series_number"))

    # Legacy files without a SeriesInstanceUID: fingerprint-only groups.
    for urls in sorted(by_fingerprint.values(), key=len, reverse=True):
        _add_group(urls, None, None, None)

    # Largest series first so the viewer opens the richest stack by default.
    series.sort(key=lambda item: item["count"], reverse=True)
    for index, item in enumerate(series):
        if item["description"]:
            label = item["description"]
        elif item["number"] is not None:
            label = f"السلسلة {item['number']}"
        else:
            label = f"السلسلة {index + 1}"
        item["label"] = label
        item["index"] = index

    if not series and unreadable:
        series = [{
            "urls": list(unreadable),
            "count": len(unreadable),
            "uid": None,
            "label": "الملفات المتاحة",
            "index": 0,
            "slices": [{"url": url, "imagePositionPatient": None, "imageOrientationPatient": None, "pixelSpacing": None, "sliceThickness": None, "rows": None, "columns": None} for url in unreadable],
        }]
        unreadable = []

    if unreadable:
        logger.warning(
            "dicom: skipped %d unreadable/unsupported file(s) for record id=%s: %s",
            len(unreadable), record_id, ", ".join(unreadable),
        )
    return series, len(unreadable)


def _select_primary_series(dicom_urls: list[str], record_id: int) -> tuple[list[str], int]:
    """Backward-compatible wrapper: ``(primary_urls, files_outside_primary_count)``."""
    if len(dicom_urls) <= 1:
        return dicom_urls, 0
    series, _unreadable_count = _group_dicom_series(dicom_urls, record_id)
    if not series:
        return [], 0
    primary = series[0]["urls"]
    return primary, len(dicom_urls) - len(primary)


def _patient_token_allows(record_id: int, kind: str, file_path: str) -> bool:
    if kind == "qr":
        return file_path == f"qr_{record_id}.png"

    session = SessionLocal()
    try:
        record = session.query(PatientRecord).filter(PatientRecord.id == record_id).first()
        if record is None:
            return False
        requested = f"/static/uploads/{file_path}".replace("\\", "/")
        allowed = set()
        if record.image_path:
            allowed.update(p.strip() for p in record.image_path.split(",") if p.strip())
        if record.dicom_file:
            allowed.update(p.strip() for p in record.dicom_file.split(",") if p.strip())
        return requested in allowed
    finally:
        session.close()


def _serve_protected_static(request: Request, kind: str, file_path: str):
    if request.session.get("user"):
        authorized = True
    else:
        token = request.query_params.get("patient_token")
        authorized = False
        if token:
            try:
                record_id = read_patient_token(token)
            except (BadData, ValueError, TypeError):
                record_id = None
            if record_id is not None:
                authorized = _patient_token_allows(record_id, kind, file_path)

    if not authorized:
        raise HTTPException(status_code=403, detail="غير مصرح بالوصول إلى هذا الملف")

    base_dir = QRS_DIR if kind == "qr" else UPLOADS_DIR
    resolved = _resolve_protected_static_path(base_dir, file_path)
    if resolved is None or not resolved.is_file():
        raise HTTPException(status_code=404, detail="الملف غير موجود")
    # Patient images and QR codes must never be cached: a refreshed QR has to reach the
    # browser immediately, and protected content must not survive in shared caches.
    return FileResponse(resolved, headers={"Cache-Control": "no-store"})


@app.get("/static/uploads/{file_path:path}")
def protected_upload(file_path: str, request: Request):
    return _serve_protected_static(request, "upload", file_path)


@app.get("/static/qrs/{file_path:path}")
def protected_qr(file_path: str, request: Request):
    return _serve_protected_static(request, "qr", file_path)


@app.get("/health")
def health():
    """Lightweight liveness probe for platform checks (no secrets, no PHI)."""
    return {"status": "ok", "service": "medical-pacs"}


@app.get("/", response_class=HTMLResponse)
def read_root(request: Request):
    if "user" in request.session:
        role = request.session["user"]["role"]
        if role == "technician":
            return RedirectResponse(url="/technician", status_code=status.HTTP_303_SEE_OTHER)
        elif role == "secretary":
            return RedirectResponse(url="/secretary", status_code=status.HTTP_303_SEE_OTHER)
        elif role == "admin":return RedirectResponse(url="/doctor", status_code=status.HTTP_303_SEE_OTHER)
    
    template = env.get_template("login.html")
    error = request.session.pop("login_error", None)
    return _html_no_store(template.render(request=request, error=error))

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    template = env.get_template("login.html")
    error = request.session.pop("login_error", None)
    return _html_no_store(template.render(request=request, error=error))

@app.post("/login")
def login_post(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(""),
):
    csrf_error = csrf_token_error(request, csrf_token)
    if csrf_error:
        supplied = (csrf_token or request.headers.get(CSRF_HEADER_NAME) or "").strip()
        return _csrf_error_response(request, reason=_login_403_reason(request, supplied_token=supplied))

    username = (username or "").strip()
    # Reject over-long credentials before running the expensive password derivation.
    if not username or len(username) > MAX_USERNAME_CHARS or len(password) > MAX_PASSWORD_CHARS:
        _login_failure_limiter.hit(
            _login_failure_key(request, username), LOGIN_MAX_FAILURES, LOGIN_WINDOW_SECONDS
        )
        request.session.pop("user", None)
        request.session["login_error"] = "اسم المستخدم أو كلمة المرور غير صحيحة."
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    failure_key = _login_failure_key(request, username)
    if _login_failure_limiter.is_limited(failure_key, LOGIN_MAX_FAILURES, LOGIN_WINDOW_SECONDS):
        response = _security_html(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "محاولات دخول كثيرة",
            "تم إيقاف محاولات الدخول مؤقتاً. انتظر بضع دقائق ثم حاول مرة أخرى.",
        )
        response.headers["Retry-After"] = str(LOGIN_WINDOW_SECONDS)
        return response

    user = USERS.get(username)
    # Always run the KDF, even for unknown users, so timing does not reveal valid names.
    stored_hash = user["password"] if user else _DUMMY_PASSWORD_HASH
    if user and verify_password(password, stored_hash):
        _login_failure_limiter.reset(failure_key)
        # Rotate a brand-new session on login: prevents fixation and drops stale data.
        request.session.clear()
        issued_at = time.time()
        request.session["user"] = public_user(username, user)
        request.session["issued_at"] = issued_at
        request.session["last_seen"] = issued_at
        _ensure_csrf_token(request)

        role = user.get("role")
        if role == "admin":
            return RedirectResponse(url="/doctor", status_code=status.HTTP_303_SEE_OTHER)
        elif role == "secretary":
            return RedirectResponse(url="/secretary", status_code=status.HTTP_303_SEE_OTHER)
        elif role == "technician":
            return RedirectResponse(url="/technician", status_code=status.HTTP_303_SEE_OTHER)

    _login_failure_limiter.hit(failure_key, LOGIN_MAX_FAILURES, LOGIN_WINDOW_SECONDS)
    request.session.pop("user", None)
    request.session["login_error"] = "اسم المستخدم أو كلمة المرور غير صحيحة."
    return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

@app.get("/view-scan/{record_id}", response_class=HTMLResponse)
def view_scan(request: Request, record_id: int, series: str = "0", db: Session = Depends(get_db)):
    """عارض DICOM الطبي للأدمن: يعرض سلسلة واحدة متوافقة، مع تبديل بين السلاسل.

    DWV يرفض الستاك الواحد الذي يخلط ``SeriesInstanceUID`` مختلفة أو شرائح غير
    متوافقة هندسياً ("Cannot append a slice with different SeriesInstanceUID").
    لذلك نجمّع الملفات على الخادم حسب السلسلة ثم حسب بصمة التوافق، ونعرض السلسلة
    المختارة (الأكبر افتراضياً) مع واجهة تبديل واضحة بين بقية السلاسل.
    """
    if "user" not in request.session or request.session["user"]["role"] != "admin":
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    record = db.query(PatientRecord).filter(PatientRecord.id == record_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="السجل غير موجود")

    dicom_urls = []
    source = record.dicom_file or ""
    if source:
        dicom_urls = [p.strip() for p in source.split(",") if p.strip()]
    # للتوافق مع السجلات القديمة بدون dicom_file: استخدم image_path فقط إذا كان DICOM فعلياً
    if not dicom_urls and record.image_path:
        dicom_urls = [
            p.strip() for p in record.image_path.split(",")
            if p.strip().lower().endswith(".dcm")
        ]
    # إبقِ فقط المسارات القابلة للحل والملفات الموجودة فعلياً لتجنب 404 في العارض
    dicom_urls = [
        p for p in dicom_urls
        if (fs := _upload_fs_path(p)) and os.path.isfile(fs)
    ]

    series_groups, skipped_count = _group_dicom_series(dicom_urls, record.id)

    try:
        requested_series = int(series)
    except (TypeError, ValueError):
        requested_series = 0
    if series_groups and 0 <= requested_series < len(series_groups):
        active_index = requested_series
    else:
        # Garbage or out-of-range selection falls back to the default (largest) series.
        active_index = 0
    active_urls = series_groups[active_index]["urls"] if series_groups else []
    active_slices = series_groups[active_index].get("slices", []) if series_groups else []
    for index, group in enumerate(series_groups):
        group["active"] = index == active_index

    template = env.get_template("view_scan.html")
    return HTMLResponse(content=template.render(
        request=request,
        record=record,
        dicom_urls=active_urls,
        dicom_slices=active_slices,
        dicom_series=series_groups,
        active_series=active_index,
        skipped_count=skipped_count
    ))


@app.get("/view-png/{record_id}", response_class=HTMLResponse)
@app.get("/doctor/view-images/{record_id}", response_class=HTMLResponse)
def view_png_preview(record_id: int, request: Request, db: Session = Depends(get_db)):
    """معاينة PNG عالية الدقة للأدمن (سريعة وخفيفة دون مكتبات DICOM)."""
    if "user" not in request.session or request.session["user"]["role"] != "admin":
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    record = db.query(PatientRecord).filter(PatientRecord.id == record_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="السجل غير موجود")

    image_urls = []
    if record.image_path:
        image_urls = [p.strip() for p in record.image_path.split(",") if p.strip()]
    # عرض الصور القابلة للعرض فقط: مدخلات .dcm الاحتياطية تظهر كصور مكسورة في المعرض
    image_urls = [p for p in image_urls if _is_raster_image_entry(p)]
    # إبقِ فقط الملفات الموجودة فعلياً لتجنب روابط صور مكسورة
    image_urls = [
        p for p in image_urls
        if (fs := _upload_fs_path(p)) and os.path.isfile(fs)
    ]

    template = env.get_template("view_png.html")
    return HTMLResponse(content=template.render(
        request=request,
        record=record,
        image_urls=image_urls
    ))

@app.get("/doctor", response_class=HTMLResponse)
def doctor_dashboard(request: Request, db: Session = Depends(get_db)):
    if "user" not in request.session or request.session["user"]["role"] != "admin":
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    if purge_enabled():
        cleanup_old_records(db)
    records = db.query(PatientRecord).all()
    template = env.get_template("doctor.html")
    return _html_no_store(template.render(request=request, records=records, user=request.session["user"]))


@app.get("/doctor/report/{record_id}", response_class=HTMLResponse)
def doctor_report_view(record_id: int, request: Request, db: Session = Depends(get_db)):
    """Admin-only report view: record basics + saved report + QR, and no imaging section.

    The public patient portal (``/patient/{token}``) is deliberately untouched; this
    page exists so the admin dashboard can open a report **in the same tab**.
    """
    if "user" not in request.session or request.session["user"]["role"] != "admin":
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    record = db.query(PatientRecord).filter(PatientRecord.id == record_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="السجل غير موجود")

    # Only surface a QR whose file actually exists, so the page never shows a broken image.
    qr_available = bool(record.qr_code) and record.qr_code != "temp.png"
    if qr_available:
        qr_fs = _qr_fs_path(record.qr_code)
        qr_available = bool(qr_fs) and os.path.isfile(qr_fs)

    template = env.get_template("admin_report.html")
    return _html_no_store(template.render(
        request=request,
        record=record,
        user=request.session["user"],
        qr_available=qr_available,
    ))


@app.post("/doctor/delete/{record_id}")
def doctor_delete_record(
    record_id: int,
    request: Request,
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    if "user" not in request.session or request.session["user"]["role"] != "admin":
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    csrf_error = csrf_token_error(request, csrf_token)
    if csrf_error:
        return _csrf_error_response(request)

    record = db.query(PatientRecord).filter(PatientRecord.id == record_id).first()
    if record:
        # Collect paths first, commit the DB deletion, then remove files. This avoids a
        # failed commit leaving the database pointing at already-deleted PHI assets.
        asset_paths = _record_asset_fs_paths(record)
        db.delete(record)
        try:
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("delete: admin failed to remove record id=%s", record_id)
            return _security_html(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "تعذر حذف السجل",
                "حدث خطأ أثناء حذف السجل. لم يتم حذف أي ملف.",
            )
        for root_dir, fs_path in asset_paths:
            _remove_if_inside(root_dir, fs_path)
        logger.info("delete: admin permanently removed record id=%s", record_id)

    return RedirectResponse(url="/doctor", status_code=status.HTTP_303_SEE_OTHER)

# --- مسارات الأرشيف ---

# Path parameters that select a date are display/lookup keys, not free text. Rejecting
# malformed shapes early keeps stored-value matching and links predictable.
_ARCHIVE_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_ARCHIVE_DAY_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")


def _invalid_archive_period() -> HTMLResponse:
    return _security_html(
        status.HTTP_404_NOT_FOUND,
        "الفترة غير موجودة",
        "تحقق من صيغة الشهر أو اليوم ثم حاول مرة أخرى.",
    )


@app.get("/doctor/archive", response_class=HTMLResponse)
def archive_home(request: Request):
    if "user" not in request.session or request.session["user"]["role"] != "admin":
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    
    html_content = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
    <meta charset="UTF-8">
    <title>أرشيف الفحوصات الطبية الهرمي</title>
    <style>
        body { font-family: Tahoma, sans-serif; background: #f8fafc; margin: 0; padding: 40px; color: #1e293b; }
        .container { max-width: 900px; background: white; margin: auto; padding: 30px; border-radius: 12px; box-shadow: 0 4px 20px rgba(0,0,0,0.05); border: 1px solid #e2e8f0; text-align: center; }
        h2 { color: #1e3a8a; margin-bottom: 5px; }
        p { color: #64748b; margin-bottom: 30px; font-size: 14px; }
        .grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 20px; margin-bottom: 30px; }
        .card { background: #f1f5f9; border: 1px solid #cbd5e1; padding: 25px; border-radius: 8px; text-decoration: none; color: #1e3a8a; font-weight: bold; font-size: 18px; transition: 0.2s; display: block; }
        .card:hover { background: #1e3a8a; color: white; transform: translateY(-2px); }
        .btn-back { background: #64748b; color: white; padding: 10px 20px; border-radius: 6px; text-decoration: none; font-weight: bold; font-size: 14px; display: inline-block; }
    </style>
</head>
<body>
    <div class="container">
        <h2>أرشيف الفحوصات الطبية الهرمي</h2>
        <p>اختر نوع الجهاز (Modality) لعرض أرشيف الفحوصات حسب الترتيب الزمني</p>
        <div class="grid">
            <a href="/doctor/archive/CT" class="card">📁 أرشيف الطبقي المحوري (CT)</a>
            <a href="/doctor/archive/MRI" class="card">📁 أرشيف الرنين المغناطيسي (MRI)</a>
            <a href="/doctor/archive/X-Ray" class="card">📁 أرشيف الأشعة السينية (X-Ray)</a>
            <a href="/doctor/archive/Echo" class="card">📁 أرشيف الأمواج فوق الصوتية (Echo)</a>
        </div>
        <a href="/doctor" class="btn-back">← العودة إلى لوحة تحكم الأدمن</a>
    </div>
</body>
</html>"""
    return _html_no_store(html_content)

@app.get("/doctor/archive/{modality}", response_class=HTMLResponse)
def archive_months(modality: str, request: Request, db: Session = Depends(get_db)):
    if "user" not in request.session or request.session["user"]["role"] != "admin":
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    try:
        records = db.query(PatientRecord).all()
        mod_records = [r for r in records if r.modality and r.modality.strip().lower() == modality.strip().lower()]
        months = sorted(list(set([str(r.created_at)[:7] for r in mod_records if r.created_at and len(str(r.created_at)) >= 7])), reverse=True)
        safe_modality = html.escape(modality, quote=True)
        months_html = "".join(
            [f'<a href="/doctor/archive/{safe_modality}/{html.escape(m, quote=True)}" class="item">📅 شهر: {html.escape(m, quote=True)}</a>' for m in months]
        ) if months else '<div class="no-data">لا توجد سجلات مسجلة لهذا الجهاز.</div>'

        html_content = f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
    <meta charset="UTF-8">
    <title>أرشيف الشهور - {safe_modality}</title>
    <style>
        body {{ font-family: Tahoma, sans-serif; background: #f8fafc; margin: 0; padding: 40px; color: #1e293b; }}
        .container {{ max-width: 800px; background: white; margin: auto; padding: 30px; border-radius: 12px; box-shadow: 0 4px 20px rgba(0,0,0,0.05); border: 1px solid #e2e8f0; text-align: center; }}
        h2 {{ color: #1e3a8a; margin-bottom: 25px; }}
        .list {{ display: flex; flex-direction: column; gap: 12px; margin-bottom: 30px; }}
        .item {{ background: #f8fafc; border: 1px solid #cbd5e1; padding: 15px; border-radius: 6px; text-decoration: none; color: #2563eb; font-weight: bold; font-size: 16px; display: block; }}
        .item:hover {{ background: #2563eb; color: white; }}
        .btn-back {{ background: #64748b; color: white; padding: 10px 20px; border-radius: 6px; text-decoration: none; font-weight: bold; font-size: 14px; display: inline-block; }}
        .no-data {{ color: #64748b; padding: 20px; }}
    </style>
</head>
<body>
    <div class="container">
        <h2>أرشيف الشهور لجهاز: {safe_modality}</h2>
        <div class="list">{months_html}</div>
        <a href="/doctor/archive" class="btn-back">← العودة لاختيار الأجهزة</a>
    </div>
</body>
</html>"""
        return _html_no_store(html_content)
    except Exception:
        # Log the detail server-side; never render an exception or a path to the client.
        logger.exception("archive: failed to render months for modality=%r", modality)
        return _security_html(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "تعذر عرض الأرشيف",
            "حدث خطأ غير متوقع. حاول مرة أخرى.",
        )

@app.get("/doctor/archive/{modality}/{month}", response_class=HTMLResponse)
def archive_days(modality: str, month: str, request: Request, db: Session = Depends(get_db)):
    if "user" not in request.session or request.session["user"]["role"] != "admin":
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    if not _ARCHIVE_MONTH_RE.match(month):
        return _invalid_archive_period()
    try:
        records = db.query(PatientRecord).all()
        mod_records = [r for r in records if r.modality and r.modality.strip().lower() == modality.strip().lower()]
        month_records = [r for r in mod_records if r.created_at and str(r.created_at).startswith(month)]
        days = sorted(list(set([str(r.created_at)[:10] for r in month_records if len(str(r.created_at)) >= 10])), reverse=True)
        safe_modality = html.escape(modality, quote=True)
        safe_month = html.escape(month, quote=True)
        days_html = "".join(
            [f'<a href="/doctor/archive/{safe_modality}/{safe_month}/{html.escape(d, quote=True)}" class="item">📆 يوم: {html.escape(d, quote=True)}</a>' for d in days]
        ) if days else '<div class="no-data">لا توجد سجلات في هذا الشهر.</div>'

        html_content = f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
    <meta charset="UTF-8">
    <title>أرشيف الأيام - {safe_month}</title>
    <style>
        body {{ font-family: Tahoma, sans-serif; background: #f8fafc; margin: 0; padding: 40px; color: #1e293b; }}
        .container {{ max-width: 800px; background: white; margin: auto; padding: 30px; border-radius: 12px; box-shadow: 0 4px 20px rgba(0,0,0,0.05); border: 1px solid #e2e8f0; text-align: center; }}
        h2 {{ color: #1e3a8a; margin-bottom: 25px; }}
        .list {{ display: flex; flex-direction: column; gap: 12px; margin-bottom: 30px; }}
        .item {{ background: #f8fafc; border: 1px solid #cbd5e1; padding: 15px; border-radius: 6px; text-decoration: none; color: #16a34a; font-weight: bold; font-size: 16px; display: block; }}
        .item:hover {{ background: #16a34a; color: white; }}
        .btn-back {{ background: #64748b; color: white; padding: 10px 20px; border-radius: 6px; text-decoration: none; font-weight: bold; font-size: 14px; display: inline-block; }}
        .no-data {{ color: #64748b; padding: 20px; }}
    </style>
</head>
<body>
    <div class="container">
        <h2>أرشيف الأيام لشهر: {safe_month} ({safe_modality})</h2>
        <div class="list">{days_html}</div>
        <a href="/doctor/archive/{safe_modality}" class="btn-back">← العودة للشهور</a>
    </div>
</body>
</html>"""
        return _html_no_store(html_content)
    except Exception:
        logger.exception("archive: failed to render days for modality=%r month=%r", modality, month)
        return _security_html(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "تعذر عرض الأرشيف",
            "حدث خطأ غير متوقع. حاول مرة أخرى.",
        )

@app.get("/doctor/archive/{modality}/{month}/{day}", response_class=HTMLResponse)
def archive_records(modality: str, month: str, day: str, request: Request, db: Session = Depends(get_db)):
    if "user" not in request.session or request.session["user"]["role"] != "admin":
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    if not _ARCHIVE_MONTH_RE.match(month) or not _ARCHIVE_DAY_RE.match(day) or not day.startswith(month):
        return _invalid_archive_period()
    try:
        records = db.query(PatientRecord).all()
        mod_records = [r for r in records if r.modality and r.modality.strip().lower() == modality.strip().lower()]
        day_records = [r for r in mod_records if r.created_at and str(r.created_at).startswith(day)]

        safe_modality = html.escape(modality, quote=True)
        safe_month = html.escape(month, quote=True)
        safe_day = html.escape(day, quote=True)
        archive_next = html.escape(f"/doctor/archive/{modality}/{month}/{day}", quote=True)
        csrf_field = html.escape(_ensure_csrf_token(request), quote=True)

        rows_html = ""
        if day_records:
            for record in day_records:
                qr_element = '<span>-</span>'
                if record.qr_code and record.qr_code != "temp.png":
                    qr_url = html.escape(qr_src(record.qr_code), quote=True)
                    qr_element = f'<img src="{qr_url}" class="qr-img" alt="QR">'
                patient_link = html.escape(patient_url(record.id, str(request.base_url)), quote=True)
                rows_html += f"""
                <tr>
                    <td><b>#{record.id}</b></td>
                    <td>{html.escape(record.patient_name or "", quote=True)}</td>
                    <td>{html.escape(record.birth_date or "", quote=True)}</td>
                    <td>
                        <a href="/view-scan/{record.id}" class="btn" style="background: #2563eb; margin-bottom: 5px; display:block;">عارض DICOM الطبي</a>
                        <a href="/view-png/{record.id}" class="btn" style="background: #0284c7; display:block;">معاينة PNG عالية الدقة</a>
                    </td>
                    <td>{qr_element}</td>
                    <td>
                        <form action="/save-report" method="post">
                            <input type="hidden" name="csrf_token" value="{csrf_field}">
                            <input type="hidden" name="record_id" value="{record.id}">
                            <input type="hidden" name="next" value="{archive_next}">
                            <textarea name="report">{html.escape(clean_report_text(record.report), quote=True)}</textarea>
                            <br><button type="submit" class="btn-save" style="margin-top: 5px;">حفظ التقرير</button>
                        </form>
                    </td>
                    <td>
                        <a href="/download-report/{record.id}" class="btn" style="background: #0284c7; margin-bottom: 5px; display: block;">Word / طباعة</a>
                        <a href="{patient_link}" target="_blank" rel="noopener noreferrer" class="btn" style="background: #9333ea; display: block; margin-bottom: 5px;">QR</a>
                        <form action="/doctor/delete/{record.id}" method="post" onsubmit="return confirm('هل أنت متأكد من حذف هذا السجل والصور نهائياً؟');">
                            <input type="hidden" name="csrf_token" value="{csrf_field}">
                            <button type="submit" class="btn" style="background: #dc2626; border:none; cursor:pointer; width:100%;">حذف السجل</button>
                        </form>
                    </td>
                </tr>"""
        else:
            rows_html = '<tr><td colspan="7" style="padding: 30px; color: #64748b;">لا توجد سجلات في هذا اليوم.</td></tr>'

        html_content = f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
    <meta charset="UTF-8">
    <title>سجلات تاريخ: {safe_day}</title>
    <style>
        body {{ font-family: Tahoma, sans-serif; background: #f8fafc; margin: 0; padding: 30px; color: #1e293b; }}
        .container {{ max-width: 1250px; background: white; margin: auto; padding: 30px; border-radius: 12px; box-shadow: 0 4px 20px rgba(0,0,0,0.04); border: 1px solid #e2e8f0; }}
        .header h2 {{ color: #1e3a8a; margin: 0; font-size: 20px; }}
        table {{ width: 100%; border-collapse: collapse; margin-top: 15px; margin-bottom: 25px; }}
        th, td {{ border: 1px solid #e2e8f0; padding: 12px 10px; text-align: center; font-size: 13px; vertical-align: middle; }}
        th {{ background: #1e3a8a; color: white; }}
        tr:nth-child(even) {{ background: #f8fafc; }}
        .qr-img {{ width: 50px; height: 50px; object-fit: contain; border: 1px solid #cbd5e1; border-radius: 4px; padding: 2px; background: white; }}
        .btn {{ background: #2563eb; color: white; padding: 6px 12px; border-radius: 6px; text-decoration: none; font-weight: bold; font-size: 13px; display: inline-block; }}
        .btn-save {{ background: #16a34a; border: none; cursor: pointer; padding: 6px 14px; color: white; border-radius: 6px; font-weight: bold; font-size: 13px; }}
        textarea {{ width: 100%; height: 60px; padding: 8px; border: 1px solid #cbd5e1; border-radius: 6px; font-family: Tahoma; font-size: 13px; }}
        .btn-back {{ background: #64748b; color: white; padding: 10px 20px; border-radius: 6px; text-decoration: none; font-weight: bold; font-size: 14px; display: inline-block; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header"><h2>سجلات الفحوصات ليوم: {safe_day} ({safe_modality})</h2></div>
        <table>
            <thead>
                <tr>
                    <th>رقم السجل</th>
                    <th>اسم المريض</th>
                    <th>تاريخ الولادة</th>
                    <th>صور/لقطات الفحص</th>
                    <th>رمز الـ QR</th>
                    <th>التقرير الطبي التشخيصي</th>
                    <th>الإجراءات</th>
                </tr>
            </thead>
            <tbody>{rows_html}</tbody>
        </table>
        <a href="/doctor/archive/{safe_modality}/{safe_month}" class="btn-back">← العودة للأشهر</a>
    </div>
</body>
</html>"""
        return _html_no_store(html_content)
    except Exception:
        logger.exception(
            "archive: failed to render records for modality=%r month=%r day=%r",
            modality,
            month,
            day,
        )
        return _security_html(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "تعذر عرض الأرشيف",
            "حدث خطأ غير متوقع. حاول مرة أخرى.",
        )

@app.get("/secretary", response_class=HTMLResponse)
def secretary_dashboard(request: Request, db: Session = Depends(get_db)):
    if "user" not in request.session or request.session["user"]["role"] != "secretary":
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    records = db.query(PatientRecord).all()
    template = env.get_template("secretary.html")
    return _html_no_store(template.render(request=request, records=records, user=request.session["user"], success=request.query_params.get("success")))
@app.post("/technician/delete/{record_id}")
def technician_delete_record(
    record_id: int,
    request: Request,
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = request.session.get("user")
    if not user or user["role"] != "technician":
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    csrf_error = csrf_token_error(request, csrf_token)
    if csrf_error:
        return _csrf_error_response(request)

    # البحث المباشر عن السجل برقم الـ ID وحذفه من الجدول المركزي المشترك
    record = db.query(PatientRecord).filter(PatientRecord.id == record_id).first()
    if record:
        # Technicians may only manage records for their own modality; the dashboard is
        # filtered, but the route must enforce the same ownership boundary.
        if (record.modality or "").strip().lower() != (user.get("modality") or "").strip().lower():
            return _security_html(
                status.HTTP_403_FORBIDDEN,
                "غير مصرح",
                "لا يمكنك حذف سجل لا يخص جهازك.",
            )
        # Collect paths first, commit the DB deletion, then remove files.
        asset_paths = _record_asset_fs_paths(record)
        db.delete(record)
        try:
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("delete: technician failed to remove record id=%s", record_id)
            return _security_html(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "تعذر حذف السجل",
                "حدث خطأ أثناء حذف السجل. لم يتم حذف أي ملف.",
            )
        for root_dir, fs_path in asset_paths:
            _remove_if_inside(root_dir, fs_path)
        logger.info("delete: technician permanently removed record id=%s", record_id)

    return RedirectResponse(url="/technician", status_code=status.HTTP_303_SEE_OTHER)
@app.get("/secretary/qr-preview/{record_id}", response_class=HTMLResponse)
def secretary_qr_preview(record_id: int, request: Request, db: Session = Depends(get_db)):
    # 1. التحقق الأمني من صلاحية السكرتارية
    user = request.session.get("user")
    if not user or user.get("role") != "secretary":
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    
    # 2. جلب السجل من قاعدة البيانات
    record = db.query(PatientRecord).filter(PatientRecord.id == record_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="السجل غير موجود في النظام")
    
    # 3. Render the same branded report layout the admin report view uses, while
    # keeping the editable report form and the print-sync contract intact.
    report_text = clean_report_text(record.report)

    # Never print a broken image: the QR panel only renders when the file is on disk.
    qr_available = bool(record.qr_code) and record.qr_code != "temp.png"
    if qr_available:
        qr_fs = _qr_fs_path(record.qr_code)
        qr_available = bool(qr_fs) and os.path.isfile(qr_fs)

    template = env.get_template("secretary_preview.html")
    return _html_no_store(template.render(
        request=request,
        record=record,
        report_text=report_text,
        printable_report=report_text or _PENDING_REPORT_TEXT,
        pending_report_text=_PENDING_REPORT_TEXT,
        next_url=f"/secretary/qr-preview/{record.id}",
        qr_available=qr_available,
    ))


@app.post("/save-report")
@app.post("/save-report-inline", include_in_schema=False, deprecated=True)
def save_report(
    request: Request,
    record_id: int = Form(...),
    report: str = Form(""),
    next_url: str = Form("", alias="next"),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    """The single report writer, reached from every dashboard and the QR preview.

    ``/save-report-inline`` is the pre-Ticket-03 name and shares this exact function
    object; it exists so a browser tab holding the old preview page still works.

    Dashboards submit via ``fetch`` with ``Accept: application/json`` so the UI can show
    success/failure inline without a full reload; plain form posts keep the historical
    303 redirect behaviour. A failed write is rolled back and reported loudly — never
    swallowed.
    """
    wants_json = "application/json" in request.headers.get("accept", "").lower()

    def error_response(message: str, status_code: int, back_url: str = "/doctor"):
        if wants_json:
            return JSONResponse(status_code=status_code, content={"ok": False, "error": message})
        # Non-JS clients get a readable page instead of a silent redirect or raw 500.
        template = env.get_template("report_error.html")
        return HTMLResponse(
            status_code=status_code,
            content=template.render(request=request, message=message, back_url=back_url),
        )

    user = request.session.get("user")
    role = user.get("role") if user else None
    if role not in {"admin", "secretary"}:
        if wants_json:
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"ok": False, "error": "انتهت الجلسة أو لا تملك صلاحية حفظ التقرير. سجّل الدخول من جديد."},
            )
        # Check the gate before the query: an outsider must not even learn which ids exist.
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    back_url = "/doctor" if role == "admin" else "/secretary"
    csrf_error = csrf_token_error(request, csrf_token)
    if csrf_error:
        return _csrf_error_response(request)
    if len(report or "") > MAX_REPORT_CHARS:
        return error_response(
            f"التقرير أطول من الحد المسموح ({MAX_REPORT_CHARS} حرفاً). اختصره ثم حاول مرة أخرى.",
            status.HTTP_400_BAD_REQUEST,
            back_url,
        )

    record = db.query(PatientRecord).filter(PatientRecord.id == record_id).first()
    if record is None:
        return error_response("السجل غير موجود أو تم حذفه.", status.HTTP_404_NOT_FOUND, back_url)

    # Store exactly what the operator wrote: trim outer whitespace and drop the
    # system placeholder if an older editor appended the report after it.
    saved_report = clean_report_text(report)

    try:
        record.report = saved_report
        # Mint before the commit: a QR failure must not leave the record half-saved.
        record.qr_code = write_qr(record.id, public_base_url(request))
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("report: failed to save record id=%s role=%s", record_id, role)
        return error_response(
            "تعذر حفظ التقرير بسبب خطأ في الخادم. لم يُحفظ أي تغيير — حاول مرة أخرى.",
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            back_url,
        )

    logger.info("report: saved record id=%s role=%s", record_id, role)

    if wants_json:
        return JSONResponse(content={
            "ok": True,
            "record_id": record.id,
            # `report_text` is the explicit alias newer clients read; `report` stays for
            # existing dashboards/scripts that already expect it.
            "report": record.report,
            "report_text": record.report,
            "patient_name": record.patient_name,
            "birth_date": record.birth_date,
            "modality": record.modality,
            "qr_code": record.qr_code,
            "qr_src": qr_src(record.qr_code),
            "message": "تم حفظ التقرير بنجاح.",
        })

    fallback = "/doctor" if role == "admin" else "/secretary"
    return RedirectResponse(
        url=safe_next_path(next_url, fallback),
        status_code=status.HTTP_303_SEE_OTHER,
    )

@app.get("/download-report/{record_id}")
def download_report(record_id: int, request: Request, db: Session = Depends(get_db)):
    user = request.session.get("user")
    if not user:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    # Reports are clinical documents: only the roles that own the report workflow may
    # export them. Technicians upload images and never see the written report.
    if user.get("role") not in {"admin", "secretary"}:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    
    record = db.query(PatientRecord).filter(PatientRecord.id == record_id).first()
    if record is None:
        raise HTTPException(status_code=404, detail="السجل غير موجود")

    # The export is a Word-readable HTML document with an explicit A4 page box, so the
    # printed report keeps the same margins and type sizes as the on-screen report page.
    qr_available = bool(record.qr_code) and record.qr_code != "temp.png"
    if qr_available:
        qr_fs = _qr_fs_path(record.qr_code)
        qr_available = bool(qr_fs) and os.path.isfile(qr_fs)

    qr_block = ""
    if qr_available:
        qr_url = f"{public_base_url(request)}/static/qrs/{record.qr_code}"
        qr_block = (
            '<p class="qr"><img src="%s" width="159" height="159" alt="QR"></p>'
            % html.escape(qr_url, quote=True)
        )

    def esc(value):
        return html.escape(str(value if value not in (None, "") else "-"), quote=True)

    report_text = clean_report_text(record.report) or "لا يوجد تقرير محفوظ."

    file_content = f"""<!DOCTYPE html>
<html xmlns:o="urn:schemas-microsoft-com:office:office" xmlns:w="urn:schemas-microsoft-com:office:word" lang="ar" dir="rtl">
<head>
    <meta charset="UTF-8">
    <title>تقرير المريض #{record.id}</title>
    <style>
        @page WordSection1 {{ size: 21cm 29.7cm; margin: 14mm; }}
        div.WordSection1 {{ page: WordSection1; }}
        body {{ font-family: Tahoma, "Segoe UI", sans-serif; font-size: 11.5pt; line-height: 1.8; color: #111827; direction: rtl; }}
        h1 {{ margin: 0 0 4mm; padding-bottom: 3mm; border-bottom: 2px solid #004f80; font-size: 16pt; color: #00407a; text-align: center; }}
        h2 {{ margin: 4mm 0 2mm; font-size: 11.5pt; color: #00407a; }}
        table {{ width: 100%; border-collapse: collapse; margin: 0 0 4mm; }}
        th, td {{ border: 1px solid #94a3b8; padding: 2mm 3mm; font-size: 11pt; text-align: right; }}
        th {{ width: 32%; background: #eef4f9; color: #00407a; }}
        .report {{ white-space: pre-wrap; border: 1px solid #94a3b8; padding: 4mm; font-size: 11.5pt; }}
        .qr {{ margin: 4mm 0 0; text-align: center; }}
    </style>
</head>
<body>
<div class="WordSection1">
    <h1>مركز التشخيص الطبي والتصوير الشعاعي</h1>
    <table>
        <tr><th>رقم السجل</th><td>#{record.id}</td></tr>
        <tr><th>اسم المريض</th><td>{esc(record.patient_name)}</td></tr>
        <tr><th>تاريخ الولادة</th><td>{esc(record.birth_date)}</td></tr>
        <tr><th>نوع الفحص</th><td>{esc(record.modality)}</td></tr>
        <tr><th>تاريخ الإنشاء</th><td>{esc(record.created_at)}</td></tr>
    </table>
    <h2>التقرير الطبي التشخيصي</h2>
    <div class="report">{esc(report_text)}</div>
    {qr_block}
</div>
</body>
</html>
"""
    return Response(
        content=file_content,
        media_type="application/msword",
        headers={
            "Content-Disposition": f"attachment; filename=Patient_Report_{record.id}.doc",
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )

@app.get("/technician", response_class=HTMLResponse)
def technician_dashboard(request: Request, db: Session = Depends(get_db)):
    if "user" not in request.session or request.session["user"]["role"] != "technician":
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    
    user_modality = request.session["user"]["modality"]
    records = db.query(PatientRecord).filter(PatientRecord.modality == user_modality).all()
    
    template = env.get_template("technician.html")
    return _html_no_store(template.render(request=request, user=request.session["user"], records=records, success=request.query_params.get("success")))


# --- upload validation --------------------------------------------------------------
# A file name and its declared Content-Type are attacker-controlled. The checks below
# use the actual bytes (Pillow/Pydicom), a strict extension allow-list, a generated
# ASCII-only name, and hard size/count limits. Anything rejected is never written.

IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
DICOM_EXTENSIONS = frozenset({".dcm", ".dicom", ".ima"})
_PIL_EXTENSION_BY_FORMAT = {
    "PNG": ".png",
    "JPEG": ".jpg",
    "GIF": ".gif",
    "WEBP": ".webp",
    "BMP": ".bmp",
}
_DANGEROUS_CONTENT_TYPES = ("text/html", "application/javascript", "image/svg+xml", "text/xml")
_ALLOWED_MODALITIES = frozenset({"ct", "mri", "x-ray", "xray", "echo"})


class UploadValidationError(Exception):
    """A safe, user-facing upload rejection; the message never contains internals."""

    def __init__(self, message: str, status_code: int = status.HTTP_400_BAD_REQUEST):
        super().__init__(message)
        self.status_code = status_code


def _safe_filename_stem(value: str) -> str:
    """Reduce an untrusted original name to a short ASCII stem."""
    name = (value or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem = Path(name).stem
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    return (stem[:72] or "scan")


def _build_upload_filename(original: str, extension: str) -> str:
    prefix = f"{datetime.datetime.now().strftime('%Y%m%d%H%M%S%f')}_{uuid.uuid4().hex[:8]}"
    return f"{prefix}_{_safe_filename_stem(original)}{extension}"


def _classify_upload(filename: str, contents: bytes, content_type: str | None) -> tuple[str, str]:
    """Return ``("image"|"dicom", extension)`` after validating the actual bytes."""
    extension = os.path.splitext((filename or "").replace("\\", "/").rsplit("/", 1)[-1])[1].lower()
    declared_type = (content_type or "").strip().lower()

    if any(dangerous in declared_type for dangerous in _DANGEROUS_CONTENT_TYPES):
        raise UploadValidationError("نوع الملف غير مدعوم.", status.HTTP_415_UNSUPPORTED_MEDIA_TYPE)

    looks_dicom = extension in DICOM_EXTENSIONS or contents[128:132] == b"DICM"
    if looks_dicom:
        try:
            dataset = pydicom.dcmread(io.BytesIO(contents), stop_before_pixels=True, force=True)
        except Exception:
            raise UploadValidationError("ملف DICOM غير صالح أو تالف.", status.HTTP_415_UNSUPPORTED_MEDIA_TYPE)
        if not getattr(dataset, "SOPClassUID", None) and not getattr(dataset, "Rows", None):
            raise UploadValidationError("ملف DICOM غير صالح أو تالف.", status.HTTP_415_UNSUPPORTED_MEDIA_TYPE)
        return "dicom", ".dcm"

    if extension not in IMAGE_EXTENSIONS:
        raise UploadValidationError(
            "نوع الملف غير مسموح. المسموح: صور PNG/JPG/GIF/WEBP/BMP أو ملفات DICOM.",
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
        )

    try:
        with Image.open(io.BytesIO(contents)) as image:
            detected_format = (image.format or "").upper()
            width, height = image.size
            image.verify()
    except Exception:
        raise UploadValidationError("ملف الصورة تالف أو غير قابل للقراءة.", status.HTTP_415_UNSUPPORTED_MEDIA_TYPE)

    if detected_format not in _PIL_EXTENSION_BY_FORMAT:
        raise UploadValidationError("صيغة الصورة غير مدعومة.", status.HTTP_415_UNSUPPORTED_MEDIA_TYPE)
    if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
        raise UploadValidationError("أبعاد الصورة أكبر من الحد المسموح.", status.HTTP_413_CONTENT_TOO_LARGE)
    return "image", _PIL_EXTENSION_BY_FORMAT[detected_format]


async def _read_upload_limited(file: UploadFile, remaining_total: int) -> bytes:
    """Read an upload without allowing memory exhaustion from a lying Content-Length."""
    declared_size = getattr(file, "size", None)
    if isinstance(declared_size, int) and declared_size > MAX_UPLOAD_FILE_BYTES:
        raise UploadValidationError("حجم الملف أكبر من الحد المسموح.", status.HTTP_413_CONTENT_TOO_LARGE)

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_UPLOAD_FILE_BYTES:
            raise UploadValidationError("حجم الملف أكبر من الحد المسموح.", status.HTTP_413_CONTENT_TOO_LARGE)
        if total > remaining_total:
            raise UploadValidationError("الحجم الكلي للملفات أكبر من الحد المسموح.", status.HTTP_413_CONTENT_TOO_LARGE)
        chunks.append(chunk)
    if total == 0:
        raise UploadValidationError("الملف فارغ.", status.HTTP_400_BAD_REQUEST)
    return b"".join(chunks)


def _write_upload_file(filename: str, contents: bytes) -> str:
    """Atomically write validated bytes inside UPLOADS_DIR; return the filesystem path."""
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    final_path = os.path.join(UPLOADS_DIR, filename)
    temp_path = f"{final_path}.{uuid.uuid4().hex}.part"
    try:
        with open(temp_path, "wb") as handle:
            handle.write(contents)
        os.replace(temp_path, final_path)
    except Exception:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
        raise
    return final_path


def _dicom_preview_png(contents: bytes) -> bytes | None:
    """Render the first usable DICOM frame to PNG bytes, or ``None`` when unavailable."""
    try:
        dataset = pydicom.dcmread(io.BytesIO(contents))
        pixels = np.asarray(dataset.pixel_array)
        if pixels.ndim == 4:
            pixels = pixels[0]
        if pixels.ndim == 3 and pixels.shape[-1] not in (3, 4):
            # Multi-frame grayscale stack: the middle frame is representative.
            pixels = pixels[len(pixels) // 2]
        if pixels.ndim not in (2, 3):
            return None
        if pixels.shape[0] * pixels.shape[1] > MAX_IMAGE_PIXELS:
            return None
        if pixels.dtype != np.uint8:
            pixels = pixels.astype(float)
            maximum = float(pixels.max()) if pixels.size else 0.0
            if maximum > 0:
                pixels = (pixels / maximum) * 255.0
            pixels = pixels.astype(np.uint8)
        if pixels.ndim == 2 and str(getattr(dataset, "PhotometricInterpretation", "")).upper() == "MONOCHROME1":
            pixels = 255 - pixels
        image = Image.fromarray(pixels)
        buffer = io.BytesIO()
        # Lossless PNG; preserve full frame resolution (no resize/downscale).
        image.save(buffer, format="PNG", optimize=False)
        return buffer.getvalue()
    except Exception:
        return None


def _cleanup_upload_paths(paths: list[str]) -> None:
    for path in paths:
        _remove_if_inside(UPLOADS_DIR, path)


@app.post("/technician/upload")
async def technician_upload(
    request: Request,
    patient_name: str = Form(...),
    birth_date: str = Form(...),
    modality: str = Form(...),
    files: List[UploadFile] = File(...),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db)
):
    user = request.session.get("user")
    if not user or user["role"] != "technician":
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    csrf_error = csrf_token_error(request, csrf_token)
    if csrf_error:
        return _csrf_error_response(request)

    cleanup_paths: list[str] = []
    try:
        patient_name = (patient_name or "").strip()
        if not patient_name:
            raise UploadValidationError("اسم المريض مطلوب.")
        if len(patient_name) > MAX_PATIENT_NAME_CHARS:
            raise UploadValidationError("اسم المريض أطول من الحد المسموح.")

        try:
            datetime.date.fromisoformat((birth_date or "").strip())
        except ValueError:
            raise UploadValidationError("تاريخ الميلاد غير صالح.")

        expected_modality = (user.get("modality") or "").strip().lower()
        submitted_modality = (modality or "").strip().lower()
        if submitted_modality not in _ALLOWED_MODALITIES or submitted_modality != expected_modality:
            raise UploadValidationError("لا يمكنك رفع فحص لجهاز غير مخصص لحسابك.", status.HTTP_403_FORBIDDEN)

        if not files:
            raise UploadValidationError("لم يتم اختيار أي ملف.")
        if len(files) > MAX_UPLOAD_FILES:
            raise UploadValidationError(
                f"عدد الملفات أكبر من الحد المسموح ({MAX_UPLOAD_FILES}).",
                status.HTTP_413_CONTENT_TOO_LARGE,
            )

        os.makedirs(UPLOADS_DIR, exist_ok=True)
        os.makedirs(QRS_DIR, exist_ok=True)

        saved_paths: list[str] = []
        dicom_paths: list[str] = []
        total_bytes = 0

        for file in files:
            if not file.filename:
                continue
            contents = await _read_upload_limited(file, MAX_UPLOAD_TOTAL_BYTES - total_bytes)
            total_bytes += len(contents)
            kind, extension = _classify_upload(file.filename, contents, file.content_type)
            safe_filename = _build_upload_filename(file.filename, extension)
            fs_path = _write_upload_file(safe_filename, contents)
            cleanup_paths.append(fs_path)
            public_url = f"/static/uploads/{safe_filename}"

            if kind == "dicom":
                # Keep the original stack for the DWV viewer, and add a PNG preview when
                # the pixels can be decoded. A preview failure must not discard the file.
                dicom_paths.append(public_url)
                preview = _dicom_preview_png(contents)
                if preview:
                    preview_name = f"{os.path.splitext(safe_filename)[0]}_preview.png"
                    preview_path = _write_upload_file(preview_name, preview)
                    cleanup_paths.append(preview_path)
                    saved_paths.append(f"/static/uploads/{preview_name}")
                else:
                    saved_paths.append(public_url)
            else:
                saved_paths.append(public_url)

        if not saved_paths and not dicom_paths:
            raise UploadValidationError("لم يتم استلام أي ملف صالح.")

        images_string = ",".join(saved_paths)
        dicom_string = ",".join(dicom_paths) if dicom_paths else None

        new_record = PatientRecord(
            patient_name=patient_name,
            birth_date=birth_date.strip(),
            modality=modality.strip(),
            image_path=images_string,
            dicom_file=dicom_string,
            qr_code="temp.png",
        )
        db.add(new_record)
        db.flush()  # assign the id without committing a half-built record
        qr_filename = write_qr(new_record.id, public_base_url(request))
        new_record.qr_code = qr_filename
        qr_fs_path = _qr_fs_path(qr_filename)
        try:
            db.commit()
        except Exception:
            db.rollback()
            if qr_fs_path:
                _remove_if_inside(QRS_DIR, qr_fs_path)
            raise

        return RedirectResponse(url="/technician?success=1", status_code=status.HTTP_303_SEE_OTHER)

    except UploadValidationError as exc:
        db.rollback()
        _cleanup_upload_paths(cleanup_paths)
        logger.warning("upload: rejected upload from user=%s: %s", user.get("username"), exc)
        return _security_html(exc.status_code, "تعذر رفع الملف", str(exc))
    except Exception:
        db.rollback()
        _cleanup_upload_paths(cleanup_paths)
        logger.exception("upload: failed to process upload for user=%s", user.get("username"))
        return _security_html(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "خطأ أثناء الرفع",
            "تعذر حفظ الفحص بسبب خطأ في الخادم. لم يُحفظ أي شيء — حاول مرة أخرى.",
        )



def _patient_not_found() -> HTMLResponse:
    return HTMLResponse(
        content="<div style='font-family:Tahoma; text-align:center; margin-top:50px;'><h3>السجل غير موجود</h3></div>",
        status_code=404,
    )


def legacy_record_id(identifier: str) -> int | None:
    """The record id a pre-token URL names, or ``None`` if it names no usable id.

    ``str.isdigit()`` is True for characters ``int()`` rejects (``"²"``) and for
    strings past CPython's 4300-digit conversion limit, so the conversion itself
    decides. Callers must treat an exception here as "not a legacy URL", never as 500.
    """
    if not identifier.isdigit():
        return None
    try:
        return int(identifier)
    except ValueError:
        return None


def _patient_raster_entries(record: PatientRecord) -> list[str]:
    """Stored upload entries for the record's PNG/JPG previews, in display order."""
    if not record.image_path:
        return []
    entries = [p.strip() for p in record.image_path.split(",") if p.strip()]
    return [p for p in entries if _is_raster_image_entry(p)]


def _patient_image_file(record: PatientRecord, index: int) -> Path | None:
    """Resolve one of the record's preview images to a file inside UPLOADS_DIR.

    The index only ever addresses this database record's own entries, so a token cannot
    reach another record's assets. The resolved path is still containment-checked because
    stored entries are legacy/attacker-influenced data and may contain ``..`` segments.
    """
    entries = _patient_raster_entries(record)
    if index < 0 or index >= len(entries):
        return None
    fs_path = _upload_fs_path(entries[index])
    if not fs_path:
        return None
    try:
        relative = os.path.relpath(fs_path, UPLOADS_DIR)
    except (OSError, ValueError):
        return None
    resolved = _resolve_protected_static_path(UPLOADS_DIR, relative)
    if resolved is None or not resolved.is_file():
        return None
    return resolved


def _patient_record_for_identifier(identifier: str, db: Session) -> PatientRecord | None:
    """Look up the record a signed patient token authorises, or ``None`` if invalid."""
    try:
        record_id = read_patient_token(identifier)
    except (BadData, ValueError, TypeError):
        return None
    return db.query(PatientRecord).filter(PatientRecord.id == record_id).first()


def _download_filename(record_id: int, index: int, resolved: Path) -> str:
    suffix = resolved.suffix.lower()
    if suffix not in _IMAGE_EXTENSIONS:
        suffix = ".png"
    return f"scan_{record_id}_{index + 1}{suffix}"


@app.get("/patient/{identifier}/images/{index}")
def download_patient_image(identifier: str, index: int, db: Session = Depends(get_db)):
    """Download one preview image. The signed token in the path is the credential."""
    record = _patient_record_for_identifier(identifier, db)
    if record is None:
        raise HTTPException(status_code=404, detail="السجل أو الصورة غير موجودة")
    resolved = _patient_image_file(record, index)
    if resolved is None:
        raise HTTPException(status_code=404, detail="الصورة غير موجودة")
    return FileResponse(
        resolved,
        filename=_download_filename(record.id, index, resolved),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/patient/{identifier}/images.zip")
def download_patient_images_zip(identifier: str, db: Session = Depends(get_db)):
    """Bundle every preview image for one record into a single no-store ZIP download."""
    record = _patient_record_for_identifier(identifier, db)
    if record is None:
        raise HTTPException(status_code=404, detail="السجل أو الصور غير موجودة")

    files: list[tuple[int, Path]] = []
    for index in range(len(_patient_raster_entries(record))):
        resolved = _patient_image_file(record, index)
        if resolved is not None:
            files.append((index, resolved))
    if not files:
        raise HTTPException(status_code=404, detail="لا توجد صور للتحميل")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for index, resolved in files:
            archive.write(resolved, arcname=_download_filename(record.id, index, resolved))

    return Response(
        content=buffer.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="patient_{record.id}_images.zip"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/patient/{identifier}", response_class=HTMLResponse)
def print_record(identifier: str, request: Request, db: Session = Depends(get_db)):
    """Public patient page. The signed token in the URL *is* the credential."""
    legacy_id = legacy_record_id(identifier)
    if legacy_id is not None:
        if not legacy_patient_urls_enabled():
            return _patient_not_found()
        # Evidence for retiring the flag: count how many printed labels still arrive this way.
        logger.info("patient: legacy numeric URL used for record id=%s", legacy_id)
        # Relative Location: an absolute one inherits the attacker-controllable Host header.
        return RedirectResponse(
            url=f"/patient/{mint_patient_token(legacy_id)}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    try:
        record_id = read_patient_token(identifier)
    except (BadData, ValueError, TypeError):
        # A 500 here would confirm the token parsed; refuse uniformly instead.
        return _patient_not_found()

    record = db.query(PatientRecord).filter(PatientRecord.id == record_id).first()
    if record is None:
        return _patient_not_found()

    # Raster (PNG/JPG/...) previews shown in the existing PNG/lightbox flow.
    dicom_urls = _patient_raster_entries(record)

    # DICOM files for the in-page medical viewer (same-page mode; lazy-loaded on the client).
    dicom_viewer_urls = []
    dicom_source = (record.dicom_file or "").strip()
    if dicom_source:
        dicom_viewer_urls = [p.strip() for p in dicom_source.split(",") if p.strip()]
    if not dicom_viewer_urls and record.image_path:
        dicom_viewer_urls = [
            p.strip() for p in record.image_path.split(",")
            if p.strip().lower().endswith(".dcm")
        ]
    dicom_viewer_urls = [
        p for p in dicom_viewer_urls
        if (fs := _upload_fs_path(p)) and os.path.isfile(fs)
    ]
    dicom_series_groups, dicom_skipped_count = _group_dicom_series(dicom_viewer_urls, record.id)
    dicom_series_payload = []
    for group in dicom_series_groups:
        dicom_series_payload.append({
            "label": group.get("label") or "Series",
            "count": group.get("count") or len(group.get("urls") or []),
            "urls": list(group.get("urls") or []),
            "slices": [dict(s) for s in (group.get("slices") or [])],
        })
    if dicom_series_payload:
        dicom_series_payload[0]["active"] = True

    # The page itself is authorized by the signed token in the URL; embedded assets need it too.
    patient_token = identifier
    dicom_urls = [
        f"{url}{'&' if '?' in url else '?'}patient_token={patient_token}" for url in dicom_urls
    ]
    for group in dicom_series_payload:
        tokenized = []
        for url in group["urls"]:
            tokenized.append(f"{url}{'&' if '?' in url else '?'}patient_token={patient_token}")
        group["urls"] = tokenized
        for i, sl in enumerate(group.get("slices") or []):
            u = sl.get("url")
            if u:
                sl["url"] = f"{u}{'&' if '?' in u else '?'}patient_token={patient_token}"

    template = env.get_template("patient.html")
    return _html_no_store(template.render(
        request=request,
        record=record,
        dicom_urls=dicom_urls,
        patient_token=patient_token,
        dicom_series=dicom_series_payload,
        dicom_skipped_count=dicom_skipped_count,
    ))
