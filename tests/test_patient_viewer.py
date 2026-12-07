"""Patient portal viewer: rendering, tokenized asset delivery, and edge states."""

import os

import main
from conftest import ONE_PIXEL_PNG, insert_record


def _write_upload(name: str, content: bytes = ONE_PIXEL_PNG) -> str:
    path = os.path.join(main.UPLOADS_DIR, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(content)
    return path


def _set_paths(record_id: int, *, image_path: str = "", dicom_file: str | None = None) -> None:
    session = main.SessionLocal()
    try:
        record = session.query(main.PatientRecord).filter(main.PatientRecord.id == record_id).first()
        record.image_path = image_path
        record.dicom_file = dicom_file
        session.commit()
    finally:
        session.close()


def _token(record_id: int) -> str:
    return main.mint_patient_token(record_id)


def test_patient_viewer_renders_controls_for_multiple_images(admin_client, clean_static):
    _write_upload("v1.png")
    _write_upload("v2.png")
    record_id = insert_record()
    _set_paths(record_id, image_path="/static/uploads/v1.png,/static/uploads/v2.png")
    token = _token(record_id)

    html = admin_client.get(f"/patient/{token}").text

    # Mobile + viewer scaffolding.
    assert 'name="viewport"' in html
    assert 'id="imageLightbox"' in html
    assert 'id="lightboxSave"' in html
    assert 'class="btn-save-all"' in html
    assert html.count('class="save-btn"') == 2
    assert html.count('class="scan-img scan-thumb"') == 2
    # DICOM mode scaffolding is present (toolbar appears when DICOM series exist).
    assert 'id="btnDicomMode"' in html
    assert 'id="dicomModePanel"' in html
    # Tokenized image sources.
    assert "/static/uploads/v1.png?patient_token=" in html
    assert "/static/uploads/v2.png?patient_token=" in html
    # No broken legacy double-binding issue is required; just ensure inline open handler exists.
    assert "openLightboxByUrl(" in html


def test_patient_viewer_empty_state_has_no_broken_gallery(admin_client):
    record_id = insert_record(image_path="")
    token = _token(record_id)

    html = admin_client.get(f"/patient/{token}").text

    assert "لا توجد صور مرفوعة لهذا السجل حالياً." in html
    assert 'class="scan-img' not in html
    assert 'class="btn-save-all"' not in html
    # DICOM empty state is shown when no DICOM files.
    assert "لا توجد ملفات DICOM متاحة لهذا السجل حالياً. يمكنك استخدام معاينة PNG." in html


def test_patient_image_assets_load_with_valid_token_and_no_store(clean_db, clean_static):
    from fastapi.testclient import TestClient

    _write_upload("img_a.png", b"IMG-A")
    _write_upload("img_b.png", b"IMG-B")
    record_id = insert_record()
    _set_paths(record_id, image_path="/static/uploads/img_a.png,/static/uploads/img_b.png")
    token = _token(record_id)

    with TestClient(main.app) as client:
        page = client.get(f"/patient/{token}")
        a = client.get(f"/static/uploads/img_a.png", params={"patient_token": token})
        b = client.get(f"/static/uploads/img_b.png", params={"patient_token": token})
        missing = client.get("/static/uploads/nope.png", params={"patient_token": token})
        bad = client.get("/static/uploads/img_a.png", params={"patient_token": "bad"})

    assert page.status_code == 200
    assert a.status_code == 200 and a.content == b"IMG-A"
    assert a.headers.get("cache-control") == "no-store"
    assert b.status_code == 200 and b.content == b"IMG-B"
    assert b.headers.get("cache-control") == "no-store"
    assert missing.status_code in {403, 404}
    assert bad.status_code in {401, 403, 404}


def test_patient_dicom_series_payload_is_tokenized_and_skips_missing(admin_client, clean_static):
    import numpy as np
    import pydicom
    from pydicom.dataset import FileDataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian, SecondaryCaptureImageStorage, generate_uid

    dicom_path = os.path.join(main.UPLOADS_DIR, "scan1.dcm")
    os.makedirs(os.path.dirname(dicom_path), exist_ok=True)
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = SecondaryCaptureImageStorage
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = FileDataset(dicom_path, {}, file_meta=meta, preamble=b"\0" * 128)
    ds.PatientName = "T"
    ds.Modality = "CT"
    ds.Rows = 2
    ds.Columns = 2
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    ds.SOPClassUID = meta.MediaStorageSOPClassUID
    ds.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
    ds.PixelSpacing = [1.0, 1.0]
    ds.PixelData = np.array([[0, 1], [2, 3]], dtype=np.uint16).tobytes()
    ds.save_as(dicom_path, enforce_file_format=True)

    record_id = insert_record()
    _set_paths(record_id, image_path="", dicom_file="/static/uploads/scan1.dcm,/static/uploads/missing.dcm")
    token = _token(record_id)

    html = admin_client.get(f"/patient/{token}").text

    # Existing DICOM is exposed with a record-scoped token; missing file is excluded.
    assert "/static/uploads/scan1.dcm?patient_token=" in html
    assert "missing.dcm" not in html
    assert "patient-dicom-data" in html
    # Viewer controls render when a DICOM series exists.
    for attr in ("data-pt-tool=\"Scroll\"", "data-pt-tool=\"WindowLevel\"", "data-pt-tool=\"ZoomAndPan\"", "data-pt-slice=\"-1\"", "data-pt-zoom=\"0.2\"", "id=\"patientDicomReset\""):
        assert attr in html, attr


def test_patient_single_image_still_renders_save_and_lightbox(admin_client, clean_static):
    _write_upload("one.png")
    record_id = insert_record()
    _set_paths(record_id, image_path="/static/uploads/one.png")
    token = _token(record_id)

    html = admin_client.get(f"/patient/{token}").text

    assert html.count('class="save-btn"') == 1
    assert f'/patient/{token}/images/0' in html
    assert f'/patient/{token}/images.zip' in html
    assert 'id="lightboxSave"' in html
