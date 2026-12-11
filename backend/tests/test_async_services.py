"""Turn-3 tests: Gemini retries/friendly errors, off-loop work, OCR page rule, parallel grading."""
import asyncio
import json
import os
import re
import threading
import time

import pytest

from services import llm_service as llm_mod
from services.llm_service import LLMService
from services.ocr_service import OCRService



class FakeAPIError(Exception):
    def __init__(self, code, msg="raw provider detail SECRET-INTERNAL"):
        super().__init__(f"{code} {msg}")
        self.code = code


class _Resp:
    text = '[{"ok": true}]'


class FakeModels:
    def __init__(self, fail_codes):
        self.fail_codes = list(fail_codes)
        self.calls = 0
        self.model_seen = None

    async def generate_content(self, model, contents, config):
        self.calls += 1
        self.model_seen = model
        if self.fail_codes:
            raise FakeAPIError(self.fail_codes.pop(0))
        return _Resp()


class FakeClient:
    def __init__(self, fail_codes):
        self.aio = type("Aio", (), {})()
        self.aio.models = FakeModels(fail_codes)


def _svc(monkeypatch, fail_codes, model=None):
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(llm_mod, "RETRY_DELAYS", (0, 0, 0))
    svc = LLMService(model_name=model)
    svc.mock_mode = False
    svc.api_key = "test-key"
    svc.client = FakeClient(fail_codes)
    return svc


@pytest.mark.parametrize("code", [429, 503])
def test_retries_429_and_503_then_succeeds(monkeypatch, code):
    svc = _svc(monkeypatch, [code, code])
    out = asyncio.run(svc.generate_response("hi"))
    assert json.loads(out) == [{"ok": True}]
    assert svc.client.aio.models.calls == 3


@pytest.mark.parametrize("code", [429, 503])
def test_gives_friendly_message_after_retries(monkeypatch, code):
    svc = _svc(monkeypatch, [code] * 10)
    out = json.loads(asyncio.run(svc.generate_response("hi")))
    assert out["error"] == llm_mod.MSG_BUSY
    assert svc.client.aio.models.calls == len(llm_mod.RETRY_DELAYS) + 1
    assert "SECRET-INTERNAL" not in out["error"]


def test_other_errors_not_retried_and_hide_details(monkeypatch):
    svc = _svc(monkeypatch, [400])
    out = json.loads(asyncio.run(svc.generate_response("hi")))
    assert out["error"] == llm_mod.MSG_UNAVAILABLE
    assert svc.client.aio.models.calls == 1
    assert "SECRET-INTERNAL" not in out["error"]


def test_user_facing_messages_do_not_mention_mock_mode():
    for m in (llm_mod.MSG_BUSY, llm_mod.MSG_UNAVAILABLE, llm_mod.MSG_NOT_AVAILABLE):
        assert "mock" not in m.lower()


def test_model_comes_from_env_with_default(monkeypatch):
    monkeypatch.setenv("MOCK_MODE", "true")
    monkeypatch.setenv("GEMINI_MODEL", "my-test-model")
    assert LLMService().model_name == "my-test-model"
    monkeypatch.delenv("GEMINI_MODEL")
    # .env is loaded at import time, so only the fallback constant is checked here
    assert LLMService().model_name


def test_gemini_call_does_not_block_event_loop(monkeypatch):
    """A slow Gemini call must not stop other coroutines from running."""
    svc = _svc(monkeypatch, [])

    async def slow(model, contents, config):
        await asyncio.sleep(0.3)
        return _Resp()
    svc.client.aio.models.generate_content = slow

    async def main():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1
        t = asyncio.create_task(ticker())
        await svc.generate_response("hi")
        t.cancel()
        return ticks
    assert asyncio.run(main()) >= 10


# ------------------------------------------------------------------ OCR page rule

def _scanned_pdf():
    import fitz
    doc = fitz.open()
    doc.new_page()  # blank page: no text layer, like a scan
    data = doc.tobytes()
    doc.close()
    return data


def test_text_pages_are_not_rendered_as_images(tmp_path):
    import fitz
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "\n".join(["Photosynthesis converts light energy into chemical energy."] * 8))
    p = tmp_path / "t.pdf"
    p.write_bytes(doc.tobytes())
    doc.close()
    text, images = OCRService.get_pdf_content(str(p))
    assert "Photosynthesis" in text
    assert images == []


def test_pages_without_text_are_rendered_and_capped(tmp_path):
    import fitz
    doc = fitz.open()
    for _ in range(8):
        doc.new_page()
    p = tmp_path / "s.pdf"
    p.write_bytes(doc.tobytes())
    doc.close()
    text, images = OCRService.get_pdf_content(str(p))
    try:
        assert 0 < len(images) <= 5
    finally:
        OCRService.close_images(images)


def test_mixed_pdf_renders_only_the_empty_page(tmp_path):
    import fitz
    doc = fitz.open()
    pg = doc.new_page()
    pg.insert_text((72, 72), "\n".join(["Long text line about cells and membranes."] * 12))
    doc.new_page()
    p = tmp_path / "m.pdf"
    p.write_bytes(doc.tobytes())
    doc.close()
    _, images = OCRService.get_pdf_content(str(p))
    try:
        assert len(images) == 1
    finally:
        OCRService.close_images(images)


def test_close_images_closes_them():
    from PIL import Image
    im = Image.new("RGB", (4, 4))
    OCRService.close_images([im])
    with pytest.raises(Exception):
        im.load() if im.im is not None else im.getpixel((0, 0))


def test_ocr_and_vector_calls_run_off_the_event_loop(client, teacher, pdf_bytes, monkeypatch):
    """OCR + vector store are called from a worker thread, never the loop thread."""
    from routers import generate as gen
    seen = {}
    loop_thread = {}
    real_ocr = OCRService.process_session_files

    def spy(session_id):
        seen["ocr"] = threading.get_ident()
        return real_ocr(session_id)
    monkeypatch.setattr(OCRService, "process_session_files", staticmethod(spy))
    from services import security
    real_begin = security.begin_generation

    def begin(uid):  # called by the async route itself, i.e. on the event-loop thread
        loop_thread["id"] = threading.get_ident()
        return real_begin(uid)
    monkeypatch.setattr(security, "begin_generation", begin)
    r = client.post("/api/upload", files={"files": ("a.pdf", pdf_bytes, "application/pdf")}, headers=teacher["headers"])
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    body = {"session_id": sid, "sections": [{"type": "mcq", "count": 1, "marks": 1}]}
    r = client.post("/api/generate", json=body, headers=teacher["headers"])
    assert r.status_code == 200, r.text
    assert "ocr" in seen, "OCR was never called"
    # TestClient runs the app's event loop in its own thread; the worker thread must differ from it.
    assert seen["ocr"] != loop_thread["id"]


# ------------------------------------------------------------------ parallel grading

def test_grading_runs_in_parallel_but_never_more_than_three(client, teacher, student, db, stub_llm):
    from db import models
    import uuid
    qs = [{"type": "short", "question": f"Explain topic number {i} in a few words.", "answer": "model",
           "explanation": "x"} for i in range(8)]
    exam = models.Exam(user_id=teacher["id"], session_id=str(uuid.uuid4()), title="T", subject="S",
                       date="2026-01-01", total_marks=8, time_limit="1 Hours", passing_percentage=40,
                       mcq_marks=1, short_marks=1, long_marks=1, questions_data=qs)
    db.add(exam); db.commit(); db.refresh(exam)
    from test_scoring_and_access import _start
    from conftest import code_for
    att = _start(client, student, exam.id)
    answers = [{"question_id": q["id"], "response": f"my answer {i}"} for i, q in enumerate(att["questions"])]
    assert client.post(f"/api/attempts/{att['attempt_id']}/submit", json={"answers": answers},
                       headers=student["headers"]).status_code == 200

    active = {"now": 0, "max": 0}
    orig = stub_llm.generate_response

    async def counting(prompt, system_prompt="", images=None, response_schema=None):
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
        try:
            await asyncio.sleep(0.15)
            return await orig(prompt, system_prompt, images, response_schema)
        finally:
            active["now"] -= 1
    stub_llm.generate_response = counting
    try:
        t0 = time.time()
        r = client.post(f"/api/attempts/{att['attempt_id']}/grade", json={}, headers=student["headers"])
        elapsed = time.time() - t0
    finally:
        stub_llm.generate_response = orig
    assert r.status_code == 200, r.text
    assert active["max"] == 3
    assert elapsed < 8 * 0.15  # would take 1.2s+ if sequential


# ------------------------------------------------------------------ JSON replies

def test_schema_is_sent_to_gemini(monkeypatch):
    seen = {}
    svc = _svc(monkeypatch, [])

    async def capture(model, contents, config):
        seen["config"] = config
        return _Resp()
    svc.client.aio.models.generate_content = capture
    asyncio.run(svc.generate_response("hi", response_schema=llm_mod.GRADING_SCHEMA))
    assert seen["config"].response_mime_type == "application/json"
    assert seen["config"].response_schema is not None


@pytest.mark.parametrize("reply", [
    '```json\n{"content_score": 2, "feedback": "f", "missing": ""}\n```',
    '```JSON\n{"content_score": 2, "feedback": "f", "missing": ""}\n```',
    '```\n{"content_score": 2, "feedback": "f", "missing": ""}',          # closing fence cut off
    'Here is the grade:\n{"content_score": 2, "feedback": "f", "missing": ""}\nHope this helps!',
])
def test_parser_strips_fences_and_prose(reply):
    svc = LLMService.__new__(LLMService)
    assert json.loads(svc.parse_json_response(reply, raw=True))["content_score"] == 2


def test_questions_parse_from_fenced_reply():
    svc = LLMService.__new__(LLMService)
    out = svc.parse_json_response('```json\n[{"type":"mcq","question":"q","answer":"A"}]\n```')
    assert out and out[0]["type"] == "mcq"


def test_unparseable_grading_reply_goes_to_manual_review(stub_llm):
    from services.grading_service import GradingService
    g = GradingService()
    g.llm_service = stub_llm
    orig = stub_llm.generate_response

    async def garbage(prompt, system_prompt="", images=None, response_schema=None):
        return "Sorry, I cannot grade this. {not json"
    stub_llm.generate_response = garbage
    try:
        res = asyncio.run(g.grade_answer("Q?", "model", "student answer", 4))
    finally:
        stub_llm.generate_response = orig
    assert res["needs_manual_review"] is True and res["score"] is None
    assert "manual review" in res["error"].lower()


def test_generate_and_grade_ask_for_a_schema(client, teacher, student, make_exam, stub_llm):
    from test_scoring_and_access import _start, _short_qid
    stub_llm.schemas.clear()
    exam_id = make_exam(teacher)
    att = _start(client, student, exam_id)
    client.post(f"/api/attempts/{att['attempt_id']}/submit",
                json={"answers": [{"question_id": _short_qid(att), "response": "mass attracts mass"}]}, headers=student["headers"])
    assert client.post(f"/api/attempts/{att['attempt_id']}/grade", json={}, headers=student["headers"]).status_code == 200
    assert llm_mod.GRADING_SCHEMA in stub_llm.schemas
