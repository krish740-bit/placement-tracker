# Placement Tracker

**Live Demo:** [Placement Tracker on Render](https://placement-tracker-s7dc.onrender.com/)  
*Note: Hosted on Render's Free tier — initial load may take ~1 minute to wake up after 15 minutes of inactivity. Use **Try Demo Account** on the login page for an instant isolated sandbox.*

[![CI](https://github.com/krish740-bit/placement-tracker/actions/workflows/ci.yml/badge.svg)](https://github.com/krish740-bit/placement-tracker/actions/workflows/ci.yml)

A full-stack Django web application that helps students organize DSA practice, CS Core subjects, study notes, revision queues, and placement goals — featuring interactive analytics and a context-aware, human-in-the-loop Gemini AI study assistant.

---

## Key Features

- **Structured Curriculum Workspace:** Organize preparation hierarchically across **Subjects**, **Topics**, **Questions** (`Easy` / `Medium` / `Hard`), **Notes**, and **Goals** (general, subject-scoped, or topic-scoped) with full CRUD and strict per-user data isolation.
- **Visual Analytics Dashboard:** Track total subjects, completion percentage, weekly solved velocity, active/completed goals, and Chart.js visualizations for **Subject Mastery** and **Difficulty Breakdown**.
- **Smart Revision Queue:** Automatically prioritizes questions marked for revision by `last_revised_at` ascending with never-revised items (`NULL`) surfaced first, supported by a lightweight **Mark Revised** action.
- **Instant Progressive-Enhancement Toggles:** Toggle Solved, Revision, and Mark Revised status asynchronously via `fetch` + JSON updates without full-page reloads, falling back cleanly to standard CSRF-protected POST forms if JavaScript is unavailable.
- **Search & Multi-Filter Toolbar:** Filter questions inside any topic by substring query (`q`), status (`solved`, `unsolved`, `revision`), and difficulty (`Easy`, `Medium`, `Hard`) while preserving accurate topic-level totals.
- **Context-Aware Human-in-the-Loop Gemini AI Coach:**
  - Floating collapsible drawer (`AI Study Coach`) with starter prompt chips, conversation persistence (`sessionStorage` scoped per authenticated user), and automatic clearing on logout.
  - Injects overall tracker progress and active page context (`dashboard`, `subject`, `topic`, `revision`, `goals`) into Gemini requests with model fallback and friendly error handling.
  - Supports structured confirmation cards for `[ACTION:add_question]` and `[ACTION:mark_revision]` — **explicit user confirmation is always required** before writing to the database, with ambiguity detection across shared topic/question names.
- **Cold-Start & Productivity Tools:**
  - **One-Click Demo Account** (`/login/demo/`) backed by an idempotent `python manage.py seed_demo` command.
  - **One-Click DSA & CS Core Starter Pack** import without creating duplicate subjects, topics, or questions.
  - **Bulk Question Import** (`Title | Link | Difficulty` per line) with per-line validation and import/skip reporting.
  - **CSV Progress Export** (`/export/csv/`) with spreadsheet formula-injection sanitization.

---

## Architecture Overview

- **Thin Views + Service Layer:** Business logic, ORM aggregations (`Count`, `Q`, `F`, `select_related`), analytics payloads, validation helpers, starter-pack seeding, and demo seeding live in [`accounts/services.py`](accounts/services.py) to eliminate N+1 query loops and keep [`accounts/views.py`](accounts/views.py) concise.
- **Relational Data Model:** [`accounts/models.py`](accounts/models.py) models `Subject -> Topic -> Question` alongside `Note` and `Goal`, tracking `difficulty`, `solved_at`, and `last_revised_at`.
- **Unified SaaS Frontend:** [`accounts/templates/accounts/base.html`](accounts/templates/accounts/base.html) and [`accounts/static/accounts/style.css`](accounts/static/accounts/style.css) provide a responsive layout, toast notifications, breadcrumbs, reusable accessible delete confirmation modal, Chart.js dashboard charts, and the collapsible AI drawer.
- **Security Hardening:**
  - XSS-safe chat rendering using `document.createElement` / `textContent` and an entity-escaping markdown formatter (zero untrusted `innerHTML` interpolation), strict `http:`/`https:` URL scheme checks, and programmatic event listeners.
  - CSRF-protected POST-only logout and destructive operations (`delete_subject`, `delete_topic`, `delete_question`, `delete_note`, `delete_goal`).
  - Open-redirect validation via Django's `url_has_allowed_host_and_scheme` on dynamic `next` redirects.
  - Strict JSON type/length validation, ownership checks on every object lookup, server-side exception logging, and CSV formula-injection escaping.

---

## Tech Stack

| Layer | Technology |
| :--- | :--- |
| **Backend** | Python, Django 6.0 |
| **Database** | SQLite (local development) · PostgreSQL via `dj-database-url` & `psycopg2-binary` (production) |
| **AI Integration** | Google GenAI SDK (`google-genai`) with Gemini model fallback |
| **Frontend** | Server-rendered Django Templates, Vanilla JavaScript, CSS3 Design System, Chart.js |
| **Static & WSGI** | WhiteNoise, Gunicorn |
| **CI / Testing** | GitHub Actions, Django `TestCase` suite |

---

## Quickstart (Local Setup)

1. **Clone the repository:**
   ```bash
   git clone https://github.com/krish740-bit/placement-tracker.git
   cd placement-tracker
   ```

2. **Create and activate a virtual environment:**
   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .venv\Scripts\Activate.ps1
   # macOS / Linux:
   source .venv/bin/activate
   ```

3. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

4. **Configure environment variables:**
   Copy `.env.example` to `.env` and add your Gemini API key and secret key:
   ```bash
   cp .env.example .env
   ```

5. **Run migrations & optional demo seed:**
   ```bash
   python manage.py migrate
   python manage.py seed_demo
   ```

6. **Start the development server:**
   ```bash
   python manage.py runserver
   ```
   Visit `http://127.0.0.1:8000/login/` and sign in or click **Try Demo Account**.

---

## Running Checks & Tests

```bash
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test
```

---

## Deployment Guide (Render / Production)

1. Set environment variables in your hosting provider:
   - `SECRET_KEY`: strong random secret string
   - `DEBUG`: `False`
   - `ALLOWED_HOSTS`: comma-separated domain(s), e.g. `your-app.onrender.com`
   - `DATABASE_URL`: PostgreSQL connection string (optional locally; required for persistent production DB)
   - `GEMINI_API_KEY`: Google Gemini API key
2. **Build Command:**
   ```bash
   pip install -r requirements.txt && python manage.py collectstatic --noinput && python manage.py migrate
   ```
3. **Start Command:**
   ```bash
   gunicorn placement_tracker.wsgi:application
   ```
   WhiteNoise is automatically enabled in `placement_tracker/settings.py` to serve collected static assets cleanly.

---

## Screenshots

### Analytics Dashboard
![Analytics dashboard with KPI cards, Subject Mastery & Difficulty charts, and subject grid](docs/screenshots/dashboard.png)

### Topic Workspace
![Topic question list, filters, difficulty badges, and instant AJAX toggles](docs/screenshots/topic-detail.png)

### Smart Revision Queue
![Smart Revision Queue ordered by overdue review status](docs/screenshots/revision-queue.png)

### AI Study Coach Drawer
![Floating AI Study Coach drawer with interactive confirmation cards](docs/screenshots/ai-coach-drawer.png)
