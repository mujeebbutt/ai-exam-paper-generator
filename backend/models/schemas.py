from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator
from typing import List, Optional, Any, Annotated
from datetime import datetime
import json
import uuid

# --- Shared request limits (one place, so every schema agrees) ---
MAX_SECTION_COUNT = 50          # questions in one section
MAX_QUESTIONS_PER_EXAM = 100    # questions in a whole exam
MAX_MARKS = 100                 # marks for a single question
MAX_TOTAL_MARKS = 10000
MAX_PASSWORD_BYTES = 72         # bcrypt silently/loudly can't use more than this
QUESTION_TYPES = ("mcq", "short", "long")


def _uuid_str(v: str) -> str:
    """session_id is used in filesystem paths — it must be a real uuid, nothing else."""
    try:
        return str(uuid.UUID(str(v)))
    except (ValueError, AttributeError, TypeError):
        raise ValueError("session_id must be a valid UUID")


def _no_markup(v: Optional[str]) -> Optional[str]:
    """Names/labels are shown in many places; angle brackets have no legitimate use there."""
    if v is not None and ("<" in v or ">" in v):
        raise ValueError("must not contain '<' or '>'")
    return v


SessionId = Annotated[str, Field(max_length=64)]

# User Schemas
class UserBase(BaseModel):
    username: str
    email: EmailStr

class UserCreate(UserBase):
    password: str

class User(UserBase):
    id: int
    role: str
    class Config:
        from_attributes = True

# Branding Schemas
class BrandingInfo(BaseModel):
    uni: Optional[str] = Field("", max_length=200)
    dept: Optional[str] = Field("", max_length=200)
    logo_path: Optional[str] = Field(None, max_length=500)
    enable_watermark: bool = False
    watermark_text: Optional[str] = Field("CONFIDENTIAL", max_length=100)

class StudentInfo(BaseModel):
    enabled: bool = True
    show_name: bool = True
    show_roll_no: bool = True
    show_class: bool = True
    show_date: bool = True
    show_section: bool = True
    show_bloom_tags: bool = True
    multi_column_mcqs: bool = False

# Token Schemas
class Token(BaseModel):
    access_token: str
    token_type: str

class TokenData(BaseModel):
    username: Optional[str] = None

# Question Schemas
class QuestionBase(BaseModel):
    text: str = Field(max_length=5000)
    type: str = Field(max_length=20) # MCQ, Short, Long
    options: Optional[List[Annotated[str, Field(max_length=500)]]] = Field(None, max_length=10)
    answer: str = Field(max_length=10000)
    explanation: Optional[str] = Field(None, max_length=5000)
    difficulty: str = Field(max_length=20)
    bloom_level: Optional[str] = Field(None, max_length=50)

class QuestionCreate(QuestionBase):
    session_id: str = Field(max_length=64)

class Question(QuestionBase):
    id: int
    user_id: Optional[int] = None
    created_at: datetime
    class Config:
        from_attributes = True

# Exam Schemas
class SectionConfig(BaseModel):
    type: str = Field(max_length=10)
    count: int = Field(ge=0, le=MAX_SECTION_COUNT)
    marks: int = Field(ge=1, le=MAX_MARKS)
    description: Optional[str] = Field(None, max_length=200)

    @field_validator("type")
    @classmethod
    def _known_type(cls, v):
        v = v.strip().lower()
        if v not in QUESTION_TYPES:
            raise ValueError("type must be one of: mcq, short, long")
        return v

# Exam Schemas
class ExamBase(BaseModel):
    title: str
    subject: str
    date: str
    total_marks: int
    session_id: Optional[str] = None
    questions_data: Any # Can be list of dicts or list of IDs
    exam_title: Optional[str] = "Professional Assessment"
    time_limit: Optional[str] = "2 Hours"
    passing_percentage: Optional[int] = 40
    mcq_marks: Optional[int] = 1
    short_marks: Optional[int] = 4
    long_marks: Optional[int] = 10
    branding: Optional[BrandingInfo] = None
    student_info: Optional[StudentInfo] = None

class ExamCreate(ExamBase):
    pass

class Exam(ExamBase):
    id: int
    user_id: Optional[int] = None
    share_code: Optional[str] = None   # only ever listed to the exam's owner (GET /exams is per-user)
    practice_mode: bool = False
    created_at: datetime
    class Config:
        from_attributes = True

# Generation Request
class GenerateRequest(BaseModel):
    session_id: str
    sections: List[SectionConfig] = Field(max_length=10)
    difficulty: str = Field("medium", max_length=20)
    topic: Optional[str] = Field(None, max_length=200)
    time_limit: str = Field("2 Hours", max_length=50)
    passing_percentage: int = Field(40, ge=1, le=100)
    exam_title: str = Field("Final Examination", max_length=200)
    branding: Optional[BrandingInfo] = None
    student_info: Optional[StudentInfo] = None
    # Used by POST /api/exams/{exam_id}/regenerate (routers/generate.py) to steer genuinely new
    # questions instead of reworded duplicates, and to bypass the session-level generation cache
    # (which would otherwise just hand back the original exam unchanged).
    avoid_questions: Optional[List[Annotated[str, Field(max_length=2000)]]] = Field(None, max_length=MAX_QUESTIONS_PER_EXAM)
    force_regenerate: bool = False
    # GA4 Measurement Protocol client_id (frontend/src/core/api.js reads it from the _ga cookie)
    # — lets routers/generate.py's server-side exam_generated event attribute back to the same
    # visitor gtag.js is already tracking, instead of appearing as a disconnected event.
    ga_client_id: Optional[str] = Field(None, max_length=100)

    _check_session = field_validator("session_id")(lambda cls, v: _uuid_str(v))

    @model_validator(mode="after")
    def _total_questions(self):
        total = sum(s.count for s in self.sections)
        if total > MAX_QUESTIONS_PER_EXAM:
            raise ValueError(f"an exam can have at most {MAX_QUESTIONS_PER_EXAM} questions in total")
        return self

# --- Exam-Taking & AI Grading Schemas ---

class AttemptStartRequest(BaseModel):
    """student_id is deliberately NOT accepted any more: the server takes it from the logged-in
    user. (An old client that still sends it just has the field ignored.)"""
    exam_id: int = Field(ge=1)
    share_code: Optional[str] = Field(None, max_length=64)  # required unless the caller owns the exam

class AttemptQuestionOut(BaseModel):
    """Question shape shown to a student while taking the exam — no answer key fields."""
    id: int
    type: str
    question: str
    options: Optional[List[str]] = None
    marks: int
    bloom_level: Optional[str] = None

class AttemptStartResponse(BaseModel):
    attempt_id: int
    exam_id: int
    exam_title: str
    subject: Optional[str] = None
    time_limit: Optional[str] = None
    total_marks: Optional[int] = None
    questions: List[AttemptQuestionOut]

class AnswerSubmit(BaseModel):
    question_id: int = Field(ge=1)
    response: str = Field(max_length=20000)
    # Approximate — time between first and last interaction with this question's input on a
    # single-scroll exam page (see attempt.js). Piggybacks on the existing submit call per spec.
    time_spent_seconds: Optional[float] = Field(None, ge=0, le=7 * 24 * 3600)

class AttemptSubmitRequest(BaseModel):
    answers: List[AnswerSubmit] = Field(max_length=MAX_QUESTIONS_PER_EXAM * 2)

class AttemptSubmitResponse(BaseModel):
    attempt_id: int
    status: str
    mcq_graded: int
    pending_ai_grading: int

class AttemptGradeRequest(BaseModel):
    strictness: str = Field("medium", max_length=10) # easy, medium, hard
    grammar_check: bool = False
    # See GenerateRequest.ga_client_id above — same purpose, for grading_completed.
    ga_client_id: Optional[str] = Field(None, max_length=100)

class RubricCriterion(BaseModel):
    criterion: str
    matched: bool
    note: Optional[str] = None

class AIFeedback(BaseModel):
    feedback: Optional[str] = None
    missing: Optional[str] = None
    rubric_criteria: Optional[List[RubricCriterion]] = None
    content_score: Optional[float] = None    # score from rubric/content matching only, before grammar
    grammar_deduction: Optional[float] = None # points deducted for grammar, shown as its own line item — never folded into content_score
    grammar_notes: Optional[str] = None
    needs_manual_review: Optional[bool] = False
    error: Optional[str] = None

class StudentAnswerOut(BaseModel):
    id: int
    question_id: int
    question_text: str
    question_type: str
    marks: int
    student_response: Optional[str] = None
    is_correct: Optional[bool] = None
    ai_score: Optional[float] = None
    ai_feedback: Optional[AIFeedback] = None
    strictness_used: Optional[str] = None
    grammar_check_enabled: bool = False
    # Model/ideal answer for comparison — only ever populated by the backend when the parent
    # attempt's status is "graded" (see routers/attempts.py::_build_answer_out), so this can
    # never leak the answer key through this schema before grading is done.
    ideal_answer: Optional[str] = None
    class Config:
        from_attributes = True

class AttemptDetail(BaseModel):
    id: int
    exam_id: int
    exam_title: Optional[str] = None
    student_id: str
    status: str
    started_at: datetime
    submitted_at: Optional[datetime] = None
    total_score: Optional[float] = None
    max_score: Optional[float] = None
    answers: List[StudentAnswerOut]
    class Config:
        from_attributes = True

class AttemptSummary(BaseModel):
    id: int
    exam_id: int
    exam_title: Optional[str] = None
    subject: Optional[str] = None
    status: str
    total_score: Optional[float] = None
    max_score: Optional[float] = None
    started_at: datetime
    submitted_at: Optional[datetime] = None
    class Config:
        from_attributes = True

# --- Phase 3: Retention & Practice Schemas ---

class WeakTopicOut(BaseModel):
    topic: str
    average_percentage: float
    questions_answered: int
    is_weak: bool

class WeakTopicsResponse(BaseModel):
    student_id: str
    threshold: float
    topics: List[WeakTopicOut]

# --- Phase 4: Anti-Cheat & Integrity Logging Schemas ---

class IntegrityEventCreate(BaseModel):
    event_type: str = Field(max_length=30) # "tab_switch" | "focus_loss"

class IntegrityEventOut(BaseModel):
    id: int
    event_type: str
    timestamp: datetime
    class Config:
        from_attributes = True

class QuestionTimeOut(BaseModel):
    question_id: int
    question_text: str
    question_type: str
    time_spent_seconds: Optional[float] = None
    is_outlier_fast: bool = False # answered unusually fast for its question type — see IntegrityService

class AttemptIntegritySummary(BaseModel):
    """
    Admin/teacher-only view — never surfaced through any student-facing endpoint
    (AttemptDetail/AttemptSummary/StudentAnswerOut deliberately don't carry these fields).
    """
    attempt_id: int
    student_id: str
    exam_id: int
    exam_title: Optional[str] = None
    status: str
    total_score: Optional[float] = None
    max_score: Optional[float] = None
    started_at: datetime
    submitted_at: Optional[datetime] = None
    tab_switch_count: int
    focus_loss_count: int
    flagged_fast_submission: bool
    question_times: List[QuestionTimeOut]

# --- Phase 5: Authentication & Profile Schemas ---
# (Distinct names from the old dead-scaffolding UserBase/UserCreate/User above, which nothing
# ever used — kept as-is rather than repurposed, to avoid touching unrelated code.)

PASSWORD_TOO_LONG_MSG = (
    f"Password is too long: it must be at most {MAX_PASSWORD_BYTES} bytes "
    "(roughly 72 characters; accented or non-English letters take more than one byte each)."
)


class RegisterRequest(BaseModel):
    full_name: str = Field(max_length=100)
    email: EmailStr
    password: str = Field(max_length=1000)
    role: str = Field(max_length=20)  # "teacher" | "student"
    grade: Optional[str] = Field(None, max_length=100)    # required by the frontend when role == "student"
    subject: Optional[str] = Field(None, max_length=100)  # required by the frontend when role == "teacher"
    terms_accepted: bool = False   # must be true — frontend blocks submission too, this is the server-side backstop

    @field_validator("password")
    @classmethod
    def _password_fits_bcrypt(cls, v):
        # bcrypt 5 raises ValueError on >72 bytes (a 500 before this check existed). main.py turns
        # this specific message into a clear HTTP 400.
        if len(v.encode("utf-8")) > MAX_PASSWORD_BYTES:
            raise ValueError(PASSWORD_TOO_LONG_MSG)
        return v

    _names_ok = field_validator("full_name", "grade", "subject")(lambda cls, v: _no_markup(v))

class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(max_length=1000)

class GoogleAuthCodeRequest(BaseModel):
    """First half of the classic OAuth 2.0 redirect flow (see frontend/src/core/auth.js's
    loginWithGoogle()): `code` is the authorization code Google just redirected the browser back
    with, traded server-side (routers/auth.py's google_auth_exchange()) for an id_token — that
    exchange needs our Client Secret, which must never reach the frontend. redirect_uri must be
    byte-identical to the one the frontend actually redirected Google to/from, or Google rejects
    the exchange."""
    code: str = Field(max_length=2048)
    redirect_uri: str = Field(max_length=500)

class GoogleAuthRequest(BaseModel):
    """id_token is a Google credential — from the code exchange above — verified server-side in
    routers/auth.py's google_auth(). role/grade/subject/terms_accepted are only populated by the
    Register page's Google button — a brand-new Google sign-in needs exactly the same info a
    password registration collects (see RegisterRequest above); the Login page's Google button
    leaves them unset and can only sign an existing account in, never create one."""
    id_token: str = Field(max_length=8192)
    role: Optional[str] = Field(None, max_length=20)
    grade: Optional[str] = Field(None, max_length=100)
    subject: Optional[str] = Field(None, max_length=100)
    terms_accepted: bool = False

    _names_ok = field_validator("grade", "subject")(lambda cls, v: _no_markup(v))

class AuthUserOut(BaseModel):
    id: int
    full_name: Optional[str] = None
    email: str
    role: str
    grade: Optional[str] = None
    subject: Optional[str] = None
    terms_accepted: bool = False
    terms_version: Optional[str] = None
    class Config:
        from_attributes = True

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: AuthUserOut

class ProfileUpdateRequest(BaseModel):
    """Account-tab edits on the Profile page. All fields optional so a partial save (e.g. just
    changing grade) doesn't require resending the rest."""
    full_name: Optional[str] = Field(None, max_length=100)
    grade: Optional[str] = Field(None, max_length=100)
    subject: Optional[str] = Field(None, max_length=100)

    _names_ok = field_validator("full_name", "grade", "subject")(lambda cls, v: _no_markup(v))

class OwnedExamOut(BaseModel):
    id: int
    title: Optional[str] = None
    subject: Optional[str] = None
    date: Optional[str] = None
    total_marks: Optional[int] = None
    created_at: datetime
    question_count: int
    class Config:
        from_attributes = True


# --- Export request (lives here with the other request schemas so the limits stay together) ---

class ExportRequest(BaseModel):
    session_id: str
    format: str = Field(max_length=10)  # 'pdf' or 'docx'
    questions: List[dict] = Field(max_length=MAX_QUESTIONS_PER_EXAM)
    branding: Optional[BrandingInfo] = None
    student_info: Optional[StudentInfo] = None
    is_answer_key: Optional[bool] = False
    include_answers: Optional[bool] = True
    subject: Optional[str] = Field("Exam", max_length=200)
    topic: Optional[str] = Field("Assessment", max_length=200)
    exam_title: Optional[str] = Field("Final Examination", max_length=200)
    time_limit: Optional[str] = Field("2 Hours", max_length=50)
    total_marks: Optional[int] = Field(100, ge=1, le=MAX_TOTAL_MARKS)
    passing_marks: Optional[int] = Field(40, ge=1, le=MAX_TOTAL_MARKS)
    passing_percentage: Optional[int] = Field(40, ge=1, le=100)
    mcq_marks: Optional[int] = Field(1, ge=1, le=MAX_MARKS)
    short_marks: Optional[int] = Field(4, ge=1, le=MAX_MARKS)
    long_marks: Optional[int] = Field(10, ge=1, le=MAX_MARKS)

    _check_session = field_validator("session_id")(lambda cls, v: _uuid_str(v))

    @field_validator("questions")
    @classmethod
    def _questions_not_huge(cls, v):
        if len(json.dumps(v, default=str)) > 1_000_000:
            raise ValueError("questions payload is too large")
        return v


class PracticeModeIn(BaseModel):
    practice_mode: bool

class PracticeModeOut(BaseModel):
    exam_id: int
    practice_mode: bool
