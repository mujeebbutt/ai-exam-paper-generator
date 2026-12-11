import fitz  # PyMuPDF
from PIL import Image
import io
import os
import logging
import uuid
from typing import List, Tuple

# Same location routers/upload.py writes to. UPLOAD_DIR lets a server keep uploads on a data disk.
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UPLOAD_DIR = os.environ.get("UPLOAD_DIR") or os.path.join(_BACKEND_DIR, "uploads")

# A PDF page is only sent to the model as a picture when its own text is shorter than this
# (scans, slides, diagrams). Text-rich pages are already fully covered by the extracted text.
MIN_TEXT_CHARS_FOR_NO_IMAGE = 200
MAX_PAGE_IMAGES = 5
MAX_IMAGE_SIDE = 2000   # px; bigger uploads are shrunk before being sent anywhere


class OCRService:
    @staticmethod
    def get_pdf_content(pdf_path: str) -> Tuple[str, List]:
        """
        Extracts the native text of every page, and renders a page as an image ONLY when it has
        little or no text of its own (so Gemini's vision can read scans) — at most
        MAX_PAGE_IMAGES of them. Blocking: call it from a worker thread.
        """
        doc = None
        try:
            doc = fitz.open(pdf_path)
            full_text = ""
            images = []

            for page in doc:
                text = page.get_text()
                if text.strip():
                    full_text += text + "\n"

                if len(text.strip()) < MIN_TEXT_CHARS_FOR_NO_IMAGE and len(images) < MAX_PAGE_IMAGES:
                    pix = page.get_pixmap(matrix=fitz.Matrix(2, 2))  # higher resolution for better OCR
                    with Image.open(io.BytesIO(pix.tobytes("png"))) as im:
                        images.append(OCRService._detached(im))
            return full_text, images
        except Exception as e:
            logging.error(f"Failed to read PDF {pdf_path}: {e}")
            return "", []
        finally:
            if doc is not None:
                doc.close()

    @staticmethod
    def _detached(im):
        """A fully-loaded in-memory copy (no open file/stream behind it), shrunk if huge."""
        im.load()
        out = im.copy()
        if max(out.size) > MAX_IMAGE_SIDE:
            out.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
        return out

    @staticmethod
    def close_images(images) -> None:
        for img in images or []:
            try:
                img.close()
            except Exception:
                pass

    @staticmethod
    def process_session_files(session_id: str) -> Tuple[str, List]:
        """
        Processes all files in a session directory.
        Returns (Combined Text, List of Images).
        """
        # session_id ends up in a filesystem path, so it must be a real uuid and nothing else
        # (no "..", no slashes) — anything else is treated as "no such session".
        try:
            session_id = str(uuid.UUID(str(session_id)))
        except (ValueError, TypeError, AttributeError):
            return "", []
        session_path = os.path.join(UPLOAD_DIR, session_id)
        if not os.path.isdir(session_path):
            return "", []
            
        combined_text = ""
        all_images = []
        
        try:
            for filename in os.listdir(session_path):
                file_path = os.path.join(session_path, filename)
                if filename.lower().endswith(".pdf"):
                    text, images = OCRService.get_pdf_content(file_path)
                    combined_text += text
                    all_images.extend(images)
                elif filename.lower().endswith((".png", ".jpg", ".jpeg")):
                    with Image.open(file_path) as img:
                        all_images.append(OCRService._detached(img))
                    
            return combined_text, all_images
        except Exception as e:
            logging.error(f"Error processing session files: {e}")
            return "", []
