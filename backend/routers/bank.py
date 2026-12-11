from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from db.database import get_db
from db import models
from models import schemas
from typing import List
import logging
from routers.auth import get_current_user


router = APIRouter()

EXAM_HAS_ATTEMPTS_MSG = "This exam can't be deleted because students have already attempted it. Deleting it would erase their results."


@router.get("/questions", response_model=List[schemas.Question])
def get_questions(skip: int = 0, limit: int = 100, db: Session = Depends(get_db),
                  current_user: models.User = Depends(get_current_user)):
    # Only the caller's own questions: rows carry answer keys, so they are never listed globally.
    limit = max(1, min(limit, 200))
    return (db.query(models.Question)
            .filter(models.Question.user_id == current_user.id)
            .order_by(models.Question.id.desc())
            .offset(max(0, skip)).limit(limit).all())


@router.post("/questions", response_model=schemas.Question)
def create_question(question: schemas.QuestionCreate, db: Session = Depends(get_db),
                    current_user: models.User = Depends(get_current_user)):
    db_question = models.Question(**question.model_dump(), user_id=current_user.id)
    db.add(db_question)
    db.commit()
    db.refresh(db_question)
    return db_question


@router.get("/exams", response_model=List[schemas.Exam])
def get_exams(
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    # "The Library": only the caller's own generated papers.
    limit = max(1, min(limit, 200))
    return (db.query(models.Exam)
            .filter(models.Exam.user_id == current_user.id)
            .order_by(models.Exam.id.desc())
            .offset(max(0, skip)).limit(limit).all())


@router.delete("/exams/{exam_ref}")
def delete_exam(exam_ref: str, db: Session = Depends(get_db),
                current_user: models.User = Depends(get_current_user)):
    """Deletes one exam the caller owns, matched EXACTLY by numeric id or by full session_id.
    (The Library sends the numeric id; the session_id form is kept for older callers.)"""
    ref = exam_ref.strip()
    query = db.query(models.Exam).filter(models.Exam.user_id == current_user.id)
    if ref.isdigit():
        exam = query.filter(models.Exam.id == int(ref)).first()
    else:
        exam = query.filter(models.Exam.session_id == ref).order_by(models.Exam.id.desc()).first()

    # Same answer whether it doesn't exist or belongs to someone else.
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found.")

    exam_id = exam.id
    # Checked explicitly (not left to the database's foreign key) so SQLite and Postgres behave the same.
    if db.query(models.StudentAttempt.id).filter(models.StudentAttempt.exam_id == exam_id).first():
        raise HTTPException(status_code=409, detail=EXAM_HAS_ATTEMPTS_MSG)
    try:
        db.delete(exam)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail=EXAM_HAS_ATTEMPTS_MSG)
    logging.info(f"Exam {exam_id} deleted by user {current_user.id}.")
    return {"message": "Exam deleted"}


@router.put("/exams/{exam_id}/practice-mode", response_model=schemas.PracticeModeOut)
def set_practice_mode(exam_id: int, body: schemas.PracticeModeIn, db: Session = Depends(get_db),
                      current_user: models.User = Depends(get_current_user)):
    """Owner switch: off (default) = each student gets one attempt; on = unlimited attempts."""
    exam = db.query(models.Exam).filter(models.Exam.id == exam_id, models.Exam.user_id == current_user.id).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found.")
    exam.practice_mode = body.practice_mode
    db.commit()
    return schemas.PracticeModeOut(exam_id=exam.id, practice_mode=exam.practice_mode)
