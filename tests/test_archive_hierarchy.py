"""Hierarchical archive: grouping, navigation, and retention alignment."""

import datetime
import os

import main
from conftest import get_record, insert_record


def _write(path: str, content: bytes = b"x") -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(content)
    return path


def _stamp(days_ago: int) -> str:
    return (datetime.datetime.now() - datetime.timedelta(days=days_ago)).strftime(main.TIMESTAMP_FORMAT)


def test_archive_groups_records_by_modality_month_day(admin_client, clean_static):
    ct_day1 = "2026-05-10 09:00:00.000000"
    ct_day2 = "2026-05-11 09:00:00.000000"
    mri_day1 = "2026-05-10 10:00:00.000000"
    ct1 = insert_record(name="CT-DAY1", modality="CT", created_at=ct_day1)
    ct2 = insert_record(name="CT-DAY2", modality="CT", created_at=ct_day2)
    mri1 = insert_record(name="MRI-DAY1", modality="MRI", created_at=mri_day1)
    # Give CT-DAY1 a real QR so the archive renders the cache-busted QR image.
    session = main.SessionLocal()
    try:
        rec = session.query(main.PatientRecord).filter(main.PatientRecord.id == ct1).first()
        rec.qr_code = f"qr_{ct1}.png"
        session.commit()
    finally:
        session.close()
    _write(os.path.join(main.QRS_DIR, f"qr_{ct1}.png"), b"QR")

    home = admin_client.get("/doctor/archive")
    assert home.status_code == 200
    assert "no-store" in home.headers.get("cache-control", "")
    assert "/doctor/archive/CT" in home.text
    assert "/doctor/archive/MRI" in home.text

    months_ct = admin_client.get("/doctor/archive/CT")
    assert months_ct.status_code == 200
    assert "/doctor/archive/CT/2026-05" in months_ct.text
    assert "MRI-DAY1" not in months_ct.text

    days_ct = admin_client.get("/doctor/archive/CT/2026-05")
    assert days_ct.status_code == 200
    assert "/doctor/archive/CT/2026-05/2026-05-10" in days_ct.text
    assert "/doctor/archive/CT/2026-05/2026-05-11" in days_ct.text

    day_records = admin_client.get("/doctor/archive/CT/2026-05/2026-05-10")
    assert day_records.status_code == 200
    body = day_records.text
    assert "CT-DAY1" in body
    assert f"#{ct1}" in body
    assert "CT-DAY2" not in body
    assert "MRI-DAY1" not in body
    # Signed patient link (works regardless of LEGACY_PATIENT_URLS flag).
    assert f"/patient/{main.mint_patient_token(ct1)}" in body
    assert f'href="/patient/{ct1}"' not in body
    # Cache-busted QR source for admin session.
    assert "/static/qrs/" in body

    # MRI archive is isolated.
    mri_body = admin_client.get("/doctor/archive/MRI/2026-05/2026-05-10").text
    assert "MRI-DAY1" in mri_body
    assert "CT-DAY1" not in mri_body
    assert f"<b>#{mri1}</b>" in mri_body
    assert f"<b>#{ct2}</b>" not in mri_body


def test_archive_routes_require_admin_and_validate_periods(admin_client, technician_client, secretary_client):
    # Auth/role gate.
    from fastapi.testclient import TestClient

    with TestClient(main.app) as anon:
        response = anon.get("/doctor/archive", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"

    for client in (technician_client, secretary_client):
        response = client.get("/doctor/archive/CT", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/login"

    # Invalid period shapes are rejected safely (no exception leak).
    for path in (
        "/doctor/archive/CT/2026-5",
        "/doctor/archive/CT/2026-05/not-a-day",
        "/doctor/archive/CT/2026-05/2026-04-01",  # day outside month
    ):
        response = admin_client.get(path)
        assert response.status_code == 404
        assert "الفترة غير موجودة" in response.text
        assert "Traceback" not in response.text


def test_archive_reflects_21_day_retention_boundary(clean_db, clean_static, monkeypatch):
    monkeypatch.setenv("PURGE_ENABLED", "true")
    assert main.purge_enabled() is True

    within = insert_record(name="WITHIN-RETENTION", modality="CT", created_at=_stamp(20))
    expired = insert_record(name="EXPIRED-RECORD", modality="CT", created_at=_stamp(22))

    within_preview = _write(os.path.join(main.UPLOADS_DIR, "within_preview.png"), b"within")
    within_qr = _write(os.path.join(main.QRS_DIR, f"qr_{within}.png"), b"qr-within")
    expired_preview = _write(os.path.join(main.UPLOADS_DIR, "expired_preview.png"), b"expired")
    expired_original = _write(os.path.join(main.UPLOADS_DIR, "expired_stack.dcm"), b"DICM")
    expired_qr = _write(os.path.join(main.QRS_DIR, f"qr_{expired}.png"), b"qr-expired")

    session = main.SessionLocal()
    try:
        w = session.query(main.PatientRecord).filter(main.PatientRecord.id == within).first()
        e = session.query(main.PatientRecord).filter(main.PatientRecord.id == expired).first()
        w.image_path = "/static/uploads/within_preview.png"
        w.qr_code = f"qr_{within}.png"
        e.image_path = "/static/uploads/expired_preview.png"
        e.dicom_file = "/static/uploads/expired_stack.dcm"
        e.qr_code = f"qr_{expired}.png"
        session.commit()
    finally:
        session.close()

    # Before purge: both records exist (both within queryable DB / archive source).
    session = main.SessionLocal()
    try:
        removed = main.cleanup_old_records(session)
    finally:
        session.close()
    assert removed == 1

    assert get_record(within) is not None
    assert get_record(expired) is None
    assert os.path.exists(within_preview)
    assert os.path.exists(within_qr)
    assert not os.path.exists(expired_preview)
    assert not os.path.exists(expired_original)
    assert not os.path.exists(expired_qr)

    # Archive views reflect DB state: within-retention record remains, expired is gone.
    from fastapi.testclient import TestClient

    with TestClient(main.app) as client:
        login = client.post("/login", data={"username": "samer", "password": "123"}, follow_redirects=False)
        assert login.status_code == 303

        within_day = _stamp(20)[:10]
        within_month = _stamp(20)[:7]
        expired_day = _stamp(22)[:10]
        expired_month = _stamp(22)[:7]

        within_page = client.get(f"/doctor/archive/CT/{within_month}/{within_day}")
        assert within_page.status_code == 200
        assert "WITHIN-RETENTION" in within_page.text
        assert "EXPIRED-RECORD" not in within_page.text

        expired_page = client.get(f"/doctor/archive/CT/{expired_month}/{expired_day}")
        assert expired_page.status_code == 200
        assert "EXPIRED-RECORD" not in expired_page.text
        assert "لا توجد سجلات في هذا اليوم." in expired_page.text

        # Month/day navigation also drops the expired day when it was the only record.
        months = client.get("/doctor/archive/CT")
        assert f"/doctor/archive/CT/{within_month}" in months.text

        days = client.get(f"/doctor/archive/CT/{expired_month}")
        assert f"/doctor/archive/CT/{expired_month}/{expired_day}" not in days.text
