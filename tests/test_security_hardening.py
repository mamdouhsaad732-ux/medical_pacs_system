"""Security hardening regression tests.

These pin the controls added in the cybersecurity audit: secure session cookies,
CSRF/same-origin enforcement on writes, security headers, session expiry, upload
validation, report export authorization, and disabled API docs.
"""

import os
import re

import pytest

import main
from conftest import ONE_PIXEL_PNG, get_record, insert_record

CSRF_INPUT_RE = re.compile(r'name="csrf_token"\s+value="([^"]+)"')
CSRF_META_RE = re.compile(r'<meta name="csrf-token" content="([^"]+)"')


@pytest.fixture(autouse=True)
def _clear_rate_limits():
    main._reset_rate_limits_for_tests()
    yield
    main._reset_rate_limits_for_tests()


def _csrf_from_page(html: str) -> str:
    match = CSRF_INPUT_RE.search(html) or CSRF_META_RE.search(html)
    assert match, "rendered page did not contain a CSRF token"
    token = match.group(1)
    assert len(token) >= 32
    return token


# --- session cookie flags -----------------------------------------------------------


def test_login_sets_httponly_samesite_cookie(clean_db):
    from fastapi.testclient import TestClient

    with TestClient(main.app) as client:
        response = client.get("/login")

    cookie = response.headers.get("set-cookie", "").lower()
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "max-age=" in cookie
    assert "path=/" in cookie


def test_https_requests_get_secure_cookie(clean_db):
    from fastapi.testclient import TestClient

    try:
        client = TestClient(main.app, base_url="https://testserver")
    except TypeError:  # pragma: no cover - older TestClient without base_url
        pytest.skip("TestClient does not support base_url")
    with client:
        response = client.get("/login")

    assert "; secure" in response.headers.get("set-cookie", "").lower()


# --- CSRF / same-origin -------------------------------------------------------------


def test_browser_login_with_valid_csrf_token_succeeds(clean_db):
    from fastapi.testclient import TestClient

    with TestClient(main.app) as client:
        token = _csrf_from_page(client.get("/login").text)
        response = client.post(
            "/login",
            data={"username": "samer", "password": "123", "csrf_token": token},
            headers={"Origin": "http://testserver", "Referer": "http://testserver/login"},
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert response.headers["location"] == "/doctor"


def test_browser_login_without_csrf_token_is_rejected(clean_db):
    from fastapi.testclient import TestClient

    with TestClient(main.app) as client:
        client.get("/login")
        response = client.post(
            "/login",
            data={"username": "samer", "password": "123"},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )

    assert response.status_code == 403


def test_cross_origin_login_is_rejected(clean_db):
    from fastapi.testclient import TestClient

    with TestClient(main.app) as client:
        token = _csrf_from_page(client.get("/login").text)
        response = client.post(
            "/login",
            data={"username": "samer", "password": "123", "csrf_token": token},
            headers={"Origin": "https://evil.example"},
            follow_redirects=False,
        )

    assert response.status_code == 403


def test_login_accepts_forwarded_https_origin_from_render_proxy(clean_db):
    """Production behind Render: browser uses HTTPS public origin via proxy."""
    from fastapi.testclient import TestClient

    with TestClient(main.app, base_url="https://my-update-project.onrender.com") as client:
        page = client.get(
            "/login",
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "my-update-project.onrender.com"},
        )
        token = _csrf_from_page(page.text)
        response = client.post(
            "/login",
            data={"username": "samer", "password": "123", "csrf_token": token},
            headers={
                "Origin": "https://my-update-project.onrender.com",
                "Referer": "https://my-update-project.onrender.com/login",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "my-update-project.onrender.com",
            },
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert response.headers["location"] == "/doctor"


def test_login_403_logs_reason_for_missing_session_cookie(clean_db, caplog):
    """A POST /login 403 must emit a diagnostic reason (no silent 403s)."""
    from fastapi.testclient import TestClient
    import logging

    caplog.set_level(logging.WARNING, logger="main")
    with TestClient(main.app) as client:
        # No GET /login first -> no session cookie / CSRF token in session.
        response = client.post(
            "/login",
            data={"username": "samer", "password": "123", "csrf_token": "bogus"},
            headers={"Origin": "http://testserver", "Referer": "http://testserver/login"},
            follow_redirects=False,
        )

    assert response.status_code == 403
    messages = [r.getMessage() for r in caplog.records if r.name == "main"]
    assert any("login: 403 response reason=missing_session_cookie" in m and "handler=" in m for m in messages)


def test_login_403_logs_reason_for_cross_origin(clean_db, caplog):
    from fastapi.testclient import TestClient
    import logging

    caplog.set_level(logging.WARNING, logger="main")
    with TestClient(main.app) as client:
        token = _csrf_from_page(client.get("/login").text)
        response = client.post(
            "/login",
            data={"username": "samer", "password": "123", "csrf_token": token},
            headers={"Origin": "https://evil.example"},
            follow_redirects=False,
        )

    assert response.status_code == 403
    messages = [r.getMessage() for r in caplog.records if r.name == "main"]
    assert any(
        "login: 403 response reason=origin_mismatch" in m
        and "handler=" in m
        and "origin=https://evil.example" in m
        for m in messages
    )


def test_login_accepts_render_proxy_when_host_is_internal_but_forwarded_host_is_public(clean_db):
    """Render can present internal Host while browser Origin is the public host.

    Uvicorn ProxyHeadersMiddleware does not rewrite Host from X-Forwarded-Host, so
    same-origin validation must accept the forwarded public host candidate.
    """
    from fastapi.testclient import TestClient

    # base_url is https so TestClient will send/accept Secure cookies; Host is internal.
    with TestClient(main.app, base_url="https://127.0.0.1:10000") as client:
        page = client.get(
            "/login",
            headers={
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "my-update-project.onrender.com",
                "X-Forwarded-For": "203.0.113.10",
            },
        )
        token = _csrf_from_page(page.text)
        response = client.post(
            "/login",
            data={"username": "samer", "password": "123", "csrf_token": token},
            headers={
                "Origin": "https://my-update-project.onrender.com",
                "Referer": "https://my-update-project.onrender.com/login",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "my-update-project.onrender.com",
                "X-Forwarded-For": "203.0.113.10",
            },
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert response.headers["location"] == "/doctor"


def test_login_rejects_null_origin_without_referer_and_logs_reason(clean_db, caplog):
    """Opaque Origin:null without Referer and without safe Sec-Fetch-Site must be rejected."""
    from fastapi.testclient import TestClient
    import logging

    caplog.set_level(logging.WARNING, logger="main")
    with TestClient(main.app, base_url="https://my-update-project.onrender.com") as client:
        page = client.get(
            "/login",
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "my-update-project.onrender.com"},
        )
        token = _csrf_from_page(page.text)
        response = client.post(
            "/login",
            data={"username": "samer", "password": "123", "csrf_token": token},
            headers={
                "Origin": "null",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "my-update-project.onrender.com",
            },
            follow_redirects=False,
        )

    assert response.status_code == 403
    messages = [r.getMessage() for r in caplog.records if r.name == "main"]
    assert any(
        "login: 403 response reason=origin_null_no_referer_no_sec_fetch" in m
        and "origin=null" in m
        and "host=my-update-project.onrender.com" in m
        for m in messages
    )


def test_login_allows_null_origin_with_strict_same_origin_referer_fallback(clean_db, caplog):
    """Narrow fallback: Origin:null is accepted only with a strictly same-origin Referer."""
    from fastapi.testclient import TestClient
    import logging

    caplog.set_level(logging.WARNING, logger="main")
    with TestClient(main.app, base_url="https://my-update-project.onrender.com") as client:
        page = client.get(
            "/login",
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "my-update-project.onrender.com"},
        )
        token = _csrf_from_page(page.text)
        response = client.post(
            "/login",
            data={"username": "samer", "password": "123", "csrf_token": token},
            headers={
                "Origin": "null",
                "Referer": "https://my-update-project.onrender.com/login",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "my-update-project.onrender.com",
            },
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert response.headers["location"] == "/doctor"
    messages = [r.getMessage() for r in caplog.records if r.name == "main"]
    assert any("accepted Origin:null with same-origin Referer fallback" in m for m in messages)


def test_login_allows_null_origin_with_sec_fetch_same_origin_fallback(clean_db, caplog):
    """Narrow /login fallback: Origin:null + no Referer allowed when Sec-Fetch-Site is same-origin."""
    from fastapi.testclient import TestClient
    import logging

    caplog.set_level(logging.WARNING, logger="main")
    with TestClient(main.app, base_url="https://my-update-project.onrender.com") as client:
        page = client.get(
            "/login",
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "my-update-project.onrender.com"},
        )
        token = _csrf_from_page(page.text)
        response = client.post(
            "/login",
            data={"username": "samer", "password": "123", "csrf_token": token},
            headers={
                "Origin": "null",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "navigate",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "my-update-project.onrender.com",
            },
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert response.headers["location"] == "/doctor"
    messages = [r.getMessage() for r in caplog.records if r.name == "main"]
    assert any("accepted Origin:null with Sec-Fetch-Site same-origin fallback" in m for m in messages)


def test_login_rejects_null_origin_with_cross_site_sec_fetch(clean_db, caplog):
    """Origin:null must be rejected when Sec-Fetch-Site is cross-site/none/missing."""
    from fastapi.testclient import TestClient
    import logging

    caplog.set_level(logging.WARNING, logger="main")
    with TestClient(main.app, base_url="https://my-update-project.onrender.com") as client:
        page = client.get(
            "/login",
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "my-update-project.onrender.com"},
        )
        token = _csrf_from_page(page.text)
        response = client.post(
            "/login",
            data={"username": "samer", "password": "123", "csrf_token": token},
            headers={
                "Origin": "null",
                "Sec-Fetch-Site": "cross-site",
                "Sec-Fetch-Mode": "navigate",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "my-update-project.onrender.com",
            },
            follow_redirects=False,
        )

    assert response.status_code == 403
    messages = [r.getMessage() for r in caplog.records if r.name == "main"]
    assert any("reason=origin_null_sec_fetch_not_same_origin" in m for m in messages)


def test_state_changing_post_allows_null_origin_with_sec_fetch_same_origin(clean_db, caplog):
    """Same safe Origin:null+Sec-Fetch fallback applies to non-login POST routes (e.g. upload)."""
    from fastapi.testclient import TestClient
    import logging

    caplog.set_level(logging.WARNING, logger="main")
    with TestClient(main.app, base_url="https://my-update-project.onrender.com") as client:
        # login as technician
        page = client.get(
            "/login",
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "my-update-project.onrender.com"},
        )
        token = _csrf_from_page(page.text)
        login = client.post(
            "/login",
            data={"username": "ct_user", "password": "123", "csrf_token": token},
            headers={"Origin": "https://my-update-project.onrender.com", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "my-update-project.onrender.com"},
            follow_redirects=False,
        )
        assert login.status_code == 303

        # Get a fresh CSRF token from the authenticated session (login rotates session/token).
        tech_page = client.get(
            "/technician",
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "my-update-project.onrender.com"},
        )
        token = _csrf_from_page(tech_page.text)

        # POST to a state-changing route with Origin:null but same-origin sec-fetch metadata.
        # Missing required upload file field may return 422; it must NOT return 403.
        response = client.post(
            "/technician/upload",
            data={"patient_name": "", "birth_date": "", "modality": "ct", "csrf_token": token},
            headers={
                "Origin": "null",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "navigate",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "my-update-project.onrender.com",
            },
            follow_redirects=False,
        )

    assert response.status_code != 403
    messages = [r.getMessage() for r in caplog.records if r.name == "main"]
    assert any("accepted Origin:null with Sec-Fetch-Site same-origin fallback" in m and "path=/technician/upload" in m for m in messages)


def test_state_changing_post_rejects_null_origin_with_cross_site_sec_fetch(clean_db):
    """Cross-site Origin:null must still be rejected on non-login POST routes."""
    from fastapi.testclient import TestClient

    with TestClient(main.app, base_url="https://my-update-project.onrender.com") as client:
        page = client.get(
            "/login",
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "my-update-project.onrender.com"},
        )
        token = _csrf_from_page(page.text)
        login = client.post(
            "/login",
            data={"username": "ct_user", "password": "123", "csrf_token": token},
            headers={"Origin": "https://my-update-project.onrender.com", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "my-update-project.onrender.com"},
            follow_redirects=False,
        )
        assert login.status_code == 303

        tech_page = client.get(
            "/technician",
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "my-update-project.onrender.com"},
        )
        token = _csrf_from_page(tech_page.text)

        response = client.post(
            "/technician/upload",
            data={"patient_name": "x", "birth_date": "2026-01-01", "modality": "ct", "csrf_token": token},
            headers={
                "Origin": "null",
                "Sec-Fetch-Site": "cross-site",
                "Sec-Fetch-Mode": "navigate",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "my-update-project.onrender.com",
            },
            follow_redirects=False,
        )

    assert response.status_code == 403


def test_save_report_requires_csrf_token_for_browser_requests(admin_client, clean_static):
    record_id = insert_record()
    token = _csrf_from_page(admin_client.get("/doctor").text)

    accepted = admin_client.post(
        "/save-report",
        data={"record_id": record_id, "report": "تقرير محمي", "csrf_token": token},
        headers={"Origin": "http://testserver", "Referer": "http://testserver/doctor"},
        follow_redirects=False,
    )
    assert accepted.status_code == 303
    assert get_record(record_id).report == "تقرير محمي"

    rejected = admin_client.post(
        "/save-report",
        data={"record_id": record_id, "report": "تعديل مرفوض"},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert rejected.status_code == 403
    assert get_record(record_id).report == "تقرير محمي"


def test_save_report_accepts_header_only_csrf_token(admin_client, clean_static):
    """The dashboards' fetch path sends X-CSRF-Token, not a form field."""
    record_id = insert_record()
    token = _csrf_from_page(admin_client.get("/doctor").text)

    response = admin_client.post(
        "/save-report",
        data={"record_id": record_id, "report": "حفظ عبر الهيدر"},
        headers={
            "Origin": "http://testserver",
            "Referer": "http://testserver/doctor",
            "X-CSRF-Token": token,
            "Accept": "application/json",
        },
        follow_redirects=False,
    )

    assert response.status_code == 200, response.text[:400]
    assert response.json()["ok"] is True
    assert get_record(record_id).report == "حفظ عبر الهيدر"


def test_invalid_csrf_header_is_rejected_before_the_route(admin_client):
    record_id = insert_record()

    response = admin_client.post(
        "/save-report",
        data={"record_id": record_id, "report": "يجب ألا يُحفظ"},
        headers={"Origin": "http://testserver", "X-CSRF-Token": "not-the-real-token"},
        follow_redirects=False,
    )

    assert response.status_code == 403
    assert get_record(record_id).report != "يجب ألا يُحفظ"


@pytest.mark.parametrize(
    "path,fixture_name",
    [("/doctor", "admin_client"), ("/secretary", "secretary_client"), ("/technician", "technician_client")],
)
def test_each_dashboard_renders_a_csrf_token(path, fixture_name, request):
    client = request.getfixturevalue(fixture_name)
    body = client.get(path).text
    assert _csrf_from_page(body)


def test_report_length_limit_is_enforced(admin_client, clean_static, monkeypatch):
    record_id = insert_record()
    monkeypatch.setattr(main, "MAX_REPORT_CHARS", 10)

    response = admin_client.post(
        "/save-report",
        data={"record_id": record_id, "report": "x" * 11},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert get_record(record_id).report != "x" * 11


# --- security headers / docs --------------------------------------------------------


def test_security_headers_are_present(admin_client):
    response = admin_client.get("/doctor")
    headers = {key.lower(): value for key, value in response.headers.items()}

    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert "form-action 'self'" in headers["content-security-policy"]
    assert "cdn.jsdelivr.net" in headers["content-security-policy"]
    assert "cdnjs.cloudflare.com" in headers["content-security-policy"]
    # Plain HTTP must not advertise HSTS.
    assert "strict-transport-security" not in headers


def test_api_docs_are_disabled_by_default():
    from fastapi.testclient import TestClient

    with TestClient(main.app) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 404


# --- session expiry -----------------------------------------------------------------


def test_expired_session_is_logged_out(admin_client, monkeypatch):
    monkeypatch.setattr(main, "SESSION_MAX_AGE_SECONDS", 0)

    response = admin_client.get("/doctor", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


# --- upload hardening ---------------------------------------------------------------


def _upload(client, *, filename, content, content_type, modality="CT"):
    return client.post(
        "/technician/upload",
        data={"patient_name": "مريض أمني", "birth_date": "1990-01-01", "modality": modality},
        files={"files": (filename, content, content_type)},
        follow_redirects=False,
    )


def _record_count() -> int:
    session = main.SessionLocal()
    try:
        return session.query(main.PatientRecord).count()
    finally:
        session.close()


def test_upload_rejects_disallowed_extension(technician_client, clean_static):
    before = _record_count()
    response = _upload(
        technician_client,
        filename="payload.txt",
        content=b"<script>alert(1)</script>",
        content_type="text/plain",
    )

    assert response.status_code == 415
    assert "Traceback" not in response.text
    assert _record_count() == before


def test_upload_rejects_content_that_does_not_match_an_image(technician_client, clean_static):
    before = _record_count()
    response = _upload(
        technician_client,
        filename="fake.png",
        content=b"<html><script>alert(1)</script></html>",
        content_type="image/png",
    )

    assert response.status_code == 415
    assert _record_count() == before


def test_upload_rejects_bogus_dicom(technician_client, clean_static):
    before = _record_count()
    response = _upload(
        technician_client,
        filename="bogus.dcm",
        content=b"this is not a dicom file",
        content_type="application/dicom",
    )

    assert response.status_code == 415
    assert _record_count() == before


def test_upload_rejects_modality_for_another_technician(technician_client, clean_static):
    before = _record_count()
    response = _upload(
        technician_client,
        filename="scan.png",
        content=ONE_PIXEL_PNG,
        content_type="image/png",
        modality="MRI",
    )

    assert response.status_code == 403
    assert _record_count() == before


def test_upload_rejects_oversized_files(technician_client, clean_static, monkeypatch):
    before = _record_count()
    monkeypatch.setattr(main, "MAX_UPLOAD_FILE_BYTES", 10)

    response = _upload(
        technician_client,
        filename="scan.png",
        content=ONE_PIXEL_PNG,
        content_type="image/png",
    )

    assert response.status_code == 413
    assert _record_count() == before


def test_upload_filename_cannot_escape_uploads_directory(technician_client, clean_static):
    response = _upload(
        technician_client,
        filename="..\\..\\evil.png",
        content=ONE_PIXEL_PNG,
        content_type="image/png",
    )
    assert response.status_code == 303

    session = main.SessionLocal()
    try:
        record = session.query(main.PatientRecord).order_by(main.PatientRecord.id.desc()).first()
        entry = record.image_path.split(",")[0]
    finally:
        session.close()

    filename = entry.rsplit("/", 1)[-1]
    assert "\\" not in filename and "/" not in filename
    assert os.path.dirname(os.path.abspath(os.path.join(main.UPLOADS_DIR, filename))) == os.path.abspath(main.UPLOADS_DIR)
    assert not os.path.exists(os.path.join(os.getcwd(), "evil.png"))


# --- report export authorization ----------------------------------------------------


def test_technician_cannot_download_reports(technician_client):
    record_id = insert_record()

    response = technician_client.get(f"/download-report/{record_id}", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_secretary_report_download_is_no_store(secretary_client):
    record_id = insert_record(report="تقرير للسكرتارية")

    response = secretary_client.get(f"/download-report/{record_id}")

    assert response.status_code == 200
    assert "no-store" in response.headers.get("cache-control", "")
