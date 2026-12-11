"""Scoring, MCQ matching, answer leak, one-attempt rule, share codes, schema upgrade, DB-save failure."""
import json
import uuid

import pytest
from sqlalchemy import create_engine, text

from conftest import code_for
from db import models
from utils import mcq

OPTS = ["A) 3", "B) 4", "C) Banana", "D) 5"]


def _start(client, who, exam_id):
    r = client.post("/api/attempts/start", json={"exam_id": exam_id, "share_code": code_for(exam_id)}, headers=who["headers"])
    assert r.status_code == 200, r.text
    return r.json()


def _mcq_qid(att):
    return next(q["id"] for q in att["questions"] if q["type"] == "mcq")


def _short_qid(att):
    return next(q["id"] for q in att["questions"] if q["type"] == "short")


# ---------------------------------------------------------------- 1. scoring

def test_duplicate_answers_last_one_wins(client, teacher, student, make_exam, db):
    exam_id = make_exam(teacher)  # q1 = MCQ, correct answer "A", 1 mark
    att = _start(client, student, exam_id)
    q = _mcq_qid(att)
    answers = [{"question_id": q, "response": "B"}, {"question_id": q, "response": "A"}]  # last = correct
    assert client.post(f"/api/attempts/{att['attempt_id']}/submit", json={"answers": answers}, headers=student["headers"]).status_code == 200
    db.expire_all()
    rows = db.query(models.StudentAnswer).filter_by(attempt_id=att["attempt_id"]).all()
    assert len(rows) == 1 and rows[0].student_response == "A" and rows[0].is_correct is True
    assert db.query(models.StudentAttempt).get(att["attempt_id"]).total_score == 1


def test_duplicate_answers_cannot_stack_marks(client, teacher, student, make_exam, db):
    exam_id = make_exam(teacher)
    att = _start(client, student, exam_id)
    q = _mcq_qid(att)
    answers = [{"question_id": q, "response": "A"}] * 5
    client.post(f"/api/attempts/{att['attempt_id']}/submit", json={"answers": answers}, headers=student["headers"])
    db.expire_all()
    assert db.query(models.StudentAttempt).get(att["attempt_id"]).total_score == 1  # not 5


def test_score_never_exceeds_max_score(client, teacher, student, make_exam, db, stub_llm):
    exam_id = make_exam(teacher)
    att = _start(client, student, exam_id)
    attempt = db.query(models.StudentAttempt).get(att["attempt_id"])
    attempt.max_score = 0.5  # smaller than the marks actually earned
    db.commit()
    answers = [{"question_id": _mcq_qid(att), "response": "A"}, {"question_id": _short_qid(att), "response": "mass"}]
    client.post(f"/api/attempts/{att['attempt_id']}/submit", json={"answers": answers}, headers=student["headers"])
    db.expire_all()
    assert db.query(models.StudentAttempt).get(att["attempt_id"]).total_score <= 0.5
    stub_llm.grade_content_score = 3
    assert client.post(f"/api/attempts/{att['attempt_id']}/grade", json={}, headers=student["headers"]).status_code == 200
    db.expire_all()
    assert db.query(models.StudentAttempt).get(att["attempt_id"]).total_score <= 0.5


# ---------------------------------------------------------------- 2. MCQ matching

@pytest.mark.parametrize("response", ["B", "b", "B)", "b)", "(B)", "B) 4", "B. 4", " b ", "4"])
def test_mcq_responses_that_mean_option_b(response):
    assert mcq.is_correct("B", response, OPTS)


@pytest.mark.parametrize("stored", ["B", "b", "B)", "(B)", "B) 4", "4"])
def test_mcq_stored_answer_forms_all_normalise(stored):
    assert mcq.to_letter(stored, OPTS) == "B"
    assert mcq.normalize_answer(stored, OPTS) == "B"


@pytest.mark.parametrize("response", ["Banana", "Bananas", "Bn", "", "E", "A", "C) Banana", "5"])
def test_mcq_wrong_or_lookalike_responses(response):
    assert not mcq.is_correct("B", response, OPTS)


def test_banana_does_not_match_b_even_when_option_texts_differ():
    assert not mcq.is_correct("B", "Banana", ["A) Apple", "B) 4", "C) Cherry", "D) Date"])


def test_mcq_matching_through_the_api(client, teacher, student, student2, make_exam, db):
    exam_id = make_exam(teacher)
    exam = db.query(models.Exam).get(exam_id)
    exam.questions_data = [{"type": "mcq", "question": "2+2?", "options": OPTS, "answer": "B) 4"}]
    exam.practice_mode = True
    db.commit()
    for response, expected in [("b", True), ("(B)", True), ("4", True), ("Banana", False)]:
        att = _start(client, student, exam_id)
        client.post(f"/api/attempts/{att['attempt_id']}/submit", json={"answers": [{"question_id": att["questions"][0]["id"], "response": response}]},
                    headers=student["headers"])
        db.expire_all()
        row = db.query(models.StudentAnswer).filter_by(attempt_id=att["attempt_id"]).one()
        assert row.is_correct is expected, response


def test_generated_mcq_answers_are_stored_as_letters(client, teacher, pdf_bytes, stub_llm):
    stub_llm.mcq_answer = "A) one"
    up = client.post("/api/upload", headers=teacher["headers"], files={"files": ("a.pdf", pdf_bytes, "application/pdf")}).json()
    r = client.post("/api/generate", headers=teacher["headers"],
                    json={"session_id": up["session_id"], "sections": [{"type": "mcq", "count": 2, "marks": 1}]})
    assert r.status_code == 200, r.text
    assert {q["answer"] for q in r.json()["questions"]} == {"A"}
    assert any("single capital letter" in p for p in stub_llm.prompts)


# ---------------------------------------------------------------- 3. answer leak / one attempt

def _submit(client, who, att, mcq_response="B"):
    answers = [{"question_id": _mcq_qid(att), "response": mcq_response}, {"question_id": _short_qid(att), "response": "mass attracts"}]
    return client.post(f"/api/attempts/{att['attempt_id']}/submit", json={"answers": answers}, headers=who["headers"])


def test_correct_answer_not_revealed_before_grading(client, teacher, student, make_exam):
    exam_id = make_exam(teacher)
    att = _start(client, student, exam_id)
    assert _submit(client, student, att, "B").status_code == 200  # wrong on purpose
    before = client.get(f"/api/attempts/{att['attempt_id']}", headers=student["headers"])
    assert before.status_code == 200
    body = before.text
    assert "Correct answer" not in body and "Mass attracts mass" not in body
    mcq_answer = next(a for a in before.json()["answers"] if a["question_type"] == "mcq")
    assert mcq_answer["is_correct"] is None and mcq_answer["ai_feedback"] is None
    graded = client.post(f"/api/attempts/{att['attempt_id']}/grade", json={}, headers=student["headers"])
    assert graded.status_code == 200
    mcq_after = next(a for a in graded.json()["answers"] if a["question_type"] == "mcq")
    assert mcq_after["is_correct"] is False and "Correct answer: A" in mcq_after["ai_feedback"]["feedback"]


def test_legacy_stored_feedback_cannot_leak(client, teacher, student, make_exam, db):
    exam_id = make_exam(teacher)
    att = _start(client, student, exam_id)
    _submit(client, student, att, "B")
    row = db.query(models.StudentAnswer).filter_by(attempt_id=att["attempt_id"], is_correct=False).first()
    row.ai_feedback = {"feedback": "Incorrect. Correct answer: A.", "missing": "The correct option."}  # what old code stored
    db.commit()
    assert "Correct answer" not in client.get(f"/api/attempts/{att['attempt_id']}", headers=student["headers"]).text


def test_one_attempt_per_student_unless_practice_mode(client, teacher, teacher2, student, student2, make_exam):
    exam_id = make_exam(teacher)
    first = _start(client, student, exam_id)
    _submit(client, student, first)
    again = client.post("/api/attempts/start", json={"exam_id": exam_id, "share_code": code_for(exam_id)}, headers=student["headers"])
    assert again.status_code == 409
    assert _start(client, student2, exam_id)["attempt_id"]  # another student is unaffected
    # only the owner can switch practice mode
    assert client.put(f"/api/exams/{exam_id}/practice-mode", json={"practice_mode": True}, headers=teacher2["headers"]).status_code == 404
    assert client.put(f"/api/exams/{exam_id}/practice-mode", json={"practice_mode": True}, headers=student["headers"]).status_code == 404
    assert client.put(f"/api/exams/{exam_id}/practice-mode", json={"practice_mode": True}, headers=teacher["headers"]).json()["practice_mode"] is True
    assert _start(client, student, exam_id)["attempt_id"] != first["attempt_id"]


def test_unfinished_attempt_is_resumed_and_owner_can_retake(client, teacher, student, make_exam):
    exam_id = make_exam(teacher)
    a1 = _start(client, student, exam_id)
    a2 = _start(client, student, exam_id)  # double-click / reopen: same attempt, not a second one
    assert a1["attempt_id"] == a2["attempt_id"]
    o1 = client.post("/api/attempts/start", json={"exam_id": exam_id}, headers=teacher["headers"]).json()
    client.post(f"/api/attempts/{o1['attempt_id']}/submit", json={"answers": [{"question_id": o1["questions"][0]["id"], "response": "A"}]}, headers=teacher["headers"])
    assert client.post("/api/attempts/start", json={"exam_id": exam_id}, headers=teacher["headers"]).status_code == 200


def test_practice_mode_defaults_off(client, teacher, make_exam):
    make_exam(teacher)
    exams = client.get("/api/exams", headers=teacher["headers"]).json()
    assert exams and all(e["practice_mode"] is False for e in exams)


# ---------------------------------------------------------------- 6. share codes

def test_start_needs_the_share_code(client, teacher, student, make_exam):
    exam_id = make_exam(teacher)
    h = student["headers"]
    assert client.post("/api/attempts/start", json={"exam_id": exam_id}, headers=h).status_code == 403
    assert client.post("/api/attempts/start", json={"exam_id": exam_id, "share_code": "wrong-code"}, headers=h).status_code == 403
    assert client.post("/api/attempts/start", json={"exam_id": exam_id, "share_code": ""}, headers=h).status_code == 403
    assert client.post("/api/attempts/start", json={"exam_id": 99999999, "share_code": "x"}, headers=h).status_code == 403
    assert client.post("/api/attempts/start", json={"exam_id": exam_id, "share_code": code_for(exam_id)}, headers=h).status_code == 200


def test_owner_needs_no_code_and_codes_are_private_and_unique(client, teacher, teacher2, student, make_exam):
    e1, e2 = make_exam(teacher), make_exam(teacher)
    assert client.post("/api/attempts/start", json={"exam_id": e1}, headers=teacher["headers"]).status_code == 200
    # another teacher is not the owner, so needs the code too
    assert client.post("/api/attempts/start", json={"exam_id": e1}, headers=teacher2["headers"]).status_code == 403
    c1, c2 = code_for(e1), code_for(e2)
    assert c1 != c2 and len(c1) >= 10
    mine = {e["id"]: e["share_code"] for e in client.get("/api/exams", headers=teacher["headers"]).json()}
    assert mine[e1] == c1
    assert c1 not in client.get("/api/exams", headers=teacher2["headers"]).text
    assert c1 not in client.get("/api/exams", headers=student["headers"]).text


def test_generated_exams_get_a_share_code(client, teacher, pdf_bytes):
    up = client.post("/api/upload", headers=teacher["headers"], files={"files": ("a.pdf", pdf_bytes, "application/pdf")}).json()
    r = client.post("/api/generate", headers=teacher["headers"],
                    json={"session_id": up["session_id"], "sections": [{"type": "mcq", "count": 2, "marks": 1}]}).json()
    assert code_for(r["exam_id"])


# ---------------------------------------------------------------- 7. delete with attempts

def test_exam_with_attempts_cannot_be_deleted_and_message_is_clear(client, teacher, student, make_exam, db):
    exam_id = make_exam(teacher)
    _start(client, student, exam_id)
    r = client.delete(f"/api/exams/{exam_id}", headers=teacher["headers"])
    assert r.status_code == 409
    assert "attempted" in r.json()["detail"] and "results" in r.json()["detail"]
    assert db.query(models.Exam).filter_by(id=exam_id).first() is not None


# ---------------------------------------------------------------- 5. DB save failure

def test_generate_returns_error_when_exam_cannot_be_saved(client, teacher, pdf_bytes, monkeypatch):
    up = client.post("/api/upload", headers=teacher["headers"], files={"files": ("a.pdf", pdf_bytes, "application/pdf")}).json()
    from sqlalchemy.orm import Session

    def boom(self):
        raise RuntimeError("disk full /var/lib/secret")
    monkeypatch.setattr(Session, "commit", boom)
    r = client.post("/api/generate", headers=teacher["headers"],
                    json={"session_id": up["session_id"], "sections": [{"type": "mcq", "count": 2, "marks": 1}]})
    assert r.status_code == 500
    assert "exam_id" not in r.text and "secret" not in r.text


# ---------------------------------------------------------------- schema upgrade on an old database

def test_upgrade_adds_columns_and_backfills_existing_rows(tmp_path):
    from db.schema_upgrade import upgrade_schema
    eng = create_engine(f"sqlite:///{tmp_path}/old.db")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR)"))
        c.execute(text("CREATE TABLE exams (id INTEGER PRIMARY KEY, user_id INTEGER, title VARCHAR)"))
        c.execute(text("CREATE TABLE student_attempts (id INTEGER PRIMARY KEY, exam_id INTEGER, student_id VARCHAR, status VARCHAR)"))
        c.execute(text("CREATE TABLE student_answers (id INTEGER PRIMARY KEY, attempt_id INTEGER, question_id INTEGER)"))
        for i in range(1, 4):
            c.execute(text("INSERT INTO exams (id, user_id, title) VALUES (:i, 1, 'old')"), {"i": i})
        c.execute(text("INSERT INTO student_attempts (id, exam_id, student_id, status) VALUES (1, 1, 'a@b.c', 'graded')"))
    upgrade_schema(eng)
    upgrade_schema(eng)  # idempotent
    with eng.connect() as c:
        rows = c.execute(text("SELECT share_code, practice_mode FROM exams")).fetchall()
        assert len({r[0] for r in rows}) == 3 and all(r[0] for r in rows)
        assert all(not r[1] for r in rows)  # existing exams stay one-attempt
        assert c.execute(text("SELECT grade_count FROM student_attempts")).scalar() == 0
