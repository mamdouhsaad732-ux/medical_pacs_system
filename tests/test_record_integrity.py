"""Record integrity: deletion completeness, RBAC ownership, and QR isolation."""

import os

import main
from conftest import ONE_PIXEL_PNG, insert_record


def _write_upload(name: str, content: bytes = b"DATA") -> str:
    path = os.path.join(main.UPLOADS_DIR, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(content)
    return path


def _write_qr(name: str, content: bytes = b"QR") -> str:
    path = os.path.join(main.QRS_DIR, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(content)
    return path


def _record(record_id: int):
    session = main.SessionLocal()
    try:
        return session.query(main.PatientRecord).filter(main.PatientRecord.id == record_id).first()
    finally:
        session.close()


def _count() -> int:
    session = main.SessionLocal()
    try:
        return session.query(main.PatientRecord).count()
    finally:
        session.close()


def test_technician_cannot_delete_other_modality_record(technician_client, clean_static):
    # ct_user is CT technician; MRI record must not be deletable by them.
    preview = _write_upload("mri_preview.png", b"MRI")
    qr = _write_qr("qr_mri.png", b"QR")
    record_id = insert_record(modality="MRI", image_path="/static/uploads/mri_preview.png", qr_code="qr_mri.png")

    response = technician_client.post(f"/technician/delete/{record_id}", follow_redirects=False)

    assert response.status_code == 403
    assert _record(record_id) is not None, "other-modality record must remain"
    assert os.path.exists(preview)
    assert os.path.exists(qr)


def test_technician_delete_own_record_is_complete(technician_client, clean_static):
    preview = _write_upload("ct_preview.png", b"CT")
    original = _write_upload("ct_stack.dcm", b"DICM")
    qr = _write_qr("qr_ct.png", b"QR")
    record_id = insert_record(
        modality="CT",
        image_path="/static/uploads/ct_preview.png",
        dicom_file="/static/uploads/ct_stack.dcm",
        qr_code="qr_ct.png",
    )

    response = technician_client.post(f"/technician/delete/{record_id}", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/technician"
    assert _record(record_id) is None
    assert not os.path.exists(preview)
    assert not os.path.exists(original)
    assert not os.path.exists(qr)


def test_admin_delete_is_complete(admin_client, clean_static):
    preview = _write_upload("adm_preview.png", b"IMG")
    original = _write_upload("adm_stack.dcm", b"DICM")
    qr = _write_qr("qr_adm.png", b"QR")
    record_id = insert_record(
        image_path="/static/uploads/adm_preview.png",
        dicom_file="/static/uploads/adm_stack.dcm",
        qr_code="qr_adm.png",
    )

    response = admin_client.post(f"/doctor/delete/{record_id}", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/doctor"
    assert _record(record_id) is None
    assert not os.path.exists(preview)
    assert not os.path.exists(original)
    assert not os.path.exists(qr)


def test_qr_is_independent_per_record(clean_db, clean_static):
    from fastapi.testclient import TestClient

    _write_upload("alpha.png", b"ALPHA-IMG")
    _write_upload("beta.png", b"BETA-IMG")
    record_a = insert_record(name="ALPHA-PATIENT")
    record_b = insert_record(name="BETA-PATIENT")

    session = main.SessionLocal()
    try:
        a = session.query(main.PatientRecord).filter(main.PatientRecord.id == record_a).first()
        b = session.query(main.PatientRecord).filter(main.PatientRecord.id == record_b).first()
        a.image_path = "/static/uploads/alpha.png"
        b.image_path = "/static/uploads/beta.png"
        a.qr_code = f"qr_{record_a}.png"
        b.qr_code = f"qr_{record_b}.png"
        session.commit()
    finally:
        session.close()

    _write_qr(f"qr_{record_a}.png", b"QR-A")
    _write_qr(f"qr_{record_b}.png", b"QR-B")

    token_a = main.mint_patient_token(record_a)
    token_b = main.mint_patient_token(record_b)
    assert token_a != token_b
    assert main.read_patient_token(token_a) == record_a
    assert main.read_patient_token(token_b) == record_b

    with TestClient(main.app) as client:
        page_a = client.get(f"/patient/{token_a}")
        page_b = client.get(f"/patient/{token_b}")
        img_a = client.get(f"/patient/{token_a}/images/0")
        img_b_cross = client.get(f"/patient/{token_a}/images/1")
        qr_a = client.get(f"/static/qrs/qr_{record_a}.png", params={"patient_token": token_a})
        qr_b_as_a = client.get(f"/static/qrs/qr_{record_b}.png", params={"patient_token": token_a})

    assert page_a.status_code == 200
    assert "ALPHA-PATIENT" in page_a.text
    assert "BETA-PATIENT" not in page_a.text
    assert f"qr_{record_a}.png" in page_a.text
    assert f"qr_{record_b}.png" not in page_a.text
    assert page_b.status_code == 200 and "BETA-PATIENT" in page_b.text
    assert img_a.status_code == 200 and img_a.content == b"ALPHA-IMG"
    assert img_b_cross.status_code == 404
    assert qr_a.status_code == 200 and qr_a.content == b"QR-A"
    assert qr_b_as_a.status_code in {401, 403, 404}
    assert b"QR-B" not in qr_b_as_a.content


def test_upload_persists_record_and_files_under_configured_roots(technician_client, clean_static):
    response = technician_client.post(
        "/technician/upload",
        data={"patient_name": "مسار آمن", "birth_date": "1990-01-01", "modality": "CT"},
        files={"files": ("scan.png", ONE_PIXEL_PNG, "image/png")},
        follow_redirects=False,
    )

    assert response.status_code == 303
    session = main.SessionLocal()
    try:
        record = session.query(main.PatientRecord).one()
        assert record.modality == "CT"
        assert record.qr_code == f"qr_{record.id}.png"
        assert record.image_path.startswith("/static/uploads/")
        upload_name = record.image_path.split("/")[-1]
        assert os.path.isfile(os.path.join(main.UPLOADS_DIR, upload_name))
        assert os.path.isfile(os.path.join(main.QRS_DIR, record.qr_code))
        # stored path stays URL-stable/public, not an absolute filesystem path
        assert ":/" not in record.image_path and ":\\" not in record.image_path
    finally:
        session.close()
