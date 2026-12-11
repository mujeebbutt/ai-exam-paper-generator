"""
Offline test harness: temp SQLite DB, Gemini stubbed, Sentry disabled, no network.
Everything that touches env/DB is set up BEFORE `main` is imported.
"""
import asyncio
import json
import os
import re
import sys
import tempfile
import uuid

import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

_TMP = tempfile.mkdtemp(prefix="ustadexam_tests_")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/test.db?check_same_thread=false&timeout=30"
os.environ["UPLOAD_DIR"] = os.path.join(_TMP, "uploads")
os.environ["MOCK_MODE"] = "true"            # LLMService never builds a Gemini client
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-" + "x" * 40)
os.environ["ENVIRONMENT"] = "development"
os.environ["GENERATION_COOLDOWN_SECONDS"] = "0"
os.environ["GENERATION_DAILY_LIMIT"] = "1000"

import sentry_sdk  # noqa: E402
sentry_sdk.init = lambda *a, **k: None       # never send events from tests

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
from db.database import SessionLocal  # noqa: E402
from db import models  # noqa: E402
from routers import generate as generate_router, attempts as attempts_router  # noqa: E402
from services.llm_service import LLMService  # noqa: E402


class StubLLM:
    """Stands in for Gemini. Records every prompt it receives."""
    mock_mode = False  # generate.py checks this to decide whether to bypass the prompt pipeline

    def __init__(self):
        self.mcq_answer = "A"   # what the "model" writes in an MCQ's answer field
        self.prompts = []
        self.schemas = []
        self.delay = 0.0
        self.grade_content_score = 3

    async def generate_response(self, prompt, system_prompt="", images=None, response_schema=None):
        self.schemas.append(response_schema)
        self.prompts.append(prompt)
        if self.delay:
            await asyncio.sleep(self.delay)
        if "Student's Response" in prompt or "STUDENT RESPONSE" in prompt.upper():
            return json.dumps({"content_score": self.grade_content_score, "rubric_criteria": [],
                               "feedback": "ok", "missing": ""})
        out = []
        for n, t in re.findall(r"Generate exactly (\d+) of type '(\w+)'", prompt):
            for _ in range(int(n)):
                u = uuid.uuid4().hex
                q = {"type": t, "question": f"Evaluate alpha{u[:6]} beta{u[6:12]} gamma{u[12:18]} delta{u[18:24]} epsilon{u[24:]} thoroughly",
                     "answer": self.mcq_answer if t == "mcq" else "model answer text", "explanation": "because"}
                if t == "mcq":
                    q["options"] = ["A) one", "B) two", "C) three", "D) four"]
                out.append(q)
        return json.dumps(out)

    def parse_json_response(self, text, raw=False):
        return LLMService.parse_json_response(self, text, raw=raw)


@pytest.fixture(scope="session")
def stub_llm():
    stub = StubLLM()
    generate_router.llm_service = stub
    attempts_router.grading_service.llm_service = stub
    return stub


@pytest.fixture(autouse=True)
def _reset(stub_llm):
    stub_llm.prompts.clear()
    stub_llm.delay = 0.0
    stub_llm.mcq_answer = "A"
    # Reset any in-memory limiters the app keeps (names differ between old/new code).
    try:
        from services import security
        security.reset_all()
    except Exception:
        pass
    yield


@pytest.fixture(scope="session")
def client():
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture()
def db():
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _register(client, role, name=None):
    email = f"{role}-{uuid.uuid4().hex[:10]}@example.com"
    body = {"full_name": name or f"Test {role}", "email": email, "password": "password123",
            "role": role, "terms_accepted": True}
    body["grade" if role == "student" else "subject"] = "Grade 10" if role == "student" else "Math"
    r = client.post("/api/auth/register", json=body)
    assert r.status_code == 200, r.text
    data = r.json()
    return {"headers": {"Authorization": f"Bearer {data['access_token']}"},
            "id": data["user"]["id"], "email": email}


@pytest.fixture()
def teacher(client):
    return _register(client, "teacher")


@pytest.fixture()
def teacher2(client):
    return _register(client, "teacher")


@pytest.fixture()
def student(client):
    return _register(client, "student")


@pytest.fixture()
def student2(client):
    return _register(client, "student")


@pytest.fixture()
def make_exam(db):
    """Insert an exam straight into the DB (no LLM) owned by `owner` (a user dict)."""
    def _make(owner):
        qs = [
            {"type": "mcq", "question": "Pick the right one?", "options": ["A) a", "B) b", "C) c", "D) d"],
             "answer": "A", "explanation": "x"},
            {"type": "short", "question": "Explain gravity briefly.", "answer": "Mass attracts mass.", "explanation": "x"},
        ]
        exam = models.Exam(user_id=owner["id"], session_id=str(uuid.uuid4()), title="T", subject="Physics",
                           date="2026-01-01", total_marks=5, time_limit="1 Hours", passing_percentage=40,
                           mcq_marks=1, short_marks=4, long_marks=10, questions_data=qs)
        db.add(exam)
        db.commit()
        db.refresh(exam)
        return exam.id
    return _make


def tiny_pdf(text="Photosynthesis converts light energy into chemical energy. " * 5) -> bytes:
    import fitz
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


@pytest.fixture()
def pdf_bytes():
    return tiny_pdf()


def code_for(exam_id: int) -> str:
    """The exam's share code (what a student's link carries)."""
    s = SessionLocal()
    try:
        return s.query(models.Exam).filter_by(id=exam_id).first().share_code
    finally:
        s.close()


@pytest.fixture(autouse=True)
def _leave_no_logo_files():
    """Uploaded logos land in backend/static/logos. Whatever a test adds there is removed
    afterwards, and a test that tries to remove more than it added can't touch old files."""
    logo_dir = os.path.join(BACKEND_DIR, "static", "logos")
    os.makedirs(logo_dir, exist_ok=True)
    before = set(os.listdir(logo_dir))
    yield
    for name in set(os.listdir(logo_dir)) - before:
        path = os.path.join(logo_dir, name)
        if os.path.isfile(path):
            os.remove(path)
    assert set(os.listdir(logo_dir)) == before, "a test left files in static/logos"
