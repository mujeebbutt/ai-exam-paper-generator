# 🧠 AI Exam Paper Generator

An AI-powered web application that generates structured exam papers from academic documents using Retrieval-Augmented Generation (RAG).

## 🚀 Features

* 📄 Upload PDF / Notes for context-based question generation
* 🧠 RAG-based system to reduce hallucination and improve accuracy
* ✏️ Generate MCQs, Short, and Long questions
* 🎯 Difficulty control (Easy, Medium, Hard)
* 🏷️ Cognitive tagging (Remember, Apply, etc.)
* 📥 Export exam papers as PDF and DOCX
* 🏫 Custom institutional branding support
* 🎨 Modern glassmorphism UI (dark theme)

## 🛠️ Tech Stack

* Frontend: HTML, CSS, JavaScript
* Backend: FastAPI (Python)
* AI: Google Gemini API
* Document Processing: OCR + Text Extraction
* Architecture: RAG (Retrieval-Augmented Generation)

## 📸 Screenshots

(Add your UI screenshots here)

## 🧰 Setup and Run

Requires Python 3.11 (developed and tested on 3.11).

```bash
# 1. Create and activate a virtual environment (from the project root)
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # macOS / Linux

# 2. Install dependencies
pip install -r requirements.txt

# 3. Configure environment variables
copy backend\.env.example backend\.env      # Windows
# cp backend/.env.example backend/.env      # macOS / Linux
# then edit backend/.env and set GEMINI_API_KEY
# (or set MOCK_MODE=true to try the app without a Gemini key)

# 4. Run the server
cd backend
python -m uvicorn main:app --port 8000
```

Then open http://127.0.0.1:8000 in your browser (the backend also serves the frontend).

## ⚙️ How to Run

```bash
git clone https://github.com/your-username/ai-exam-generator.git
cd ai-exam-generator
```

### Backend

```bash
cd backend
pip install -r requirements.txt
uvicorn main:app --reload
```

### Frontend

Open index.html or run with live server

## 🚀 Production notes (single uvicorn worker behind nginx)

Environment variables the relaunch changes rely on:

| Variable | Default | Purpose |
|---|---|---|
| `ENVIRONMENT` | `development` | `production` refuses to start without a real `JWT_SECRET_KEY` and turns off `/docs`, `/redoc`, `/openapi.json` |
| `JWT_SECRET_KEY` | _(none)_ | Long random string, e.g. `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `GENERATION_DAILY_LIMIT` | `20` | Generations per user per UTC day |
| `GENERATION_COOLDOWN_SECONDS` | `5` | Minimum gap between a user's generations |
| `MAX_UPLOAD_MB` | `20` | Per-file upload cap (also set nginx `client_max_body_size` a bit higher) |
| `UPLOAD_DIR` | `backend/uploads` | Where uploads are stored |

Run uvicorn with `--proxy-headers --forwarded-allow-ips=127.0.0.1` so the login rate limit sees real client IPs.
Rate limits and generation counters live in memory, so keep **one** worker (or move them to Redis before scaling out).

Schema changes (share codes, practice mode, grading counter, unique answer index) are applied automatically at
startup by `backend/db/schema_upgrade.py` on SQLite and Postgres; existing exams get a share code and keep
one-attempt-per-student. The `.sql` files in `backend/db/migrations/` are the manual equivalents.

Students open an exam through the teacher's **Copy student link** (Library). The link carries the exam's share
code in the URL fragment (`/#take=<id>.<code>`); the exam owner never needs a code. By default each student gets
one attempt; the owner can allow more with `PUT /api/exams/{id}/practice-mode` `{"practice_mode": true}`.

PDF export needs `fpdf2` + `uharfbuzz` (in requirements) and the fonts in `backend/fonts` (Noto, SIL OFL).
Remove any old `fpdf` package first: `pip uninstall fpdf && pip install -r requirements.txt`.

Tests: `cd backend && pip install pytest httpx && python -m pytest` (offline: temp SQLite, stubbed Gemini).

## 📌 Future Improvements

* Answer key export
* User authentication
* Save & manage exam history
* Multi-language support

## 👨‍💻 Author

Mujeeb ur Rehman
