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

## 📌 Future Improvements

* Answer key export
* User authentication
* Save & manage exam history
* Multi-language support

## 👨‍💻 Author

Mujeeb ur Rehman
