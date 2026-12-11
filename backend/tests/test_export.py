"""PDF/DOCX export: Unicode fonts, logo mapping, per-export temp folders, fpdf2 compatibility."""
import io
import os
import uuid
import zipfile

import fitz
import pytest
from PIL import Image

from conftest import BACKEND_DIR
from services import export_service
from services.export_service import ExportService, resolve_logo_path

LOGOS = os.path.join(BACKEND_DIR, "static", "logos")

QUESTIONS = [
    {"type": "mcq", "question": "Area of a circle: x² + πr² = ? Also √2 is...", "options": ["A) πr²", "B) 2πr", "C) √r", "D) x²"], "answer": "A", "bloom_level": "Apply"},
    {"type": "short", "question": "پاکستان کا دارالحکومت کیا ہے؟", "answer": "اسلام آباد", "bloom_level": "Remember"},
    {"type": "long", "question": "Explain “quotes” — and → arrows ≥ ≤ ±.", "answer": "Because.", "bloom_level": "Analyze"},
]


def _body(fmt, **extra):
    body = {"session_id": str(uuid.uuid4()), "format": fmt, "questions": QUESTIONS, "subject": "Maths", "exam_title": "Midterm",
            "branding": {"uni": "Test University", "dept": "Science", "enable_watermark": True, "watermark_text": "CONFIDENTIAL"},
            "student_info": {"enabled": True, "show_bloom_tags": True}, "total_marks": 15, "passing_marks": 6}
    body.update(extra)
    return body


def _pdf_text(data: bytes) -> str:
    with fitz.open(stream=data, filetype="pdf") as doc:
        return "".join(page.get_text() for page in doc)


@pytest.fixture()
def logo_url(client, teacher):
    buf = io.BytesIO()
    Image.new("RGB", (40, 40), "red").save(buf, "PNG")
    r = client.post("/api/upload-logo", headers=teacher["headers"], files={"file": ("l.png", buf.getvalue(), "image/png")})
    url = r.json()["logo_url"]
    yield url
    path = os.path.join(LOGOS, url.rsplit("/", 1)[1])
    if os.path.exists(path):
        os.remove(path)


def test_pdf_keeps_urdu_and_maths_symbols(client, teacher):
    r = client.post("/api/export", headers=teacher["headers"], json=_body("pdf"))
    assert r.status_code == 200, r.text
    text = _pdf_text(r.content)
    for needle in ("x²", "π", "√", "“quotes”", "→", "≥", "±"):
        assert needle in text, f"{needle!r} missing from PDF text"
    # Urdu is shaped into presentation forms, so compare letters rather than exact words
    assert any("\u0600" <= ch <= "\u06ff" or "\ufb50" <= ch <= "\ufeff" for ch in text), "no Urdu glyphs in PDF"
    assert "????" not in text


def test_pdf_answer_key_and_two_column_layout(client, teacher):
    r = client.post("/api/export", headers=teacher["headers"], json=_body("pdf", is_answer_key=True))
    assert r.status_code == 200 and "CORRECT ANSWER" in _pdf_text(r.content)
    body = _body("pdf")
    body["student_info"]["multi_column_mcqs"] = True
    assert client.post("/api/export", headers=teacher["headers"], json=body).status_code == 200


def test_pdf_with_logo_and_watermark(client, teacher, logo_url):
    r = client.post("/api/export", headers=teacher["headers"], json=_body("pdf", branding={
        "uni": "U", "dept": "D", "enable_watermark": True, "watermark_text": "SECRET ✓", "logo_path": logo_url}))
    assert r.status_code == 200
    assert r.content.startswith(b"%PDF")
    with fitz.open(stream=r.content, filetype="pdf") as doc:
        assert doc[0].get_images(), "logo was not embedded"
        assert "SECRET" in doc[0].get_text()


def test_docx_with_logo_and_unicode(client, teacher, logo_url):
    r = client.post("/api/export", headers=teacher["headers"], json=_body("docx", branding={
        "uni": "U", "dept": "D", "enable_watermark": True, "watermark_text": "X", "logo_path": logo_url}))
    assert r.status_code == 200
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert any(n.startswith("word/media/") for n in z.namelist()), "logo missing from DOCX"
    assert "اسلام آباد".encode() in z.read("word/document.xml") or "پاکستان".encode() in z.read("word/document.xml")


def test_download_keeps_a_readable_file_name(client, teacher):
    r = client.post("/api/export", headers=teacher["headers"], json=_body("pdf"))
    cd = r.headers["content-disposition"]
    assert "Maths_15Marks" in cd and ".pdf" in cd


def test_export_folder_is_deleted_after_download(client, teacher):
    before = set(os.listdir(export_service.EXPORT_TMP_ROOT)) if os.path.isdir(export_service.EXPORT_TMP_ROOT) else set()
    assert client.post("/api/export", headers=teacher["headers"], json=_body("pdf")).status_code == 200
    assert client.post("/api/export", headers=teacher["headers"], json=_body("docx")).status_code == 200
    after = set(os.listdir(export_service.EXPORT_TMP_ROOT))
    assert after <= before, f"leftover export folders: {after - before}"


def test_each_export_gets_its_own_folder():
    svc = ExportService()
    a, b = svc._get_export_path(), svc._get_export_path()
    assert a != b and os.path.dirname(a) == os.path.dirname(b) == export_service.EXPORT_TMP_ROOT


@pytest.mark.parametrize("ref", ["../../etc/passwd", "/etc/passwd", "C:\\Windows\\win.ini", "logo_x.png", "http://evil/static/logos/../../main.py",
                                 "http://h/static/logos/logo_00000000-0000-0000-0000-000000000000.png", "", None, "static/logos/", 5])
def test_logo_resolver_rejects_everything_but_real_logo_files(ref):
    assert resolve_logo_path(ref) is None


def test_logo_resolver_maps_url_to_the_real_file(logo_url):
    name = logo_url.rsplit("/", 1)[1]
    real = os.path.join(LOGOS, name)
    assert resolve_logo_path(logo_url) == real
    assert resolve_logo_path(name) == real
    assert resolve_logo_path(f"http://other-host:9/anything/{name}?x=1") == real  # only the file name matters


def test_other_paths_never_reach_the_pdf_writer(client, teacher, monkeypatch):
    seen = []
    from fpdf import FPDF
    real_image = FPDF.image
    monkeypatch.setattr(FPDF, "image", lambda self, name, *a, **k: (seen.append(name), real_image(self, name, *a, **k))[1])
    victim = os.path.join(BACKEND_DIR, "static", "logos")  # a folder: must be refused, not opened
    r = client.post("/api/export", headers=teacher["headers"], json=_body("pdf", branding={"logo_path": victim, "uni": "U"}))
    assert r.status_code == 200 and seen == []


def test_fpdf2_is_installed_and_supports_rotation():
    import fpdf
    assert fpdf.__version__.split(".")[0] == "2"
    assert hasattr(fpdf.FPDF, "rotation")


def test_requirements_files_use_fpdf2():
    for path in (os.path.join(BACKEND_DIR, "requirements.txt"), os.path.join(BACKEND_DIR, "..", "requirements.txt")):
        lines = [l.strip().lower() for l in open(path)]
        assert not any(l == "fpdf" for l in lines), path
        assert any(l.startswith("fpdf2") for l in lines) and any(l.startswith("uharfbuzz") for l in lines), path


def test_no_latin1_encoding_left_in_pdf_code():
    src = open(os.path.join(BACKEND_DIR, "services", "export_service.py"), encoding="utf-8").read()
    assert "latin-1" not in src.replace("No transliteration and no latin-1", "") and "latin1" not in src
