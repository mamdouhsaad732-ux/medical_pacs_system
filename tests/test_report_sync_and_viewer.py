"""Regression contracts for report save-sync, A4 printing and viewer parity.

These are output-level tests (HTML/CSS/JS strings and HTTP headers) rather than a
browser harness: they lock the parts a future refactor could silently break — the
cache-busted QR URL returned by the save route, the same-page print grids, and the
real DWV scroll API used by both viewers.
"""

import os
import re

import main
from conftest import get_record, insert_record


def _first_style(html: str) -> str:
    start = html.find("<style>")
    end = html.find("</style>")
    assert start != -1 and end > start, "page has no inline stylesheet"
    return html[start:end]


def _save_json(client, record_id: int, report: str):
    return client.post(
        "/save-report",
        data={"record_id": record_id, "report": report},
        headers={"Accept": "application/json"},
        follow_redirects=False,
    )


def _write_file(directory: str, name: str, content: bytes = b"\x89PNG\r\n\x1a\n") -> str:
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, name)
    with open(path, "wb") as handle:
        handle.write(content)
    return path


# --- save response carries a fresh, cache-busted QR ------------------------------


def test_json_save_returns_qr_code_and_versioned_src(admin_client, clean_static):
    record_id = insert_record(report="تقرير قديم")

    response = _save_json(admin_client, record_id, "تقرير جديد")

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["qr_code"] == f"qr_{record_id}.png"
    assert payload["qr_src"].startswith(f"/static/qrs/qr_{record_id}.png?v=")

    saved = get_record(record_id)
    assert saved.report == "تقرير جديد"
    assert os.path.isfile(os.path.join(main.QRS_DIR, saved.qr_code))


def test_resaving_changes_the_qr_cache_version(admin_client, clean_static):
    record_id = insert_record()
    qr_path = os.path.join(main.QRS_DIR, f"qr_{record_id}.png")

    first = _save_json(admin_client, record_id, "أول").json()["qr_src"]
    # Force a different mtime for the next write so the version must change.
    os.utime(qr_path, ns=(1, 1))
    second = _save_json(admin_client, record_id, "ثاني").json()["qr_src"]

    assert first.startswith(f"/static/qrs/qr_{record_id}.png?v=")
    assert second.startswith(f"/static/qrs/qr_{record_id}.png?v=")
    assert first != second, "resaving must bust the cached QR image"


def test_protected_qr_and_uploads_are_never_cached(admin_client, clean_static):
    qr_name = "no_store_qr.png"
    upload_name = "no_store_upload.png"
    _write_file(main.QRS_DIR, qr_name)
    _write_file(main.UPLOADS_DIR, upload_name)
    insert_record(
        qr_code=qr_name,
        image_path=f"/static/uploads/{upload_name}",
    )

    qr = admin_client.get(f"/static/qrs/{qr_name}")
    upload = admin_client.get(f"/static/uploads/{upload_name}")

    assert qr.status_code == 200 and upload.status_code == 200
    assert "no-store" in qr.headers.get("cache-control", "")
    assert "no-store" in upload.headers.get("cache-control", "")


# --- a saved report never falls back to the placeholder --------------------------


def test_clean_report_text_recovers_text_appended_after_the_sentinel():
    pending = main._PENDING_REPORT_TEXT
    default = "بانتظار كتابة التقرير الطبي من السكرتارية..."

    assert main.report_is_pending(pending)
    assert main.report_is_pending(default)
    assert main.clean_report_text(f"  {default}SADASD  ") == "SADASD"
    assert main.clean_report_text(f"{pending}تقرير") == "تقرير"
    # A genuine sentence that merely starts with the same words is left intact.
    real = "بانتظار كتابة التقرير الطبي للفحص: لا كسور."
    assert main.clean_report_text(real) == real


def test_secretary_save_appended_to_placeholder_returns_and_renders_real_report(
    secretary_client, clean_static
):
    """The editor used to preload the sentinel; typing after it must still save."""
    record_id = insert_record()
    default = get_record(record_id).report
    assert main.report_is_pending(default)

    response = _save_json(secretary_client, record_id, f"{default}SADASD")

    payload = response.json()
    assert payload["ok"] is True
    assert payload["report"] == "SADASD"
    assert payload["report_text"] == "SADASD", "clients need the exact saved text"
    assert payload["patient_name"] and payload["qr_src"].startswith("/static/qrs/")
    assert get_record(record_id).report == "SADASD"

    dashboard = secretary_client.get("/secretary").text
    row_preview = re.search(r'<div class="report-preview">(.*?)</div>', dashboard, re.S)
    assert row_preview and "SADASD" in row_preview.group(1)
    assert "report-empty" not in row_preview.group(1)
    assert 'data-report="SADASD"' in dashboard
    # Both the edit button and the QR-preview button feed the modal from data-report.
    assert dashboard.count('data-report="SADASD"') >= 2
    assert default not in dashboard

    preview = secretary_client.get(f"/secretary/qr-preview/{record_id}").text
    printed = re.search(
        r'<div class="report-text print-show"[^>]*>(.*?)</div>', preview, re.S
    )
    assert printed and "SADASD" in printed.group(1)
    assert "SADASD</textarea>" in preview


def test_pending_placeholder_is_not_exposed_as_report_data(secretary_client):
    """A new record's sentinel must never become editable/previewable report text."""
    insert_record()

    html = secretary_client.get("/secretary").text

    assert 'data-report="بانتظار' not in html
    assert '<span class="report-empty">بانتظار كتابة التقرير الطبي…</span>' in html


def test_secretary_preview_prefers_saved_state_over_stale_attributes(secretary_client):
    """The modal must read the save result, not a stale data-report attribute."""
    insert_record()

    html = secretary_client.get("/secretary").text

    assert "MedicalReportState" in html
    assert "reportState.recall(rid)" in html
    assert "reportState.remember(recordId, cleaned, qrSrc, meta)" in html
    assert "result.payload.report_text" in html
    # If an older server omits the report, the submitted text is still shown.
    assert "var submittedReport = reportState.clean(input.value);" in html
    assert "if (!savedReport) savedReport = submittedReport;" in html
    # Live updates use the same cleaned value as the row.
    assert "setPreviewReport(detail.report || '')" in html
    assert "reportText.classList.remove('empty')" in html


# --- dashboards repoint the QR after a save --------------------------------------


def test_dashboards_pass_the_versioned_qr_into_the_save_refresh(admin_client, secretary_client):
    insert_record()

    for client, path in ((admin_client, "/doctor"), (secretary_client, "/secretary")):
        html = client.get(path).text
        assert "result.payload.qr_src" in html, path
        assert "qr_src" in html, path

    doctor = admin_client.get("/doctor").text
    assert "data-qr-img" in doctor
    assert "qr.src = qrSrc" in doctor

    secretary = secretary_client.get("/secretary").text
    assert "data-qr-src" in secretary
    assert "previewBtn.setAttribute('data-qr-src', qrSrc)" in secretary
    assert "report-saved" in secretary


def test_admin_report_uses_a_versioned_qr_url(admin_client, clean_static):
    qr_name = "admin_versioned_qr.png"
    _write_file(main.QRS_DIR, qr_name)
    record_id = insert_record(qr_code=qr_name)

    html = admin_client.get(f"/doctor/report/{record_id}").text

    assert f"/static/qrs/{qr_name}?v=" in html


# --- A4 print layouts put the QR on the same page --------------------------------


def test_admin_report_prints_report_and_qr_side_by_side(admin_client, clean_static):
    qr_name = "admin_print_side_qr.png"
    _write_file(main.QRS_DIR, qr_name)
    record_id = insert_record(report="تقرير للطباعة", qr_code=qr_name)

    css = _first_style(admin_client.get(f"/doctor/report/{record_id}").text)
    print_block = css.split("@media print", 1)[1]

    assert "grid-template-columns: 1fr 46mm" in print_block
    assert "break-inside: avoid" in print_block
    # The QR action button is not report content on paper.
    assert ".qr-body .btn" in print_block and "display: none" in print_block


def test_secretary_standalone_preview_prints_report_and_qr_side_by_side(secretary_client, clean_static):
    qr_name = "secretary_print_side_qr.png"
    _write_file(main.QRS_DIR, qr_name)
    record_id = insert_record(report="تقرير المعاينة", qr_code=qr_name)

    html = secretary_client.get(f"/secretary/qr-preview/{record_id}").text
    print_block = _first_style(html).split("@media print", 1)[1]

    assert "grid-template-columns: 1fr 42mm" in print_block
    assert ".content-grid > form" in print_block
    assert ".content-grid > .qr-wrap" in print_block
    assert "break-inside: avoid" in print_block
    assert f"/static/qrs/{qr_name}?v=" in html


def test_secretary_dashboard_preview_modal_prints_a4_with_qr_beside_report(secretary_client):
    insert_record()

    html = secretary_client.get("/secretary").text
    css = _first_style(html)
    print_block = css.split("@media print", 1)[1]

    assert "@page { size: A4 portrait; margin: 14mm; }" in css
    assert 'id="previewPrint"' in html
    assert "printing-preview" in print_block
    assert "grid-template-columns: 1fr 42mm" in print_block
    assert ".preview-report-text" in print_block
    assert "break-inside: avoid" in print_block


# --- patient mode switch + shared viewer helpers ---------------------------------


def test_patient_page_mode_switch_and_png_controls_stay_in_page(admin_client, clean_static):
    record_id = insert_record()

    html = admin_client.get(f"/patient/{main.mint_patient_token(record_id)}").text

    assert 'id="btnPngMode"' in html
    assert 'id="btnDicomMode"' in html
    assert 'id="pngModePanel"' in html and 'id="dicomModePanel"' in html
    # PNG lightbox navigation is still present.
    for needle in ('data-lb-dir="-1"', 'data-lb-dir="1"', "data-lb-close", "openLightboxByUrl"):
        assert needle in html, needle
    assert 'target="_blank"' not in html


def test_shared_viewer_helpers_use_the_real_dwv_scroll_api():
    with open(os.path.join("static", "js", "application.js"), encoding="utf-8") as handle:
        js = handle.read()

    assert "incrementScrollIndex" in js
    assert "decrementScrollIndex" in js
    assert "getActiveLayerGroup" in js
    assert "getActiveViewController" in js
    assert "zoomViewer" in js
    assert "resetViewer" in js
    assert "capture: true" in js
    assert "stopPropagation" in js
    # The legacy API does not exist in DWV 0.33.
    assert "getActiveDataView" not in js


def test_both_viewers_have_slice_zoom_parity_and_mobile_safe_touch():
    cases = (
        ("view_scan.html", "data-slice", "data-zoom"),
        ("patient.html", "data-pt-slice", "data-pt-zoom"),
    )

    for name, slice_attr, zoom_attr in cases:
        with open(os.path.join("templates", name), encoding="utf-8") as handle:
            text = handle.read()

        assert slice_attr in text, name
        assert zoom_attr in text, name
        assert "touch-action: none" in text, name
        assert "MedicalPacsApp.stepSlice" in text, name
        assert "MedicalPacsApp.zoomViewer" in text, name
        assert "MedicalPacsApp.resetViewer" in text, name
        assert "shouldHandle" in text, name
        assert "getActiveDataView" not in text, name
        assert "incrementSlice(" not in text, name
