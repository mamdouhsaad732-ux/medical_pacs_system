"""Layout contract for the Secretary QR/report preview.

The Secretary preview must match the Admin report view as a clean A4 report:
no pre-printed clinic logo/name (stationery already has it), patient details at top,
report text below details, QR on the left, and A4 print styling.
"""

import os

import main
from conftest import insert_record


def _first_style(html: str) -> str:
    start = html.find("<style>")
    end = html.find("</style>")
    assert start != -1 and end > start, "page has no inline stylesheet"
    return html[start:end]


def _write_qr(name: str) -> None:
    os.makedirs(main.QRS_DIR, exist_ok=True)
    with open(os.path.join(main.QRS_DIR, name), "wb") as handle:
        handle.write(b"\x89PNG\r\n\x1a\n")


def test_secretary_preview_modal_layout_has_no_logo_and_keeps_report_qr(secretary_client, clean_static):
    qr_name = "secretary_design_modal_qr.png"
    _write_qr(qr_name)
    insert_record(qr_code=qr_name)

    html = secretary_client.get("/secretary").text
    css = _first_style(html)

    # No clinic logo/name (pre-printed on A4 stationery).
    assert 'class="brand-logo"' not in html
    assert "مركز الرنين المغناطيسي والأشعة المقطعية والسونار" not in html

    # Patient details at top.
    for field_id in ("previewPatientName", "previewBirthDate", "previewModality", "previewCreatedAt"):
        assert f'id="{field_id}"' in html, field_id

    # Report below details + QR panel present.
    assert "التقرير الطبي والأشعاعي" in html
    assert "رمز QR" in html
    assert html.count('class="panel-head"') >= 2
    assert 'id="previewQrDownload"' in html
    assert 'id="previewPrint"' in html and 'id="previewBack"' in html

    # QR clearly on the left side (named grid areas).
    assert 'grid-template-areas: "report qr"' in css
    assert ".preview-qr { grid-area: qr; }" in css


def test_secretary_standalone_preview_layout_has_no_logo_and_keeps_actions(secretary_client, clean_static):
    qr_name = "secretary_design_page_qr.png"
    _write_qr(qr_name)
    record_id = insert_record(report="تقرير جاهز", qr_code=qr_name)

    html = secretary_client.get(f"/secretary/qr-preview/{record_id}").text
    css = _first_style(html)
    print_block = css.split("@media print", 1)[1]

    # No clinic logo/name (pre-printed on A4 stationery).
    assert 'class="brand-logo"' not in html
    assert "مركز الرنين المغناطيسي والأشعة المقطعية والسونار" not in html
    assert "/static/image/MRI%20IMAGE.jpg" not in html

    # Patient details at top.
    assert "اسم المريض" in html and "تاريخ الولادة" in html
    assert "نوع الفحص" in html and "تاريخ الرفع" in html
    # Report below details + QR left.
    assert "التقرير الطبي والأشعاعي" in html and "رمز QR" in html
    assert "/static/qrs/" in html and "تحميل رمز QR" in html
    assert 'action="/save-report"' in html
    assert "syncPrintReport" in html
    assert 'grid-template-areas: "report qr"' in css

    # A4 print contract.
    assert 'grid-template-areas: "report qr"' in print_block
    assert ".content-grid > form, .report-panel" in print_block
    assert ".content-grid > .qr-wrap, .qr-panel" in print_block
    assert "break-inside: avoid" in print_block
    assert ".print-show { display: block !important; }" in print_block


def test_secretary_and_admin_report_share_palette_tokens(admin_client, secretary_client, clean_static):
    record_id = insert_record()

    admin_css = _first_style(admin_client.get(f"/doctor/report/{record_id}").text)
    secretary_css = _first_style(secretary_client.get(f"/secretary/qr-preview/{record_id}").text)

    for token in ("--brand-blue: #0068a8", "--brand-blue-dark: #004f80", "--brand-gold: #f8c000"):
        assert token in admin_css, token
        assert token in secretary_css, token
