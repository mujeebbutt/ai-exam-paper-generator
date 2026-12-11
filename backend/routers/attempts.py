from fastapi import APIRouter, HTTPException, Depends, BackgroundTasks
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from sqlalchemy import func
from db.database import get_db
from db import models
from models.schemas import (
    AttemptStartRequest, AttemptStartResponse, AttemptQuestionOut,
    AttemptSubmitRequest, AttemptSubmitResponse,
    AttemptGradeRequest, AttemptDetail, StudentAnswerOut,
    AttemptSummary, WeakTopicsResponse,
    IntegrityEventCreate, IntegrityEventOut, AttemptIntegritySummary,
)
from services.attempt_service import AttemptService
from services.grading_service import GradingService
from services.topic_analytics_service import TopicAnalyticsService
from services.integrity_service import IntegrityService
from services.analytics_service import AnalyticsService
from routers.auth import get_current_user
from utils import mcq
from datetime import datetime
import asyncio
import logging
import threading
import secrets

GRADING_CONCURRENCY = 3  # max simultaneous Gemini grading calls per attempt

router = APIRouter()
grading_service = GradingService()

# Total AI grading runs per attempt: the first one plus up to 3 re-grades by the exam owner.
MAX_GRADINGS_PER_ATTEMPT = 4
_grading_in_flight: set = set()   # attempt ids being graded right now (single uvicorn worker)
_grading_lock = threading.Lock()


def _owns_exam(user: models.User, exam: models.Exam) -> bool:
    return exam is not None and exam.user_id is not None and exam.user_id == user.id


def _share_code_matches(exam: models.Exam, code) -> bool:
    return bool(exam.share_code) and bool(code) and secrets.compare_digest(str(code), exam.share_code)


def _is_attempt_student(user: models.User, attempt: models.StudentAttempt) -> bool:
    return (attempt.student_id or "").lower() == (user.email or "").lower()


def _get_attempt_or_404(db: Session, attempt_id: int, user: models.User, *, student_only: bool = False):
    """Loads an attempt the caller may see: the student who took it or (unless student_only) the
    owner of its exam. Anyone else gets the same 404 as a missing attempt."""
    attempt = db.query(models.StudentAttempt).filter(models.StudentAttempt.id == attempt_id).first()
    if attempt is not None:
        if _is_attempt_student(user, attempt) or (not student_only and _owns_exam(user, attempt.exam)):
            return attempt
    raise HTTPException(status_code=404, detail="Attempt not found.")


def _attempt_detail(attempt: models.StudentAttempt) -> AttemptDetail:
    exam = attempt.exam
    return AttemptDetail(
        id=attempt.id,
        exam_id=attempt.exam_id,
        exam_title=exam.title if exam else None,
        student_id=attempt.student_id,
        status=attempt.status,
        started_at=attempt.started_at,
        submitted_at=attempt.submitted_at,
        total_score=attempt.total_score,
        max_score=attempt.max_score,
        answers=[_build_answer_out(a, a.question, exam, attempt.status) for a in attempt.answers],
    )


def _cap_score(total: float, max_score) -> float:
    """A score can never be negative or above the attempt's max_score."""
    total = max(0.0, float(total or 0))
    return min(total, float(max_score)) if max_score is not None else total


def _check_mcq_correct(question: models.Question, response: str) -> bool:
    """Compares option letters, not raw strings (see utils/mcq.py): "b", "B)", "(B)", "B) 4" and
    the full option text all mean option B, while "Banana" does not."""
    return mcq.is_correct(question.answer, response, question.options)


def _build_answer_out(answer: models.StudentAnswer, question: models.Question, exam: models.Exam,
                       attempt_status: str) -> StudentAnswerOut:
    # The answer key (ideal_answer, and the "correct answer" in MCQ feedback) is only ever
    # included once the attempt is fully graded. Guarded here (not just in the frontend) since
    # this is the one function every attempts endpoint funnels through to build a response.
    is_graded = attempt_status == "graded"
    q_type = (question.type or "").lower()
    ideal_answer = question.answer if (is_graded and q_type in ("short", "long")) else None

    is_correct, ai_score, ai_feedback = answer.is_correct, answer.ai_score, answer.ai_feedback
    if q_type == "mcq":
        if not is_graded:
            # Not graded yet: say nothing about right/wrong, so a half-finished flow (or a retake
            # in practice mode) can't be used to probe for the correct option.
            is_correct, ai_score, ai_feedback = None, None, None
        else:
            # Rebuilt from the question rather than read from storage: older rows saved the
            # correct answer inside the stored feedback text.
            letter = mcq.to_letter(question.answer, question.options)
            shown = letter or (question.answer or "").strip()
            ai_feedback = {
                "feedback": "Correct." if answer.is_correct else f"Incorrect. Correct answer: {shown}.",
                "missing": "" if answer.is_correct else "The correct option.",
            }

    return StudentAnswerOut(
        id=answer.id,
        question_id=question.id,
        question_text=question.text,
        question_type=question.type,
        marks=AttemptService.marks_for_question(exam, question),
        student_response=answer.student_response,
        is_correct=is_correct,
        ai_score=ai_score,
        ai_feedback=ai_feedback,
        strictness_used=answer.strictness_used,
        grammar_check_enabled=answer.grammar_check_enabled,
        ideal_answer=ideal_answer,
    )


@router.post("/attempts/start", response_model=AttemptStartResponse)
def start_attempt(request: AttemptStartRequest, db: Session = Depends(get_db),
                  current_user: models.User = Depends(get_current_user)):
    exam = db.query(models.Exam).filter(models.Exam.id == request.exam_id).first()
    # Exam ids are sequential, so the id alone proves nothing: everyone but the owner must also
    # present the exam's random share code. A missing exam gets the same 403 as a wrong code, so
    # ids can't be probed.
    if not exam or not (_owns_exam(current_user, exam) or _share_code_matches(exam, request.share_code)):
        raise HTTPException(status_code=403, detail="This exam link is invalid or incomplete. Ask your teacher for a new student link.")

    if not exam.questions_data:
        raise HTTPException(status_code=400, detail="This exam has no questions to attempt.")

    # One attempt per student per exam, unless the owner turned on practice mode. The owner
    # taking their own exam is always practice. An attempt that was started but never submitted
    # is resumed rather than counted (and covers a double-clicked "Begin Exam").
    previous = (db.query(models.StudentAttempt)
                .filter(models.StudentAttempt.exam_id == exam.id,
                        func.lower(models.StudentAttempt.student_id) == (current_user.email or "").lower())
                .order_by(models.StudentAttempt.id.desc()).all())
    unfinished = next((a for a in previous if a.status == "in_progress"), None)
    if not unfinished and previous and not exam.practice_mode and not _owns_exam(current_user, exam):
        raise HTTPException(status_code=409, detail="You have already taken this exam. Only one attempt is allowed.")

    try:
        questions = AttemptService.get_or_create_exam_questions(db, exam)

        if unfinished:
            attempt = unfinished
        else:
            attempt = models.StudentAttempt(
                exam_id=exam.id,
                # Always the logged-in user — never taken from the request.
                student_id=current_user.email,
                status="in_progress",
                max_score=exam.total_marks,
            )
            db.add(attempt)
        db.commit()
        db.refresh(attempt)

        out_questions = [
            AttemptQuestionOut(
                id=q.id,
                type=q.type,
                question=q.text,
                options=q.options,
                marks=AttemptService.marks_for_question(exam, q),
                bloom_level=q.bloom_level,
            )
            for q in questions
        ]

        return AttemptStartResponse(
            attempt_id=attempt.id,
            exam_id=exam.id,
            exam_title=exam.title or "Examination",
            subject=exam.subject,
            time_limit=exam.time_limit,
            total_marks=exam.total_marks,
            questions=out_questions,
        )
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logging.error(f"Failed to start attempt: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not start the attempt. Please try again.")


@router.post("/attempts/{attempt_id}/submit", response_model=AttemptSubmitResponse)
def submit_attempt(attempt_id: int, request: AttemptSubmitRequest, db: Session = Depends(get_db),
                   current_user: models.User = Depends(get_current_user)):
    attempt = _get_attempt_or_404(db, attempt_id, current_user, student_only=True)
    if attempt.status != "in_progress":
        raise HTTPException(status_code=409, detail=f"This attempt is already '{attempt.status}' and cannot be resubmitted.")

    if not request.answers:
        raise HTTPException(status_code=400, detail="No answers submitted.")

    try:
        exam = attempt.exam
        now = datetime.utcnow()

        # Claim the attempt atomically: the UPDATE only matches while it is still in_progress, so
        # when several submits race, exactly one sees rowcount == 1 and the rest get a 409. The
        # answers below are written in the same transaction, so a failure rolls the claim back.
        claimed = (
            db.query(models.StudentAttempt)
            .filter(models.StudentAttempt.id == attempt.id, models.StudentAttempt.status == "in_progress")
            .update({"status": "submitted", "submitted_at": now}, synchronize_session=False)
        )
        if claimed != 1:
            db.rollback()
            raise HTTPException(status_code=409, detail="This attempt has already been submitted.")

        questions_by_id = {
            q.id: q for q in db.query(models.Question).filter(models.Question.exam_id == exam.id).all()
        }
        mcq_graded = 0
        pending_ai = 0
        mcq_score_total = 0.0

        # If a question appears more than once, only the LAST answer for it counts.
        last_answer = {}
        for ans in request.answers:
            last_answer[ans.question_id] = ans

        for ans in last_answer.values():
            question = questions_by_id.get(ans.question_id)
            if question is None:
                continue  # not part of this exam

            student_answer = models.StudentAnswer(
                attempt_id=attempt.id,
                question_id=question.id,
                student_response=ans.response,
                time_spent_seconds=ans.time_spent_seconds,
            )

            if question.type.lower() == "mcq":
                is_correct = _check_mcq_correct(question, ans.response)
                marks = AttemptService.marks_for_question(exam, question)
                student_answer.is_correct = is_correct
                student_answer.ai_score = float(marks) if is_correct else 0.0
                # Deliberately no "correct answer" text stored here — see _build_answer_out.
                student_answer.ai_feedback = {
                    "feedback": "Correct." if is_correct else "Incorrect.",
                    "missing": "" if is_correct else "The correct option.",
                }
                mcq_graded += 1
                mcq_score_total += student_answer.ai_score
            else:
                pending_ai += 1

            db.add(student_answer)

        attempt.status = "submitted"
        attempt.submitted_at = now
        attempt.total_score = _cap_score(mcq_score_total, attempt.max_score)  # subjective scores added once /grade runs

        seconds_taken = (now - attempt.started_at).total_seconds()
        attempt.flagged_fast_submission = AttemptService.is_fast_submission(
            exam, len(last_answer), seconds_taken
        )

        db.commit()

        return AttemptSubmitResponse(
            attempt_id=attempt.id,
            status=attempt.status,
            mcq_graded=mcq_graded,
            pending_ai_grading=pending_ai,
        )
    except HTTPException:
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="This attempt has already been submitted.")
    except Exception as e:
        db.rollback()
        logging.error(f"Failed to submit attempt {attempt_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not submit the attempt. Please try again.")


@router.post("/attempts/{attempt_id}/grade", response_model=AttemptDetail)
async def grade_attempt(attempt_id: int, request: AttemptGradeRequest, background_tasks: BackgroundTasks,
                        db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    attempt = _get_attempt_or_404(db, attempt_id, current_user)
    is_owner = _owns_exam(current_user, attempt.exam)

    if attempt.status not in ("submitted", "graded"):
        raise HTTPException(status_code=400, detail="This attempt must be submitted before it can be graded.")

    strictness = (request.strictness or "medium").lower()
    if strictness not in ("easy", "medium", "hard"):
        raise HTTPException(status_code=400, detail="strictness must be one of: easy, medium, hard.")

    # Grading costs real money, so it runs once. A student asking again just gets the stored
    # result back; only the exam owner can trigger a re-grade, and only a few times.
    if attempt.status == "graded" and not is_owner:
        return _attempt_detail(attempt)
    seen_count = attempt.grade_count or 0
    if seen_count >= MAX_GRADINGS_PER_ATTEMPT:
        raise HTTPException(status_code=429, detail="This attempt has reached its limit of AI gradings.")

    with _grading_lock:
        if attempt.id in _grading_in_flight:
            raise HTTPException(status_code=409, detail="This attempt is already being graded.")
        _grading_in_flight.add(attempt.id)
    try:
        # Count this run up front, guarded on the value we saw, so two racing requests can't
        # both start a grading.
        claimed = (
            db.query(models.StudentAttempt)
            .filter(models.StudentAttempt.id == attempt.id, models.StudentAttempt.grade_count == seen_count)
            .update({"grade_count": seen_count + 1}, synchronize_session=False)
        )
        db.commit()
        if claimed != 1:
            raise HTTPException(status_code=409, detail="This attempt is already being graded.")
        db.refresh(attempt)

        exam = attempt.exam
        subjective_answers = [
            a for a in attempt.answers
            if a.question.type.lower() in ("short", "long")
        ]

        # Grade at most GRADING_CONCURRENCY answers at a time. Only the Gemini calls run
        # concurrently; every DB write happens afterwards, in this task, on this session.
        semaphore = asyncio.Semaphore(GRADING_CONCURRENCY)

        async def _grade_one(answer):
            question = answer.question
            max_score = AttemptService.marks_for_question(exam, question)
            async with semaphore:
                # grade_answer() itself never raises, but wrap anyway so a truly unexpected
                # failure still can't take down the whole batch.
                try:
                    return await grading_service.grade_answer(
                        question=question.text,
                        model_answer=question.answer,
                        student_response=answer.student_response,
                        max_score=max_score,
                        strictness=strictness,
                        grammar_check=request.grammar_check,
                        marking_scheme=question.marking_scheme,
                    )
                except Exception as e:
                    logging.error(f"Unexpected grading failure for question {question.id}: {e}", exc_info=True)
                    return {
                        "score": None, "max_score": max_score, "feedback": None, "missing": None,
                        "grammar_notes": None, "needs_manual_review": True,
                        "error": "Automatic grading failed for this answer; it needs manual review.",
                    }

        results = await asyncio.gather(*(_grade_one(a) for a in subjective_answers))

        for answer, result in zip(subjective_answers, results):
            answer.ai_score = result.get("score")
            answer.ai_feedback = {
                "feedback": result.get("feedback"),
                "missing": result.get("missing"),
                "rubric_criteria": result.get("rubric_criteria"),
                "content_score": result.get("content_score"),
                "grammar_deduction": result.get("grammar_deduction"),
                "grammar_notes": result.get("grammar_notes"),
                "needs_manual_review": result.get("needs_manual_review", False),
                "error": result.get("error"),
            }
            answer.strictness_used = strictness
            answer.grammar_check_enabled = request.grammar_check
            db.add(answer)

        # Recompute total from every scored answer (MCQ + now-graded subjective).
        # Answers still needing manual review (ai_score is None) are excluded from
        # the running total rather than counted as zero.
        db.flush()
        all_answers = attempt.answers
        attempt.total_score = _cap_score(sum(a.ai_score for a in all_answers if a.ai_score is not None), attempt.max_score)
        attempt.status = "graded"
        db.commit()
        db.refresh(attempt)
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logging.error(f"Failed to grade attempt {attempt_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not grade the attempt. Please try again.")
    finally:
        with _grading_lock:
            _grading_in_flight.discard(attempt.id)

    background_tasks.add_task(AnalyticsService.send_event, request.ga_client_id,
                               "grading_completed", {"exam_id": attempt.exam_id})

    return _attempt_detail(attempt)


@router.get("/attempts/{attempt_id}", response_model=AttemptDetail)
def get_attempt(attempt_id: int, db: Session = Depends(get_db),
                current_user: models.User = Depends(get_current_user)):
    return _attempt_detail(_get_attempt_or_404(db, attempt_id, current_user))


def _student_view_scope(db: Session, student_id: str, user: models.User):
    """Which exams' attempts the caller may see for `student_id`: all of them for the student
    themself, otherwise only attempts on exams the caller owns (403 if there are none)."""
    if (student_id or "").lower() == (user.email or "").lower():
        return None
    owned = db.query(models.StudentAttempt.id).join(models.Exam, models.StudentAttempt.exam_id == models.Exam.id).filter(
        models.StudentAttempt.student_id == student_id, models.Exam.user_id == user.id).first()
    if owned is None:
        raise HTTPException(status_code=403, detail="You do not have access to this student's records.")
    return user.id


@router.get("/students/{student_id}/attempts", response_model=list[AttemptSummary])
def get_student_attempts(student_id: str, db: Session = Depends(get_db),
                         current_user: models.User = Depends(get_current_user)):
    owner_scope = _student_view_scope(db, student_id, current_user)
    query = db.query(models.StudentAttempt).filter(models.StudentAttempt.student_id == student_id)
    if owner_scope is not None:
        query = query.join(models.Exam, models.StudentAttempt.exam_id == models.Exam.id).filter(models.Exam.user_id == owner_scope)
    attempts = query.order_by(models.StudentAttempt.started_at.desc()).all()
    return [
        AttemptSummary(
            id=a.id,
            exam_id=a.exam_id,
            exam_title=a.exam.title if a.exam else None,
            subject=a.exam.subject if a.exam else None,
            status=a.status,
            total_score=a.total_score,
            max_score=a.max_score,
            started_at=a.started_at,
            submitted_at=a.submitted_at,
        )
        for a in attempts
    ]


@router.get("/students/{student_id}/weak-topics", response_model=WeakTopicsResponse)
def get_weak_topics(student_id: str, threshold: float = 60.0, min_samples: int = 2, db: Session = Depends(get_db),
                    current_user: models.User = Depends(get_current_user)):
    if not (0 <= threshold <= 100):
        raise HTTPException(status_code=400, detail="threshold must be between 0 and 100.")
    owner_scope = _student_view_scope(db, student_id, current_user)
    topics = TopicAnalyticsService.get_weak_topics(db, student_id, threshold=threshold, min_samples=min_samples,
                                                   exam_owner_id=owner_scope)
    return WeakTopicsResponse(student_id=student_id, threshold=threshold, topics=topics)


# --- Phase 4: Anti-Cheat & Integrity Logging ---

@router.post("/attempts/{attempt_id}/integrity-events", response_model=IntegrityEventOut)
def log_integrity_event(attempt_id: int, request: IntegrityEventCreate, db: Session = Depends(get_db),
                        current_user: models.User = Depends(get_current_user)):
    attempt = _get_attempt_or_404(db, attempt_id, current_user, student_only=True)
    if request.event_type not in ("tab_switch", "focus_loss"):
        raise HTTPException(status_code=400, detail="event_type must be 'tab_switch' or 'focus_loss'.")

    # Deliberately not gated on attempt.status: a tab-switch in the last moments before the
    # submit response comes back is still a real signal worth keeping.
    event = models.IntegrityEvent(attempt_id=attempt.id, event_type=request.event_type)
    db.add(event)
    db.commit()
    db.refresh(event)
    return event


@router.get("/exams/{exam_id}/attempts/integrity", response_model=list[AttemptIntegritySummary])
def get_exam_integrity(exam_id: int, db: Session = Depends(get_db),
                       current_user: models.User = Depends(get_current_user)):
    """
    Exam owner only: every attempt on this exam with its integrity signals (tab-switch/
    focus-loss counts, fast-submission flag, per-question time outliers). Purely informational.
    """
    exam = db.query(models.Exam).filter(models.Exam.id == exam_id, models.Exam.user_id == current_user.id).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found.")

    attempts = (
        db.query(models.StudentAttempt)
        .filter(models.StudentAttempt.exam_id == exam_id)
        .order_by(models.StudentAttempt.started_at.desc())
        .all()
    )
    return [AttemptIntegritySummary(**IntegrityService.build_attempt_summary(db, a)) for a in attempts]
