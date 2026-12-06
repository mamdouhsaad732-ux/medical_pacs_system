"""Visual-design contract for the Secretary QR/report preview.

The Secretary preview must read as the same document identity as the Admin report
view: shared logo/branding header, gold accent, blue/slate palette, metadata cards,
side-by-side report + QR panels, and an A4 print layout.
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


def test_secretary_preview_modal_uses_admin_report_branding(secretary_client, clean_static):
    qr_name = "secretary_design_modal_qr.png"
    _write_qr(qr_name)
    insert_record(qr_code=qr_name)

    html = secretary_client.get("/secretary").text
    css = _first_style(html)

    # Same identity header and logo as admin_report.html.
    assert 'class="brand-logo"' in html
    assert "/static/image/MRI%20IMAGE.jpg" in html
    assert "مركز محردة للرنين المغناطيسي والطبقي المحوري" in html
    assert "الدكتور سامر ممدوح سعد — معاينة التقرير الطبي" in html
    assert ".preview-brand::after" in css
    assert "var(--brand-gold)" in css
    assert "--brand-blue: #0068a8" in css
    assert "--brand-blue-dark: #004f80" in css

    # Structured metadata strip + the same two-panel report/QR composition.
    for field_id in ("previewPatientName", "previewBirthDate", "previewModality", "previewCreatedAt"):
        assert f'id="{field_id}"' in html, field_id
    assert "التقرير الطبي التشخيصي" in html
    assert "رمز QR" in html
    assert html.count('class="panel-head"') >= 2
    assert "grid-template-columns: 1fr 240px" in css
    assert 'id="previewQrDownload"' in html
    assert 'id="previewPrint"' in html and 'id="previewBack"' in html


def test_secretary_standalone_preview_uses_admin_report_branding(secretary_client, clean_static):
    qr_name = "secretary_design_page_qr.png"
    _write_qr(qr_name)
    record_id = insert_record(report="تقرير مصمم", qr_code=qr_name)

    html = secretary_client.get(f"/secretary/qr-preview/{record_id}").text
    css = _first_style(html)
    print_block = css.split("@media print", 1)[1]

    assert 'class="brand-logo"' in html
    assert "/static/image/MRI%20IMAGE.jpg" in html
    assert "مركز محردة للرنين المغناطيسي والطبقي المحوري" in html
    assert "الدكتور سامر ممدوح سعد — معاينة التقرير الطبي" in html
    assert "اسم المريض" in html and "تاريخ الولادة" in html
    assert "نوع الفحص" in html and "تاريخ الرفع" in html
    assert "التقرير الطبي التشخيصي" in html and "رمز QR" in html
    assert "/static/qrs/" in html and "تحميل الـ QR" in html
    assert 'action="/save-report"' in html
    assert "syncPrintReport" in html

    # Shared design primitives and the existing A4 side-by-side print contract.
    assert ".brand-head::after" in css
    assert "var(--brand-gold)" in css
    assert "--brand-blue: #0068a8" in css
    assert "grid-template-columns: 1fr 240px" in css
    assert "grid-template-columns: 1fr 42mm" in print_block
    assert ".content-grid > form" in print_block
    assert ".content-grid > .qr-wrap" in print_block
    assert "break-inside: avoid" in print_block
    assert ".print-show { display: block !important; }" in print_block


def test_secretary_and_admin_report_share_brand_tokens(admin_client, secretary_client, clean_static):
    record_id = insert_record()

    admin_css = _first_style(admin_client.get(f"/doctor/report/{record_id}").text)
    secretary_css = _first_style(secretary_client.get(f"/secretary/qr-preview/{record_id}").text)

    for token in ("--brand-blue: #0068a8", "--brand-blue-dark: #004f80", "--brand-gold: #f8c000"):
        assert token in admin_css, token
        assert token in secretary_css, token
