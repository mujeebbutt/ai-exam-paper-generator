from fastapi import APIRouter, HTTPException, Depends, BackgroundTasks
from fastapi.responses import FileResponse
from routers.auth import get_current_user
from db import models
import logging
import shutil
from services.export_service import ExportService
from pydantic import BaseModel
from typing import List, Optional
import os

router = APIRouter()

_LOGO_DIR = os.path.realpath(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "logos"))


def _is_own_logo(path: str) -> bool:
    try:
        return os.path.commonpath([os.path.realpath(path), _LOGO_DIR]) == _LOGO_DIR and os.path.isfile(path)
    except ValueError:
        return False
# Removed global export_service instantiation to avoid stale objects

from models.schemas import ExportRequest

@router.post("/export")
async def export_exam(request: ExportRequest, background_tasks: BackgroundTasks,
                      current_user: models.User = Depends(get_current_user)):
    # Instantiate service inside route to ensure fresh class definition
    export_service = ExportService()
    """
    Generates and returns the exam file.
    """
    # A logo may only be one of the files our own /upload-logo wrote — never an arbitrary
    # server path (the old code handed branding.logo_path straight to the PDF/DOCX writers).
    if request.branding and request.branding.logo_path and not _is_own_logo(request.branding.logo_path):
        request.branding.logo_path = None
    try:
        if request.format.lower() == 'pdf':
            file_path = await export_service.generate_pdf_file(
                request.session_id, 
                request.questions, 
                request.branding, 
                is_answer_key=request.is_answer_key,
                include_answers=request.include_answers,
                subject=request.subject,
                topic=request.topic,
                exam_title=request.exam_title,
                time_limit=request.time_limit,
                total_marks=request.total_marks,
                passing_marks=request.passing_marks,
                passing_percentage=request.passing_percentage,
                mcq_marks=request.mcq_marks,
                short_marks=request.short_marks,
                long_marks=request.long_marks,
                student_info=request.student_info
            )
            media_type = "application/pdf"
        elif request.format.lower() == 'docx':
            file_path = export_service.generate_docx_file(
                request.session_id, 
                request.questions, 
                request.branding, 
                is_answer_key=request.is_answer_key,
                include_answers=request.include_answers,
                subject=request.subject,
                topic=request.topic,
                exam_title=request.exam_title,
                time_limit=request.time_limit,
                total_marks=request.total_marks,
                passing_marks=request.passing_marks,
                passing_percentage=request.passing_percentage,
                mcq_marks=request.mcq_marks,
                short_marks=request.short_marks,
                long_marks=request.long_marks,
                student_info=request.student_info
            )
            media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        else:
            raise HTTPException(status_code=400, detail="Invalid format. Support PDF and DOCX only.")
        
        if not os.path.exists(file_path):
            raise HTTPException(status_code=500, detail="File generation failed.")
            
        # Each export lives in its own folder (see ExportService._get_export_path); remove it
        # once the response has been sent so files don't pile up or get shared between users.
        background_tasks.add_task(shutil.rmtree, os.path.dirname(file_path), True)
        return FileResponse(
            path=file_path,
            filename=os.path.basename(file_path),
            media_type=media_type,
            headers={"Access-Control-Expose-Headers": "Content-Disposition"}
        )
    except HTTPException:
        raise
    except Exception:
        logging.exception("Export failed")
        raise HTTPException(status_code=500, detail="Could not generate the file. Please try again.")
