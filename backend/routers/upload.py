from fastapi import APIRouter, UploadFile, File, HTTPException, Request, Depends
from routers.auth import get_current_user
from db import models
from services.ocr_service import UPLOAD_DIR
import io
import logging
import os
import shutil
import uuid
from typing import List, Optional

from PIL import Image, UnidentifiedImageError

router = APIRouter()

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.makedirs(UPLOAD_DIR, exist_ok=True)

# These are the only types the upload box offers (index.html accept=".pdf,.png,.jpg,.jpeg") and
# the only ones services/ocr_service.py can read — docx/txt would be stored and then ignored.
ALLOWED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg"}
MAX_FILES_PER_UPLOAD = 10
LOGO_MAX_BYTES = 2 * 1024 * 1024
LOGO_FORMATS = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}  # never SVG/GIF/HTML
CHUNK = 1024 * 1024
OWNER_FILE = ".owner"  # records which user created an upload session


def max_upload_bytes() -> int:
    try:
        return int(float(os.getenv("MAX_UPLOAD_MB", "20")) * 1024 * 1024)
    except ValueError:
        return 20 * 1024 * 1024


def _looks_like(ext: str, head: bytes) -> bool:
    if ext == ".pdf":
        return head.lstrip()[:5] == b"%PDF-"
    if ext == ".png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    return head.startswith(b"\xff\xd8\xff")  # jpg / jpeg


async def _save_limited(upload: UploadFile, dest: str, limit: int):
    """Stream to disk, aborting as soon as the file is bigger than `limit`."""
    size = 0
    head = b""
    with open(dest, "wb") as out:
        while True:
            chunk = await upload.read(CHUNK)
            if not chunk:
                break
            if not head:
                head = chunk[:16]
            size += len(chunk)
            if size > limit:
                raise HTTPException(status_code=413, detail=f"File too large. The limit is {limit // (1024 * 1024)} MB per file.")
            out.write(chunk)
    return head, size


@router.post("/upload")
async def upload_files(
    files: Optional[List[UploadFile]] = File(None),
    file: Optional[UploadFile] = File(None),
    current_user: models.User = Depends(get_current_user),
):
    """
    Handle file uploads - accepts either a single 'file' or multiple 'files'
    Returns a session_id that identifies the set of files.
    Files are stored under server-generated names; the client's file name is never used on disk.
    """
    files_to_process = [f for f in ([*(files or []), file] if file else (files or [])) if f]
    if not files_to_process:
        raise HTTPException(status_code=400, detail="No files uploaded")
    if len(files_to_process) > MAX_FILES_PER_UPLOAD:
        raise HTTPException(status_code=400, detail=f"Too many files. The limit is {MAX_FILES_PER_UPLOAD} per upload.")

    session_id = str(uuid.uuid4())
    session_dir = os.path.join(UPLOAD_DIR, session_id)
    os.makedirs(session_dir, exist_ok=True)

    limit = max_upload_bytes()
    saved_files = []
    try:
        for upload_file in files_to_process:
            if not upload_file.filename:
                continue
            ext = os.path.splitext(upload_file.filename)[1].lower()
            if ext not in ALLOWED_EXTENSIONS:
                continue

            stored_name = f"{uuid.uuid4()}{ext}"
            dest = os.path.join(session_dir, stored_name)
            head, size = await _save_limited(upload_file, dest, limit)
            if size == 0 or not _looks_like(ext, head):
                os.remove(dest)
                continue  # extension says one thing, the bytes say another
            # Only the original base name (never a path) is echoed back for display.
            saved_files.append(os.path.basename(upload_file.filename.replace("\\", "/"))[:200])
            await upload_file.close()

        if not saved_files:
            raise HTTPException(status_code=400, detail="No valid files uploaded. Support PDF and Images only.")

        with open(os.path.join(session_dir, OWNER_FILE), "w") as f:
            f.write(str(current_user.id))
    except BaseException:
        shutil.rmtree(session_dir, ignore_errors=True)
        raise

    return {
        "session_id": session_id,
        "files": saved_files,
        "message": f"Successfully uploaded {len(saved_files)} files"
    }


def session_owner_id(session_id: str) -> Optional[int]:
    """The user who created an upload session, or None for sessions made before owners were recorded."""
    try:
        with open(os.path.join(UPLOAD_DIR, session_id, OWNER_FILE)) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


@router.post("/upload-logo")
async def upload_logo(request: Request, file: UploadFile = File(...),
                      current_user: models.User = Depends(get_current_user)):
    """
    Upload a logo for branding. Only genuine PNG / JPEG / WebP images are accepted — the bytes
    are opened with Pillow, the extension is chosen from the detected format, and the client's
    file name and content-type are ignored. SVG (scriptable) and HTML are refused.
    """
    data = await file.read(LOGO_MAX_BYTES + 1)
    if len(data) > LOGO_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Logo is too large. The limit is 2 MB.")
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "").upper()
            if fmt not in LOGO_FORMATS:
                raise ValueError("unsupported format")
            if img.width * img.height > 25_000_000:
                raise ValueError("image too large")
            img.verify()
    except HTTPException:
        raise
    except (UnidentifiedImageError, ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        raise HTTPException(status_code=400, detail="Logo must be a PNG, JPEG or WebP image.")

    logo_filename = f"logo_{uuid.uuid4()}{LOGO_FORMATS[fmt]}"
    logo_dir = os.path.join(BASE_DIR, "static", "logos")
    os.makedirs(logo_dir, exist_ok=True)
    with open(os.path.join(logo_dir, logo_filename), "wb") as out:
        out.write(data)

    # Derived from the actual incoming request so this resolves correctly behind a proxy too
    # (run uvicorn with --proxy-headers so scheme/host reflect what the browser used).
    base_url = str(request.base_url).rstrip("/")
    return {
        "logo_url": f"{base_url}/static/logos/{logo_filename}"
    }
