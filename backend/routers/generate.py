from fastapi import APIRouter, HTTPException, Depends, BackgroundTasks
from routers.auth import get_current_user
from routers.upload import session_owner_id
from services import security
from models.schemas import GenerateRequest, SectionConfig, BrandingInfo, StudentInfo
from services.vector_store import VectorStore
from services.llm_service import LLMService, QUESTIONS_SCHEMA
from services.ocr_service import OCRService
from services.validator import Validator
from services.deduplicator import Deduplicator
from services.bloom_classifier import BloomClassifier
from services.analytics_service import AnalyticsService
from utils.prompt_templates import PromptTemplates
from utils import mcq
from db.database import get_db
from db import models
from sqlalchemy.orm import Session
from typing import List, Optional
import json
import logging
import asyncio
from datetime import datetime, timezone
import time

router = APIRouter()
vector_store = VectorStore()
llm_service = LLMService()

GENERIC_GENERATION_ERROR = "Something went wrong while generating the exam. Please try again."


def _check_session_access(session_id: str, user: models.User, db: Session):
    """An upload session may only be generated from by the user who uploaded it (or who already
    generated an exam from it). Same 403 whether the session exists or not."""
    owner = session_owner_id(session_id)
    if owner == user.id:
        return
    if owner is None and db.query(models.Exam.id).filter(
            models.Exam.session_id == session_id, models.Exam.user_id == user.id).first():
        return
    raise HTTPException(status_code=403, detail="You do not have access to these uploaded files.")


def _generations_today_in_db(db: Session, user_id: int) -> int:
    midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    return db.query(models.Exam.id).filter(models.Exam.user_id == user_id, models.Exam.created_at >= midnight).count()

def _tlog(t0, step):  # TIMING-TEMP
    logging.warning(f"TIMING-TEMP generate | {step:<28} | +{time.perf_counter() - t0:7.2f}s since request start")  # TIMING-TEMP

@router.post("/generate")
async def generate_exam(request: GenerateRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db),
                         current_user: models.User = Depends(get_current_user)):
    """
    Single-phase AI generation with dynamic sections and strict counts.
    Logged-in users only; one generation at a time per user, plus a cooldown and a daily quota.
    """
    _check_session_access(request.session_id, current_user, db)
    security.begin_generation(current_user.id)
    image_sink = []
    try:
        return await _run_generation(request, background_tasks, db, current_user, image_sink)
    finally:
        OCRService.close_images(image_sink)
        security.release_generation(current_user.id)


async def _run_generation(request: GenerateRequest, background_tasks: BackgroundTasks, db: Session,
                           current_user: models.User, image_sink: list):
    _t0 = time.perf_counter()  # TIMING-TEMP
    _tlog(_t0, "request_received(deps resolved)")  # TIMING-TEMP
    # ── 1. Calculate total questions needed ───────────────────────────────────
    total_questions = sum(sec.count for sec in request.sections)
    if total_questions == 0:
        raise HTTPException(status_code=400, detail="No questions requested.")

    # ── 2. Caching System: Check if exact same request was already generated ──
    # Skipped for regenerate requests (force_regenerate=True) — those exist specifically to
    # produce a NEW set of questions on the same session, so handing back the cached exam
    # unchanged would defeat the point.
    if not request.force_regenerate:
        existing_exam = (db.query(models.Exam)
                         .filter(models.Exam.session_id == request.session_id, models.Exam.user_id == current_user.id)
                         .order_by(models.Exam.id.desc()).first())
        if existing_exam and existing_exam.questions_data:
            try:
                cached_sections = existing_exam.sections or []
                req_sections = [s.dict() for s in request.sections]
                if str(cached_sections) == str(req_sections):
                    logging.info("CACHE HIT: Returning previously generated exam for this session.")
                    logging.warning(f"TIMING-TEMP cache | HIT -> returning cached exam_id={existing_exam.id} session={request.session_id} (NO OCR, NO LLM)")  # TIMING-TEMP
                    background_tasks.add_task(AnalyticsService.send_event, request.ga_client_id,
                                               "exam_generated", {"exam_id": existing_exam.id})
                    return {
                        "session_id": existing_exam.session_id,
                        "subject": existing_exam.subject,
                        "question_count": len(existing_exam.questions_data),
                        "questions": existing_exam.questions_data,
                        "exam_id": existing_exam.id,
                        "cached": True
                    }
            except Exception:
                pass

    # ── 2b. Daily quota — only real (paid) generations count, cache hits above don't ──
    if max(security.generations_used_today(current_user.id),
           _generations_today_in_db(db, current_user.id)) >= security.generation_daily_limit():
        raise HTTPException(status_code=429, detail="Daily generation limit reached. Please try again tomorrow.")
    security.count_generation(current_user.id)

    _tlog(_t0, "cache_check_done")  # TIMING-TEMP
    logging.warning(f"TIMING-TEMP cache | MISS (force_regenerate={request.force_regenerate}) session={request.session_id}")  # TIMING-TEMP
    # ── 3. Extract text & images ──────────────────────────────────────────────
    # PDF/image parsing is blocking CPU/disk work: run it in a worker thread, not on the event loop.
    full_text, images = await asyncio.to_thread(OCRService.process_session_files, request.session_id)
    image_sink.extend(images)  # closed by the caller when the request ends
    _tlog(_t0, f"ocr_done chars={len(full_text)} imgs={len(images)}")  # TIMING-TEMP

    if not full_text and not images:
        raise HTTPException(status_code=400, detail="The file is empty or cannot be read.")

    import os as _os  # TIMING-TEMP
    _embed_always = _os.environ.get("EMBED_ALWAYS") == "1"  # TIMING-TEMP
    if _embed_always and full_text:  # TIMING-TEMP
        await asyncio.to_thread(vector_store.store_document, request.session_id, full_text)  # TIMING-TEMP
    _tlog(_t0, "vector_store_store_done")  # TIMING-TEMP

    # ── 4. Build context ──────────────────────────────────────────────────────
    context_text = ""
    if full_text:
        if len(full_text) < 50000:
            context_text = full_text
            logging.info("Using full text for generation context")
        else:
            if not _embed_always:  # TIMING-TEMP
                await asyncio.to_thread(vector_store.store_document, request.session_id, full_text)
            query = f"Key concepts and topics for exam questions about {request.topic or 'the content'}"
            context_chunks = await asyncio.to_thread(vector_store.query, request.session_id, query, 15)
            context_text = "\n".join(context_chunks)
            logging.info("Using RAG context (15 chunks) for generation")
    _tlog(_t0, f"context_built ctx_chars={len(context_text)}")  # TIMING-TEMP
    try:  # TIMING-TEMP
        _sess_dir = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "uploads", request.session_id)  # TIMING-TEMP
        logging.warning(f"TIMING-TEMP ctx | session={request.session_id} files={sorted(_os.listdir(_sess_dir))}")  # TIMING-TEMP
    except Exception as _e:  # TIMING-TEMP
        logging.warning(f"TIMING-TEMP ctx | could not list session files: {_e}")  # TIMING-TEMP
    logging.warning(f"TIMING-TEMP ctx | first 400 chars sent to Gemini: {context_text[:400]!r}")  # TIMING-TEMP

    # ── 5. MOCK MODE ──────────────────────────────────────────────────────────
    if llm_service.mock_mode:
        logging.info("MOCK MODE: skipping AI generation")
        return await _mock_generation(request, context_text, db, current_user, background_tasks)

    try:
        # ── 6. Single-Phase Question Generation (ONE API CALL) ────────────────
        logging.info(f"Generating {total_questions} questions (1 API call limit)")
        
        structure_parts = []
        for s in request.sections:
            if s.count > 0:
                desc = s.description or s.type.upper()
                # Request +2 extra to buffer against validation drops
                buffer_count = s.count + 2 
                structure_parts.append(f"- {buffer_count} {desc} Questions (Generate exactly {buffer_count} of type '{s.type}')")
                
        structure_instruction = "\n".join(structure_parts)

        gen_prompt = PromptTemplates.build_generation_prompt(
            context=context_text or "See attached images",
            difficulty=request.difficulty,
            structure_instruction=structure_instruction,
            avoid_questions=request.avoid_questions,
        )

        _tlog(_t0, f"llm_call_START prompt_chars={len(gen_prompt)}")  # TIMING-TEMP
        response_json = await llm_service.generate_response(
            gen_prompt,
            PromptTemplates.SYSTEM_PROMPT,
            images=images if images else None,
            response_schema=QUESTIONS_SCHEMA,
        )
        _tlog(_t0, f"llm_call_END resp_chars={len(response_json) if isinstance(response_json, str) else -1}")  # TIMING-TEMP

        # Handle structured errors
        if isinstance(response_json, str) and '"error":' in response_json:
            try:
                error_data = json.loads(response_json)
                raise HTTPException(status_code=503, detail=error_data['error'])
            except json.JSONDecodeError:
                raise HTTPException(status_code=503, detail="Generation temporarily unavailable. Please try again in a few seconds.")

        if "INSUFFICIENT CONTENT" in response_json.upper():
            raise HTTPException(status_code=400, detail="The provided content is insufficient to generate the requested questions.")

        questions = llm_service.parse_json_response(response_json)
        if not questions:
            raise HTTPException(status_code=503, detail="Generation temporarily unavailable. Please try again in a few seconds.")

        _tlog(_t0, f"json_parsed n={len(questions)}")  # TIMING-TEMP
        # ── 7. Strict Mapping and Selection (Guarantee EXACT counts) ──────────
        final_questions = []
        seen_questions = []
        
        for section in request.sections:
            if section.count == 0:
                continue
                
            q_type = section.type.lower()
            # Filter questions matching this type
            type_questions = [q for q in questions if q.get("type", "").lower() == q_type]
            
            # Split into valid and fallback (invalid but parsed)
            valid_pool = []
            fallback_pool = []
            
            for q in type_questions:
                is_valid = True
                if not Validator.validate_question(q):
                    is_valid = False
                elif not Validator.validate_quality(q["question"]):
                    is_valid = False
                elif Deduplicator.is_duplicate(q["question"], seen_questions):
                    is_valid = False
                    
                if is_valid:
                    valid_pool.append(q)
                    seen_questions.append(q["question"])
                else:
                    fallback_pool.append(q)
            
            # Take from valid pool first, then fallback pool if necessary to STRICTLY meet count
            selected = valid_pool[:section.count]
            if len(selected) < section.count:
                needed = section.count - len(selected)
                selected.extend(fallback_pool[:needed])
                logging.warning(f"Used {needed} fallback questions for {q_type} to meet strict count!")
                
            # If still not enough, the AI completely failed to generate enough objects.
            # We must pad it or just accept what we have (padding with a generic error question is safer for UI)
            if len(selected) < section.count:
                logging.error(f"CRITICAL: Failed to generate {section.count} {q_type} questions! Only got {len(selected)}.")
            
            # Format and add to final
            for q in selected:
                if q_type == "mcq":  # stored format is always the option letter, e.g. "B"
                    q["answer"] = mcq.normalize_answer(q.get("answer"), q.get("options"))
                q["difficulty"] = request.difficulty
                q["bloom_level"] = BloomClassifier.classify(q.get("question", ""), request.difficulty)
                final_questions.append(q)

        if not final_questions:
            raise HTTPException(status_code=503, detail="Generation failed to produce valid questions.")

        _tlog(_t0, "validate_dedupe_done")  # TIMING-TEMP
        # ── 8. Save to DB ─────────────────────────────────────────────────────
        final_subject = request.topic if request.topic and len(request.topic) < 60 and "file" not in request.topic.lower() else "General"
        
        try:
            total_marks = sum(s.count * s.marks for s in request.sections)
            mcq_marks = next((s.marks for s in request.sections if s.type.lower() == 'mcq'), 1)
            short_marks = next((s.marks for s in request.sections if s.type.lower() == 'short'), 4)
            long_marks = next((s.marks for s in request.sections if s.type.lower() == 'long'), 10)
            
            new_exam = models.Exam(
                user_id=current_user.id,
                session_id=request.session_id,
                title=request.exam_title,
                subject=final_subject,
                date=datetime.now().strftime("%Y-%m-%d %H:%M"),
                total_marks=total_marks,
                time_limit=request.time_limit,
                passing_percentage=request.passing_percentage,
                mcq_marks=mcq_marks,
                short_marks=short_marks,
                long_marks=long_marks,
                branding=request.branding.dict() if request.branding else None,
                student_info=request.student_info.dict() if request.student_info else None,
                questions_data=final_questions,
            )
            db.add(new_exam)
            db.commit()
            db.refresh(new_exam)
            new_exam_id = new_exam.id
        except Exception as e:
            # Never hand back an exam with no id: the client couldn't take, export or find it.
            db.rollback()
            logging.error(f"Database save error: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="The exam was generated but could not be saved. Please try again.")

        _tlog(_t0, "db_save_done -> returning")  # TIMING-TEMP
        background_tasks.add_task(AnalyticsService.send_event, request.ga_client_id,
                                   "exam_generated", {"exam_id": new_exam_id})
        return {
            "session_id": request.session_id,
            "subject": final_subject,
            "question_count": len(final_questions),
            "questions": final_questions,
            "exam_id": new_exam_id,
        }

    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"Generation error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=GENERIC_GENERATION_ERROR)

@router.post("/exams/{exam_id}/regenerate")
async def regenerate_similar_exam(exam_id: int, background_tasks: BackgroundTasks, ga_client_id: Optional[str] = None,
                                   db: Session = Depends(get_db),
                                   current_user: models.User = Depends(get_current_user)):
    """
    Practice mode: generates a fresh set of questions on the same source material/topic as an
    existing exam, explicitly steered away from repeating the original questions (see
    PromptTemplates.build_generation_prompt's avoid_questions block). Reuses the exact same
    generation pipeline as POST /generate by calling _run_generation() directly, rather than
    duplicating any of its caching/parsing/validation/DB-save logic here — including its
    exam_generated GA4 event, via ga_client_id (a query param rather than a body field since this
    endpoint otherwise sends no request body at all — see api.js's regenerateExamApi()).
    """
    original = db.query(models.Exam).filter(models.Exam.id == exam_id, models.Exam.user_id == current_user.id).first()
    if not original:
        # Same answer for "doesn't exist" and "belongs to someone else".
        raise HTTPException(status_code=404, detail="Exam not found.")
    if not original.questions_data:
        raise HTTPException(status_code=400, detail="This exam has no questions to base a practice set on.")
    if not original.session_id:
        raise HTTPException(status_code=400, detail="This exam has no source material session to regenerate from.")

    type_counts = {"mcq": 0, "short": 0, "long": 0}
    for q in original.questions_data:
        q_type = (q.get("type") or "").lower()
        if q_type in type_counts:
            type_counts[q_type] += 1

    marks_by_type = {"mcq": original.mcq_marks or 1, "short": original.short_marks or 4, "long": original.long_marks or 10}
    descriptions = {"mcq": "Multiple Choice", "short": "Short Answer", "long": "Long Answer"}
    sections = [
        SectionConfig(type=q_type, count=count, marks=marks_by_type[q_type], description=descriptions[q_type])
        for q_type, count in type_counts.items() if count > 0
    ]
    if not sections:
        raise HTTPException(status_code=400, detail="Could not determine the original exam's question structure.")

    difficulty = original.questions_data[0].get("difficulty", "medium")
    avoid_questions = [q.get("question", "") for q in original.questions_data if q.get("question")]

    practice_request = GenerateRequest(
        session_id=original.session_id,
        sections=sections,
        difficulty=difficulty,
        topic=original.subject,
        time_limit=original.time_limit or "2 Hours",
        passing_percentage=original.passing_percentage or 40,
        exam_title=f"{original.title or 'Exam'} — Practice Set",
        branding=BrandingInfo(**original.branding) if original.branding else None,
        student_info=StudentInfo(**original.student_info) if original.student_info else None,
        avoid_questions=avoid_questions,
        force_regenerate=True,
        ga_client_id=ga_client_id,
    )

    security.begin_generation(current_user.id)
    image_sink = []
    try:
        return await _run_generation(practice_request, background_tasks, db, current_user, image_sink)
    finally:
        OCRService.close_images(image_sink)
        security.release_generation(current_user.id)


async def _mock_generation(request: GenerateRequest, context_text: str, db: Session, current_user: models.User,
                            background_tasks: BackgroundTasks = None):
    """Mock mode generation."""
    from services.llm_service import LLMService as _LLM
    _svc = llm_service
    
    structure_parts = [f"{s.count} {s.description or s.type.upper()}" for s in request.sections if s.count > 0]
    mock_prompt = " | ".join(structure_parts)
    raw = _svc._get_mock_response(mock_prompt)
    questions = json.loads(raw)

    final_questions = []
    for s in request.sections:
        type_qs = [q for q in questions if q.get("type", "").lower() == s.type.lower()][:s.count]
        for q in type_qs:
            if (q.get("type") or "").lower() == "mcq":
                q["answer"] = mcq.normalize_answer(q.get("answer"), q.get("options"))
            q["difficulty"] = request.difficulty
            q["bloom_level"] = BloomClassifier.classify(q.get("question", ""), request.difficulty)
            final_questions.append(q)

    final_subject = request.topic or "General"

    try:
        total_marks = sum(s.count * s.marks for s in request.sections)
        mcq_marks = next((s.marks for s in request.sections if s.type.lower() == 'mcq'), 1)
        short_marks = next((s.marks for s in request.sections if s.type.lower() == 'short'), 4)
        long_marks = next((s.marks for s in request.sections if s.type.lower() == 'long'), 10)
        
        new_exam = models.Exam(
            user_id=current_user.id,
            session_id=request.session_id,
            title=request.exam_title,
            subject=final_subject,
            date=datetime.now().strftime("%Y-%m-%d %H:%M"),
            total_marks=total_marks,
            time_limit=request.time_limit,
            passing_percentage=request.passing_percentage,
            mcq_marks=mcq_marks,
            short_marks=short_marks,
            long_marks=long_marks,
            branding=request.branding.dict() if request.branding else None,
            student_info=request.student_info.dict() if request.student_info else None,
            questions_data=final_questions,
        )
        db.add(new_exam)
        db.commit()
        db.refresh(new_exam)
        new_exam_id = new_exam.id
    except Exception as e:
        db.rollback()
        logging.error(f"Mock DB save error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="The exam was generated but could not be saved. Please try again.")

    if background_tasks is not None:
        background_tasks.add_task(AnalyticsService.send_event, request.ga_client_id,
                                   "exam_generated", {"exam_id": new_exam_id})
    return {
        "session_id": request.session_id,
        "subject": final_subject,
        "question_count": len(final_questions),
        "questions": final_questions,
        "exam_id": new_exam_id,
    }
