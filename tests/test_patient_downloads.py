"""Patient portal save-image controls and token-scoped download endpoints.

Contract:
- the print button is labelled "طباعة الصور وال qr" and stays a print action
- each preview image has a "حفظ الصورة" download link
- the scans section has a "حفظ كل الصور" bulk download
- every download is scoped to the signed patient token, refuses traversal / other
  records, and is served with ``Cache-Control: no-store``
"""

import io
import os
import zipfile

import main
from conftest import insert_record


def _write_upload(name: str, content: bytes) -> str:
    path = os.path.join(main.UPLOADS_DIR, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(content)
    return path


def _set_image_path(record_id: int, *names: str) -> None:
    session = main.SessionLocal()
    try:
        record = session.query(main.PatientRecord).filter(main.PatientRecord.id == record_id).first()
        record.image_path = ",".join(f"/static/uploads/{name}" for name in names)
        session.commit()
    finally:
        session.close()


def _client():
    from fastapi.testclient import TestClient

    return TestClient(main.app)


# --- patient page controls ---------------------------------------------------------


def test_print_button_removed_from_patient_portal(admin_client):
    record_id = insert_record()
    token = main.mint_patient_token(record_id)

    html = admin_client.get(f"/patient/{token}").text

    assert "طباعة الصور وال qr" not in html
    assert 'class="btn-print"' not in html
    assert 'window.print()' not in html


def test_patient_page_exposes_single_and_bulk_save_controls(admin_client, clean_static):
    _write_upload("save_a.png", b"A")
    _write_upload("save_b.png", b"B")
    record_id = insert_record()
    _set_image_path(record_id, "save_a.png", "save_b.png")
    token = main.mint_patient_token(record_id)

    html = admin_client.get(f"/patient/{token}").text

    assert "حفظ الصورة" in html
    assert "حفظ كل الصور" in html
    assert f'href="/patient/{token}/images/0"' in html
    assert f'href="/patient/{token}/images/1"' in html
    assert f'href="/patient/{token}/images.zip"' in html
    # Save actions are screen-only, never part of the printed report.
    print_block = html.split("@media print", 1)[1]
    assert ".save-btn" in print_block
    assert ".btn-save-all" in print_block


# --- single-image download ---------------------------------------------------------


def test_patient_can_download_one_scoped_image(clean_db, clean_static):
    _write_upload("single_a.png", b"IMAGE-A")
    _write_upload("single_b.png", b"IMAGE-B")
    record_id = insert_record()
    _set_image_path(record_id, "single_a.png", "single_b.png")
    token = main.mint_patient_token(record_id)

    with _client() as client:
        response = client.get(f"/patient/{token}/images/1")

    assert response.status_code == 200
    assert response.content == b"IMAGE-B"
    assert response.headers["cache-control"] == "no-store"
    assert "attachment" in response.headers["content-disposition"]


def test_single_image_download_rejects_invalid_token_and_bad_index(clean_db, clean_static):
    _write_upload("single_ok.png", b"OK")
    record_id = insert_record()
    _set_image_path(record_id, "single_ok.png")
    token = main.mint_patient_token(record_id)

    with _client() as client:
        bad_token = client.get("/patient/not-a-signed-token/images/0")
        bad_index = client.get(f"/patient/{token}/images/9")

    assert bad_token.status_code == 404
    assert b"OK" not in bad_token.content
    assert bad_index.status_code == 404


def test_single_image_download_is_scoped_to_its_record(clean_db, clean_static):
    _write_upload("scoped_a.png", b"RECORD-A")
    _write_upload("scoped_b.png", b"RECORD-B")
    record_a = insert_record()
    record_b = insert_record()
    _set_image_path(record_a, "scoped_a.png")
    _set_image_path(record_b, "scoped_b.png")
    token_a = main.mint_patient_token(record_a)

    with _client() as client:
        own = client.get(f"/patient/{token_a}/images/0")
        other_index = client.get(f"/patient/{token_a}/images/1")

    assert own.status_code == 200 and own.content == b"RECORD-A"
    # Record A only owns one image, so record B's second image is unreachable.
    assert other_index.status_code == 404
    assert b"RECORD-B" not in other_index.content


def test_single_image_download_refuses_stored_traversal(clean_db, clean_static):
    canary_dir = os.path.join(main.UPLOADS_DIR, "..", "patient-download-escape")
    canary = os.path.join(canary_dir, "canary.png")
    os.makedirs(canary_dir, exist_ok=True)
    with open(canary, "wb") as handle:
        handle.write(b"OUTSIDE-ROOT")

    record_id = insert_record(image_path="/static/uploads/../patient-download-escape/canary.png")
    token = main.mint_patient_token(record_id)
    try:
        with _client() as client:
            response = client.get(f"/patient/{token}/images/0")
    finally:
        if os.path.exists(canary):
            os.remove(canary)
        if os.path.isdir(canary_dir):
            os.rmdir(canary_dir)

    assert response.status_code == 404
    assert b"OUTSIDE-ROOT" not in response.content


def test_non_raster_entries_are_not_downloadable(clean_db, clean_static):
    _write_upload("preview_only.png", b"PREVIEW")
    _write_upload("stack_only.dcm", b"DICM")
    record_id = insert_record()
    _set_image_path(record_id, "preview_only.png", "stack_only.dcm")
    token = main.mint_patient_token(record_id)

    with _client() as client:
        preview = client.get(f"/patient/{token}/images/0")
        dcm = client.get(f"/patient/{token}/images/1")

    assert preview.status_code == 200 and preview.content == b"PREVIEW"
    assert dcm.status_code == 404
    assert b"DICM" not in dcm.content


# --- bulk ZIP download -------------------------------------------------------------


def test_patient_can_bulk_download_images_as_zip(clean_db, clean_static):
    _write_upload("bulk_a.png", b"BULK-A")
    _write_upload("bulk_b.jpg", b"BULK-B")
    _write_upload("bulk_stack.dcm", b"NOT-IN-ZIP")
    record_id = insert_record()
    _set_image_path(record_id, "bulk_a.png", "bulk_b.jpg", "bulk_stack.dcm")
    token = main.mint_patient_token(record_id)

    with _client() as client:
        response = client.get(f"/patient/{token}/images.zip")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"] == "application/zip"
    assert "attachment" in response.headers["content-disposition"]

    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = archive.namelist()
        contents = {name: archive.read(name) for name in names}

    assert len(names) == 2, names
    assert all(name.startswith(f"scan_{record_id}_") for name in names)
    assert set(contents.values()) == {b"BULK-A", b"BULK-B"}
    assert b"NOT-IN-ZIP" not in b"".join(contents.values())


def test_bulk_zip_is_scoped_to_token_record(clean_db, clean_static):
    _write_upload("zip_a.png", b"ZIP-A")
    _write_upload("zip_b.png", b"ZIP-B")
    record_a = insert_record()
    record_b = insert_record()
    _set_image_path(record_a, "zip_a.png")
    _set_image_path(record_b, "zip_b.png")
    token_a = main.mint_patient_token(record_a)

    with _client() as client:
        response = client.get(f"/patient/{token_a}/images.zip")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        contents = {archive.read(name) for name in archive.namelist()}
    assert contents == {b"ZIP-A"}
    assert b"ZIP-B" not in b"".join(contents)


def test_bulk_zip_rejects_invalid_token_and_empty_gallery(clean_db, clean_static):
    record_id = insert_record()
    token = main.mint_patient_token(record_id)

    with _client() as client:
        bad_token = client.get("/patient/not-a-signed-token/images.zip")
        empty = client.get(f"/patient/{token}/images.zip")

    assert bad_token.status_code == 404
    assert empty.status_code == 404
