from fastapi import APIRouter, HTTPException, Depends, Header, Request
from sqlalchemy.orm import Session
from db.database import get_db
from db import models
from models.schemas import (
    RegisterRequest, LoginRequest, TokenResponse, AuthUserOut,
    GoogleAuthRequest, GoogleAuthCodeRequest, OwnedExamOut, ProfileUpdateRequest,
)
from services.auth_service import AuthService
from services import security
from typing import Optional, List
from datetime import datetime

router = APIRouter()

# Bump this string whenever the legal pages' content materially changes (matches the "Last
# Updated" date on frontend/terms.html and frontend/privacy.html) — lets a future re-consent
# flow compare a user's terms_version against the current one.
TERMS_VERSION = "2026-08-21"


def get_current_user(authorization: Optional[str] = Header(None), db: Session = Depends(get_db)) -> models.User:
    """
    Required-auth dependency — raises 401 if missing/invalid/expired. This is the actual
    enforcement point; the frontend's route guards (auth.js) only handle the UX of redirecting
    to Login, they don't protect anything by themselves.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Not authenticated.")
    token = authorization.split(" ", 1)[1]
    user_id = AuthService.decode_access_token(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid or expired session.")
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found.")
    return user


def get_current_user_optional(authorization: Optional[str] = Header(None), db: Session = Depends(get_db)) -> Optional[models.User]:
    """Non-raising variant — used where being logged in is nice-to-have (e.g. attaching an
    owner to a newly generated exam) but anonymous use of the endpoint should still work."""
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization.split(" ", 1)[1]
    user_id = AuthService.decode_access_token(token)
    if not user_id:
        return None
    return db.query(models.User).filter(models.User.id == user_id).first()


@router.post("/auth/register", response_model=TokenResponse)
def register(request: RegisterRequest, db: Session = Depends(get_db)):
    role = (request.role or "").lower()
    if role not in ("teacher", "student"):
        raise HTTPException(status_code=400, detail="role must be 'teacher' or 'student'.")
    if role == "student" and not (request.grade or "").strip():
        raise HTTPException(status_code=400, detail="grade is required for student accounts.")
    if role == "teacher" and not (request.subject or "").strip():
        raise HTTPException(status_code=400, detail="subject is required for teacher accounts.")
    if len(request.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")
    if not request.full_name.strip():
        raise HTTPException(status_code=400, detail="Name is required.")
    if not request.terms_accepted:
        raise HTTPException(status_code=400, detail="You must accept the Terms & Conditions and Privacy Policy to register.")

    existing = db.query(models.User).filter(models.User.email == request.email.lower()).first()
    if existing:
        raise HTTPException(status_code=409, detail="An account with this email already exists.")

    user = models.User(
        full_name=request.full_name.strip(),
        email=request.email.lower(),
        hashed_password=AuthService.hash_password(request.password),
        role=role,
        grade=request.grade.strip() if role == "student" else None,
        subject=request.subject.strip() if role == "teacher" else None,
        terms_accepted=True,
        terms_accepted_at=datetime.utcnow(),
        terms_version=TERMS_VERSION,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    token = AuthService.create_access_token(user.id)
    return TokenResponse(access_token=token, user=user)


@router.post("/auth/login", response_model=TokenResponse)
def login(request: LoginRequest, http_request: Request, db: Session = Depends(get_db)):
    email = request.email.lower()
    # Behind nginx run uvicorn with --proxy-headers --forwarded-allow-ips=127.0.0.1 so this is
    # the real client address and not nginx's.
    ip = http_request.client.host if http_request.client else "unknown"
    security.check_login_allowed(ip, email)
    user = db.query(models.User).filter(models.User.email == email).first()
    if not user or not AuthService.verify_password(request.password, user.hashed_password):
        security.record_login_failure(ip, email)
        # Deliberately the same message for "no such user" and "wrong password" — don't
        # reveal which one it was.
        raise HTTPException(status_code=401, detail="Incorrect email or password.")
    security.record_login_success(email)

    token = AuthService.create_access_token(user.id)
    return TokenResponse(access_token=token, user=user)


@router.post("/auth/google/exchange")
def google_auth_exchange(request: GoogleAuthCodeRequest):
    """
    First half of the classic OAuth 2.0 redirect flow (see GoogleAuthCodeRequest's docstring):
    trades the authorization code for an id_token, which the frontend then POSTs to /auth/google
    below — same as it always has. Split into its own endpoint purely because this exchange
    needs our Client Secret, which must never reach the frontend.
    """
    if not AuthService.GOOGLE_CLIENT_ID or not AuthService.GOOGLE_CLIENT_SECRET:
        raise HTTPException(status_code=501, detail="Google Sign-In is not configured yet.")
    id_token = AuthService.exchange_google_auth_code(request.code, request.redirect_uri)
    if not id_token:
        raise HTTPException(status_code=401, detail="Failed to complete Google sign-in. Please try again.")
    return {"id_token": id_token}


@router.post("/auth/google", response_model=TokenResponse)
def google_auth(request: GoogleAuthRequest, db: Session = Depends(get_db)):
    """
    Verifies the Google credential (obtained via google_auth_exchange() above), then either
    signs an existing user in or (Register page only — see GoogleAuthRequest's docstring)
    creates one. Mirrors register()/login() above: same validation rules, same TokenResponse
    shape.
    """
    if not AuthService.GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=501, detail="Google Sign-In is not configured yet.")

    claims = AuthService.verify_google_id_token(request.id_token)
    if not claims:
        raise HTTPException(status_code=401, detail="Invalid or expired Google sign-in token.")

    google_uid = claims.get("sub")
    email = (claims.get("email") or "").lower()

    if not google_uid:
        raise HTTPException(status_code=401, detail="Invalid Google sign-in token.")

    user = db.query(models.User).filter(models.User.google_uid == google_uid).first()
    if not user and email:
        # Not seen this Google UID before. Only trust the email — to link to an existing
        # password account, or to create one — when Google says it is verified. Otherwise
        # anyone could claim somebody else's address on a Google account they control.
        if claims.get("email_verified") not in (True, "true"):
            raise HTTPException(status_code=403, detail="Your Google email address is not verified, so it cannot be used to sign in.")
        user = db.query(models.User).filter(models.User.email == email).first()

    if user:
        if not user.google_uid:
            user.google_uid = google_uid
            db.commit()
            db.refresh(user)
        token = AuthService.create_access_token(user.id)
        return TokenResponse(access_token=token, user=user)

    # No existing account. Only the Register page sends role/grade/subject/terms_accepted, so a
    # Login-page Google click on an unrecognized account fails here rather than silently
    # signing someone up — same "don't create accounts from Login" rule email/password login()
    # already follows.
    role = (request.role or "").lower()
    if role not in ("teacher", "student"):
        raise HTTPException(status_code=404, detail="No account found for this Google email. Please register first.")
    if not email:
        raise HTTPException(status_code=400, detail="Your Google account has no email to register with.")
    if role == "student" and not (request.grade or "").strip():
        raise HTTPException(status_code=400, detail="grade is required for student accounts.")
    if role == "teacher" and not (request.subject or "").strip():
        raise HTTPException(status_code=400, detail="subject is required for teacher accounts.")
    if not request.terms_accepted:
        raise HTTPException(status_code=400, detail="You must accept the Terms & Conditions and Privacy Policy to register.")
    # No separate "does this email already exist" check needed here — the lookup at the top of
    # this function already queried by this exact email and would have returned it above if so.

    user = models.User(
        full_name=(claims.get("name") or email.split("@")[0]).replace("<", "").replace(">", "").strip()[:100] or "User",
        email=email,
        hashed_password=None,  # Google-auth-only account, no local password
        role=role,
        grade=request.grade.strip() if role == "student" else None,
        subject=request.subject.strip() if role == "teacher" else None,
        google_uid=google_uid,
        terms_accepted=True,
        terms_accepted_at=datetime.utcnow(),
        terms_version=TERMS_VERSION,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    token = AuthService.create_access_token(user.id)
    return TokenResponse(access_token=token, user=user)


@router.get("/auth/me", response_model=AuthUserOut)
def get_me(current_user: models.User = Depends(get_current_user)):
    return current_user


@router.put("/auth/me", response_model=AuthUserOut)
def update_me(request: ProfileUpdateRequest, current_user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Profile page's editable-fields save. Role and email are intentionally not editable here —
    role drives grade/subject validation at registration and email is the login identity."""
    if request.full_name is not None:
        name = request.full_name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Name cannot be empty.")
        current_user.full_name = name
    if request.grade is not None and current_user.role == "student":
        current_user.grade = request.grade.strip() or None
    if request.subject is not None and current_user.role == "teacher":
        current_user.subject = request.subject.strip() or None
    db.commit()
    db.refresh(current_user)
    return current_user


@router.get("/users/me/exams", response_model=List[OwnedExamOut])
def get_my_exams(current_user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    exams = (
        db.query(models.Exam)
        .filter(models.Exam.user_id == current_user.id)
        .order_by(models.Exam.created_at.desc())
        .all()
    )
    return [
        OwnedExamOut(
            id=e.id, title=e.title, subject=e.subject, date=e.date,
            total_marks=e.total_marks, created_at=e.created_at,
            question_count=len(e.questions_data or []),
        )
        for e in exams
    ]
