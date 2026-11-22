from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.config import settings
from app.database import SessionLocal
from app.dataset import HumanEvalLoader
from app.interactive_pipeline import InteractivePipeline
from app.llm import OpenAIClient
from app.models import Run, VerificationSession, Attempt
from app.pipeline import BaselinePipeline
from app.sandbox import SandboxExecutor
from app.verified_pipeline import VerifiedPipeline

app = FastAPI(title="Experimental Self-Verifying AI")


class BaselineRequest(BaseModel):
    task_id: str


class InteractiveRequest(BaseModel):
    question: str = Field(min_length=1)
    code: str | None = None
    tests: list[str] | None = None


def _attempt_payload(attempt):
    return {"id": attempt.id, "phase": attempt.phase.value, "attempt_index": attempt.attempt_index,
            "candidate_code": attempt.candidate_code, "passed_visible_tests": attempt.passed_visible_tests,
            "passed_hidden_tests": attempt.passed_hidden_tests, "is_selected": attempt.is_selected,
            "stdout": attempt.stdout, "stderr": attempt.stderr, "error_summary": attempt.error_summary,
            "token_usage": attempt.token_usage, "duration_ms": attempt.duration_ms,
            "created_at": attempt.created_at}


@app.post("/baseline/run")
def baseline_run(request: BaselineRequest):
    try:
        run = BaselinePipeline(OpenAIClient(), SandboxExecutor(), SessionLocal, HumanEvalLoader()).run(request.task_id)
        return {"run_id": run.id, "task_id": run.task_id, "hidden_passed": run.hidden_passed,
                "duration_ms": run.duration_ms, "token_usage": run.token_usage}
    except KeyError:
        raise HTTPException(404, "Unknown task id")
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))


@app.post("/verified/run")
def verified_run(request: BaselineRequest):
    try:
        session = VerifiedPipeline(OpenAIClient(), SandboxExecutor(), SessionLocal, HumanEvalLoader()).run(request.task_id)
        return {"session": {"id": session.id, "task_id": session.task_id, "status": session.status.value,
                            "created_at": session.created_at, "completed_at": session.completed_at},
                "attempts": [_attempt_payload(attempt) for attempt in session.attempts]}
    except KeyError:
        raise HTTPException(404, "Unknown task id")
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(503, str(exc))


@app.get("/tasks/humaneval")
def humaneval_tasks():
    """List task ids from the existing HumanEval cache/loader, never a hardcoded list."""
    try:
        return list(HumanEvalLoader().problems())
    except OSError as exc:
        raise HTTPException(503, f"HumanEval tasks are unavailable: {exc}")


def _evidence_payload(evidence):
    return [{"name": item.name, "passed": item.passed, "error": item.error}
            for item in evidence.tests]


@app.post("/interactive/run")
def interactive_run(request: InteractiveRequest):
    try:
        result = InteractivePipeline(OpenAIClient(), SandboxExecutor(), SessionLocal,
            settings.verification_candidates, settings.max_repair_attempts).run(
                request.question, code=request.code, tests=request.tests)
        session = result.session
        return {"session": {"id": session.id, "source": session.source,
                "status": session.status.value, "question": session.question,
                "oracle_kind": session.oracle_kind, "oracle_tests": result.oracle_tests,
                "canonical_function_name": result.canonical_function_name,
                "canonical_name_note": result.canonical_name_note,
                "created_at": session.created_at, "completed_at": session.completed_at},
                "attempts": [_attempt_payload(attempt) for attempt in session.attempts],
                "candidate_test_results": [_evidence_payload(evidence)
                    for evidence in result.candidate_evidences],
                "selected_test_results": _evidence_payload(result.selected_evidence),
                "repair_test_results": [_evidence_payload(evidence)
                    for evidence in result.repair_evidences]}
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(503, str(exc))


@app.get("/api/sessions")
def api_sessions(limit: int = 50, source: str | None = None):
    """Return recent verification sessions for the history view."""
    try:
        with SessionLocal() as db:
            q = db.query(VerificationSession).order_by(VerificationSession.id.desc())
            if source:
                q = q.filter(VerificationSession.source == source)
            sessions = q.limit(limit).all()
            result = []
            for s in sessions:
                attempts = db.query(Attempt).filter(Attempt.session_id == s.id).all()
                result.append({
                    "id": s.id,
                    "task_id": s.task_id,
                    "source": s.source,
                    "question": s.question,
                    "oracle_kind": s.oracle_kind,
                    "status": s.status.value,
                    "created_at": s.created_at.isoformat() if s.created_at else None,
                    "completed_at": s.completed_at.isoformat() if s.completed_at else None,
                    "attempt_count": len(attempts),
                    "candidate_count": sum(1 for a in attempts if a.phase.value == "candidate"),
                    "repair_count": sum(1 for a in attempts if a.phase.value == "repair"),
                    "selected_code": next((a.candidate_code for a in attempts if a.is_selected), None),
                })
            runs = db.query(Run).order_by(Run.id.desc()).limit(limit).all()
            baseline_result = [{
                "id": r.id,
                "task_id": r.task_id,
                "mode": r.mode.value,
                "hidden_passed": r.hidden_passed,
                "duration_ms": r.duration_ms,
                "token_usage": r.token_usage,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            } for r in runs]
            return {"sessions": result, "baseline_runs": baseline_result}
    except Exception as exc:
        raise HTTPException(503, str(exc))


@app.get("/api/status")
def api_status():
    """System health check for the status page."""
    import subprocess
    db_ok = False
    try:
        with SessionLocal() as db:
            db.execute(__import__('sqlalchemy').text("SELECT 1"))
            db_ok = True
    except Exception:
        pass

    docker_ok = False
    docker_version = None
    try:
        r = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            docker_ok = True
            docker_version = r.stdout.strip()
    except Exception:
        pass

    humaneval_ok = False
    task_count = 0
    try:
        tasks = list(HumanEvalLoader().problems())
        humaneval_ok = len(tasks) > 0
        task_count = len(tasks)
    except Exception:
        pass

    llm_configured = bool(settings.llm_api_key)

    return {
        "database": {"ok": db_ok, "url_prefix": settings.database_url[:30] + "…"},
        "docker": {"ok": docker_ok, "version": docker_version, "image": settings.sandbox_image},
        "humaneval": {"ok": humaneval_ok, "task_count": task_count},
        "llm": {"ok": llm_configured, "model": settings.llm_model,
                "base_url": settings.llm_base_url},
        "pipeline": {
            "verification_candidates": settings.verification_candidates,
            "max_repair_attempts": settings.max_repair_attempts,
        }
    }


# ---------------------------------------------------------------------------
# UI — BrandShield Editorial Cyber-Intelligence Design System
# ---------------------------------------------------------------------------

DESIGN_SYSTEM_CSS = '''<style>
/* ── Reset & Core Tokens ────────────────────────────────────────────── */
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

:root {
  /* Editorial Cyber-Intelligence Palette: Near-black and charcoal */
  --bg:             #06080b;
  --bg-grid:         rgba(255, 255, 255, 0.016);
  --surface-0:      #090c12;
  --surface-1:      #0d1119;
  --surface-2:      #111622;
  --surface-3:      #161d2c;
  --surface-4:      #1c2538;

  /* Typography Colors */
  --text-primary:   #f1f5f9;
  --text-secondary: #94a3b8;
  --text-muted:     #64748b;
  --text-dim:       #475569;
  --text-code:      #e2e8f0;

  /* BrandShield Accents: Muted Teal, Amber Warnings, Red Critical */
  --accent:         #14b8a6;
  --accent-dim:     #0d9488;
  --accent-bright:  #2dd4bf;
  --accent-glow:    rgba(20, 184, 166, 0.22);
  --accent-subtle:  rgba(20, 184, 166, 0.07);
  --accent-border:  rgba(20, 184, 166, 0.32);

  --warning:        #f59e0b;
  --warning-dim:    #d97706;
  --warning-bg:     rgba(245, 158, 11, 0.07);
  --warning-border: rgba(245, 158, 11, 0.28);

  --danger:         #f43f5e;
  --danger-dim:     #e11d48;
  --danger-bg:      rgba(244, 63, 94, 0.07);
  --danger-border:  rgba(244, 63, 94, 0.28);

  --success:        #10b981;
  --success-bg:     rgba(16, 185, 129, 0.07);
  --success-border: rgba(16, 185, 129, 0.28);

  /* Thin borders & dividers */
  --border:         #18202d;
  --border-subtle:  rgba(255, 255, 255, 0.06);
  --border-active:  rgba(20, 184, 166, 0.45);

  /* Layout Dimensions */
  --sidebar-w:      214px;
  --topbar-h:       50px;
  --radius-xs:      2px;
  --radius-sm:      3px;
  --radius:         4px;

  /* Fonts */
  --font-serif:     'Newsreader', Georgia, 'Times New Roman', serif;
  --font-sans:      'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  --font-mono:      'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}

html {
  font-size: 14px;
  background-color: var(--bg);
}

body {
  font-family: var(--font-sans);
  background-color: var(--bg);
  background-image:
    linear-gradient(var(--bg-grid) 1px, transparent 1px),
    linear-gradient(90deg, var(--bg-grid) 1px, transparent 1px);
  background-size: 36px 36px;
  color: var(--text-primary);
  line-height: 1.55;
  min-height: 100vh;
  display: flex;
  -webkit-font-smoothing: antialiased;
}

/* ── Narrow Sidebar with Connected Navigation Indicators ───────────── */
.sidebar {
  width: var(--sidebar-w);
  min-height: 100vh;
  background: var(--surface-0);
  border-right: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  position: fixed;
  top: 0; left: 0;
  z-index: 100;
  overflow-y: auto;
  flex-shrink: 0;
}

.sidebar-brand {
  padding: 1.15rem 1.1rem 1rem;
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  gap: 0.65rem;
  text-decoration: none;
  color: var(--text-primary);
}

.sidebar-emblem {
  width: 22px; height: 22px;
  border: 1px solid var(--accent);
  border-radius: var(--radius-xs);
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--accent);
  font-family: var(--font-mono);
  font-size: 11px;
  font-weight: 700;
  background: var(--accent-subtle);
  box-shadow: 0 0 10px var(--accent-glow);
  flex-shrink: 0;
}

.sidebar-brand-name {
  font-family: var(--font-mono);
  font-size: 0.72rem;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--text-primary);
  line-height: 1.2;
}

.sidebar-brand-sub {
  font-family: var(--font-mono);
  font-size: 0.58rem;
  color: var(--text-muted);
  letter-spacing: 0.12em;
  text-transform: uppercase;
}

.sidebar-section {
  padding: 1.25rem 0 0.5rem;
}

.sidebar-section-label {
  font-family: var(--font-mono);
  font-size: 0.58rem;
  font-weight: 700;
  letter-spacing: 0.16em;
  text-transform: uppercase;
  color: var(--text-dim);
  padding: 0 1.25rem 0.6rem;
  display: flex;
  align-items: center;
  gap: 0.4rem;
}

/* Connected navigation tree line */
.sidebar-nav {
  position: relative;
  display: flex;
  flex-direction: column;
}

.sidebar-nav::before {
  content: '';
  position: absolute;
  left: 20px;
  top: 6px;
  bottom: 8px;
  width: 1px;
  background: var(--border);
  z-index: 1;
}

.sidebar-link {
  position: relative;
  display: flex;
  align-items: center;
  padding: 0.46rem 1rem 0.46rem 2.35rem;
  font-size: 0.76rem;
  font-weight: 500;
  color: var(--text-secondary);
  text-decoration: none;
  transition: all 0.12s ease;
  white-space: nowrap;
  z-index: 2;
}

/* Connected node dot */
.sidebar-link::before {
  content: '';
  position: absolute;
  left: 17.5px;
  top: 50%;
  transform: translateY(-50%);
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--surface-0);
  border: 1px solid var(--text-dim);
  transition: all 0.15s ease;
  z-index: 3;
}

/* Connector branch */
.sidebar-link::after {
  content: '';
  position: absolute;
  left: 20px;
  top: 50%;
  width: 8px;
  height: 1px;
  background: var(--border);
  z-index: 2;
  transition: background 0.15s ease;
}

.sidebar-link:hover {
  color: var(--text-primary);
  background: rgba(255, 255, 255, 0.02);
}

.sidebar-link:hover::before {
  border-color: var(--accent);
}

.sidebar-link.active {
  color: var(--text-primary);
  background: var(--accent-subtle);
}

.sidebar-link.active::before {
  background: var(--accent);
  border-color: var(--accent);
  box-shadow: 0 0 8px var(--accent);
}

.sidebar-link.active::after {
  background: var(--accent);
}

.sidebar-link-index {
  font-family: var(--font-mono);
  font-size: 0.6rem;
  color: var(--text-dim);
  margin-right: 0.45rem;
  letter-spacing: 0.05em;
}

.sidebar-link.active .sidebar-link-index {
  color: var(--accent);
}

.sidebar-footer {
  margin-top: auto;
  padding: 0.9rem 1.1rem;
  border-top: 1px solid var(--border);
  font-family: var(--font-mono);
  font-size: 0.62rem;
  color: var(--text-dim);
  display: flex;
  flex-direction: column;
  gap: 0.25rem;
}

.sidebar-footer-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.telemetry-dot {
  width: 5px; height: 5px;
  border-radius: 50%;
  background: var(--accent);
  box-shadow: 0 0 6px var(--accent);
  display: inline-block;
  margin-right: 4px;
}

/* ── Main Layout & Top Navigation ──────────────────────────────────── */
.main-wrapper {
  margin-left: var(--sidebar-w);
  flex: 1;
  display: flex;
  flex-direction: column;
  min-height: 100vh;
}

.topbar {
  height: var(--topbar-h);
  background: rgba(9, 12, 18, 0.88);
  backdrop-filter: blur(8px);
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  padding: 0 1.5rem;
  gap: 1rem;
  position: sticky;
  top: 0;
  z-index: 90;
}

.topbar-meta {
  font-family: var(--font-mono);
  font-size: 0.65rem;
  color: var(--text-dim);
  display: flex;
  align-items: center;
  gap: 0.5rem;
  text-transform: uppercase;
  letter-spacing: 0.1em;
}

.topbar-meta span { color: var(--text-secondary); }

.topbar-spacer { flex: 1; }

.topbar-badge {
  font-family: var(--font-mono);
  font-size: 0.6rem;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.1em;
  padding: 0.15rem 0.55rem;
  background: var(--surface-2);
  border: 1px solid var(--border);
  color: var(--accent);
  border-radius: var(--radius-xs);
}

.page-content {
  flex: 1;
  padding: 1.5rem;
  max-width: 1240px;
  width: 100%;
}

/* ── Editorial Headings & Typography ───────────────────────────────── */
.editorial-title {
  font-family: var(--font-serif);
  font-size: 2.15rem;
  font-weight: 400;
  letter-spacing: -0.018em;
  color: var(--text-primary);
  line-height: 1.18;
}

.editorial-headline {
  font-family: var(--font-serif);
  font-size: 1.35rem;
  font-weight: 400;
  letter-spacing: -0.015em;
  color: var(--text-primary);
  line-height: 1.3;
}

.page-title {
  font-family: var(--font-serif);
  font-size: 1.55rem;
  font-weight: 400;
  letter-spacing: -0.015em;
  color: var(--text-primary);
  line-height: 1.25;
}

.page-subtitle {
  font-size: 0.8rem;
  color: var(--text-secondary);
  margin-top: 0.25rem;
  line-height: 1.5;
}

.section-title {
  font-family: var(--font-mono);
  font-size: 0.625rem;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.15em;
  color: var(--text-muted);
  display: flex;
  align-items: center;
  gap: 0.75rem;
  margin-bottom: 0.75rem;
}

.section-title::after {
  content: '';
  flex: 1;
  height: 1px;
  background: var(--border-subtle);
}

.meta-code {
  font-family: var(--font-mono);
  font-size: 0.68rem;
  letter-spacing: 0.05em;
}

/* ── Large Numerical Metrics ───────────────────────────────────────── */
.stat-grid {
  display: grid;
  gap: 0.85rem;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
}

.stat-card {
  background: var(--surface-1);
  border: 1px solid var(--border);
  border-radius: var(--radius-xs);
  padding: 1rem 1.15rem;
  display: flex;
  flex-direction: column;
  gap: 0.25rem;
  position: relative;
  overflow: hidden;
}

.stat-card::after {
  content: '';
  position: absolute;
  top: 0; left: 0; width: 2px; height: 100%;
  background: transparent;
  transition: background 0.15s;
}

.stat-card:hover::after {
  background: var(--accent);
}

.stat-label {
  font-family: var(--font-mono);
  font-size: 0.6rem;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.14em;
  color: var(--text-muted);
}

.stat-value {
  font-family: var(--font-serif);
  font-size: 2.25rem;
  font-weight: 400;
  letter-spacing: -0.02em;
  line-height: 1.05;
  color: var(--text-primary);
  font-feature-settings: 'tnum' 1;
}

.stat-sub {
  font-family: var(--font-mono);
  font-size: 0.65rem;
  color: var(--text-secondary);
}

.stat-accent .stat-value { color: var(--accent-bright); }
.stat-success .stat-value { color: var(--success); }
.stat-warning .stat-value { color: var(--warning); }
.stat-danger  .stat-value { color: var(--danger); }

/* ── Thin Panels & Restrained Dividers ─────────────────────────────── */
.panel {
  background: var(--surface-1);
  border: 1px solid var(--border);
  border-radius: var(--radius-xs);
  position: relative;
}

.panel-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0.75rem 1rem;
  border-bottom: 1px solid var(--border);
  background: var(--surface-0);
  gap: 0.75rem;
}

.panel-title {
  font-family: var(--font-mono);
  font-size: 0.7rem;
  font-weight: 700;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: var(--text-primary);
  display: flex;
  align-items: center;
  gap: 0.5rem;
}

.panel-body { padding: 1rem; }

.panel-footer {
  padding: 0.65rem 1rem;
  border-top: 1px solid var(--border);
  background: var(--surface-0);
  font-size: 0.7rem;
  color: var(--text-muted);
}

/* ── Cyber-Intelligence Badges & Indicators ────────────────────────── */
.badge {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  padding: 0.15rem 0.5rem;
  border-radius: var(--radius-xs);
  font-family: var(--font-mono);
  font-size: 0.625rem;
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  border: 1px solid;
  line-height: 1.3;
}

.badge-accent  { background: var(--accent-subtle); color: var(--accent-bright); border-color: var(--accent-border); }
.badge-warning { background: var(--warning-bg);    color: var(--warning);       border-color: var(--warning-border); }
.badge-danger  { background: var(--danger-bg);     color: var(--danger);        border-color: var(--danger-border);  }
.badge-success { background: var(--success-bg);    color: var(--success);       border-color: var(--success-border); }
.badge-muted   { background: var(--surface-2);     color: var(--text-secondary); border-color: var(--border); }

/* ── Technical Buttons ─────────────────────────────────────────────── */
.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.45rem;
  padding: 0.46rem 0.95rem;
  border-radius: var(--radius-xs);
  font-family: var(--font-mono);
  font-size: 0.72rem;
  font-weight: 600;
  letter-spacing: 0.06em;
  text-transform: uppercase;
  cursor: pointer;
  border: 1px solid transparent;
  text-decoration: none;
  transition: all 0.12s ease;
  white-space: nowrap;
}

.btn:disabled { opacity: 0.35; cursor: not-allowed; }

.btn-primary {
  background: var(--accent);
  color: #030807;
  border-color: var(--accent);
  box-shadow: 0 0 12px var(--accent-glow);
}

.btn-primary:hover:not(:disabled) {
  background: var(--accent-bright);
  box-shadow: 0 0 18px var(--accent-glow);
}

.btn-secondary {
  background: var(--surface-2);
  color: var(--text-secondary);
  border-color: var(--border);
}

.btn-secondary:hover:not(:disabled) {
  background: var(--surface-3);
  border-color: var(--border-active);
  color: var(--text-primary);
}

.btn-ghost {
  background: transparent;
  color: var(--text-muted);
  border-color: transparent;
}

.btn-ghost:hover:not(:disabled) {
  background: var(--surface-2);
  color: var(--text-primary);
}

.btn-sm { padding: 0.25rem 0.6rem; font-size: 0.65rem; }
.btn-lg { padding: 0.6rem 1.25rem; font-size: 0.78rem; }

/* ── Forms & Editor Inputs ─────────────────────────────────────────── */
.form-group { display: flex; flex-direction: column; gap: 0.35rem; margin-bottom: 0.85rem; }

.form-label {
  font-family: var(--font-mono);
  font-size: 0.625rem;
  font-weight: 700;
  letter-spacing: 0.12em;
  color: var(--text-secondary);
  text-transform: uppercase;
}

.form-input, .form-select, .form-textarea {
  background: var(--surface-0);
  border: 1px solid var(--border);
  border-radius: var(--radius-xs);
  color: var(--text-primary);
  font-family: var(--font-mono);
  font-size: 0.78rem;
  padding: 0.55rem 0.75rem;
  width: 100%;
  outline: none;
  transition: border-color 0.15s, box-shadow 0.15s;
}

.form-input:focus, .form-select:focus, .form-textarea:focus {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--accent-subtle);
}

.form-input::placeholder, .form-textarea::placeholder { color: var(--text-dim); }

.form-textarea {
  line-height: 1.5;
  resize: vertical;
  min-height: 85px;
}

.form-select {
  cursor: pointer;
  appearance: none;
  background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='10' viewBox='0 0 12 12'%3E%3Cpath fill='%2364748b' d='M6 8L1 3h10z'/%3E%3C/svg%3E");
  background-repeat: no-repeat;
  background-position: right 0.75rem center;
  padding-right: 2rem;
}

.form-hint {
  font-family: var(--font-mono);
  font-size: 0.62rem;
  color: var(--text-dim);
}

/* ── Code Blocks ───────────────────────────────────────────────────── */
.code-wrap {
  position: relative;
  margin: 0.5rem 0;
  border: 1px solid var(--border);
  border-radius: var(--radius-xs);
  overflow: hidden;
}

.code-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  background: var(--surface-0);
  border-bottom: 1px solid var(--border);
  padding: 0.35rem 0.75rem;
  font-family: var(--font-mono);
  font-size: 0.65rem;
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--text-dim);
}

.code-block {
  background: #040507;
  font-family: var(--font-mono);
  font-size: 0.74rem;
  line-height: 1.6;
  color: var(--text-code);
  padding: 0.85rem 1rem;
  overflow: auto;
  max-height: 380px;
  white-space: pre-wrap;
  word-break: break-word;
}

/* ── Clean Technical Data Tables ───────────────────────────────────── */
.data-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.75rem;
}

.data-table th {
  font-family: var(--font-mono);
  font-size: 0.6rem;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.14em;
  color: var(--text-muted);
  padding: 0.6rem 0.85rem;
  text-align: left;
  border-bottom: 1px solid var(--border);
  background: var(--surface-0);
  white-space: nowrap;
}

.data-table td {
  padding: 0.55rem 0.85rem;
  border-bottom: 1px solid var(--border-subtle);
  color: var(--text-secondary);
  vertical-align: middle;
}

.data-table tr:hover td {
  background: rgba(255, 255, 255, 0.018);
  color: var(--text-primary);
}

.data-table .cell-code {
  font-family: var(--font-mono);
  font-size: 0.7rem;
  color: var(--accent-bright);
}

.data-table .cell-primary {
  color: var(--text-primary);
  font-weight: 500;
}

/* ── Tabs ──────────────────────────────────────────────────────────── */
.tabs {
  display: flex;
  gap: 0;
  border-bottom: 1px solid var(--border);
  margin-bottom: 1rem;
}

.tab-btn {
  padding: 0.55rem 0.9rem;
  font-family: var(--font-mono);
  font-size: 0.7rem;
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--text-muted);
  background: none;
  border: none;
  border-bottom: 2px solid transparent;
  cursor: pointer;
  transition: all 0.12s;
  white-space: nowrap;
}

.tab-btn:hover { color: var(--text-primary); }

.tab-btn.active {
  color: var(--accent-bright);
  border-bottom-color: var(--accent);
}

.tab-panel { display: none; }
.tab-panel.active { display: block; }

/* ── Candidate Spectrum Grid ───────────────────────────────────────── */
.candidate-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(290px, 1fr));
  gap: 0.85rem;
  margin: 0.75rem 0;
}

.candidate-card {
  background: var(--surface-1);
  border: 1px solid var(--border);
  border-radius: var(--radius-xs);
  display: flex;
  flex-direction: column;
  transition: border-color 0.15s;
  position: relative;
  overflow: hidden;
}

.candidate-card:hover { border-color: var(--border-active); }

.candidate-card.selected {
  border-color: var(--accent);
  box-shadow: 0 0 0 1px var(--accent-dim);
}

.candidate-card.passed { border-left: 3px solid var(--success); }
.candidate-card.failed { border-left: 3px solid var(--danger); }

.candidate-card-header {
  padding: 0.6rem 0.85rem;
  background: var(--surface-0);
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
}

.candidate-card-title {
  font-family: var(--font-mono);
  font-size: 0.72rem;
  font-weight: 700;
  letter-spacing: 0.06em;
  text-transform: uppercase;
  color: var(--text-primary);
}

.candidate-card-body {
  padding: 0.75rem;
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 0.45rem;
}

.candidate-meta {
  font-family: var(--font-mono);
  font-size: 0.65rem;
  color: var(--text-muted);
}

.candidate-code {
  font-size: 0.72rem;
  max-height: 200px;
}

/* ── Test Result Evidence List ─────────────────────────────────────── */
.test-list { display: flex; flex-direction: column; gap: 2px; margin: 0.4rem 0; }

.test-row {
  display: flex;
  align-items: flex-start;
  gap: 0.5rem;
  padding: 0.35rem 0.55rem;
  font-size: 0.72rem;
  font-family: var(--font-mono);
  background: var(--surface-0);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-xs);
}

.test-row.pass { border-left: 2px solid var(--success); }
.test-row.fail { border-left: 2px solid var(--danger); background: var(--danger-bg); }

.test-icon { flex-shrink: 0; font-weight: 700; }
.test-row.pass .test-icon { color: var(--success); }
.test-row.fail .test-icon { color: var(--danger); }

.test-name { flex: 1; color: var(--text-secondary); word-break: break-all; }
.test-row.pass .test-name { color: var(--text-primary); }
.test-row.fail .test-name { color: var(--danger); }

.test-error {
  margin-top: 0.2rem;
  font-size: 0.68rem;
  color: var(--danger);
  opacity: 0.9;
}

/* ── Oracle Distinctions ───────────────────────────────────────────── */
.oracle-banner {
  display: flex;
  align-items: center;
  gap: 0.6rem;
  padding: 0.55rem 0.85rem;
  border-radius: var(--radius-xs);
  font-family: var(--font-mono);
  font-size: 0.72rem;
  letter-spacing: 0.04em;
  margin: 0.5rem 0;
  border: 1px solid;
}

.oracle-banner.ground-truth {
  background: var(--accent-subtle);
  border-color: var(--accent-border);
  color: var(--accent-bright);
}

.oracle-banner.consistency {
  background: var(--warning-bg);
  border-color: var(--warning-border);
  color: var(--warning);
}

/* ── Intelligence Alerts & Diagnostics ─────────────────────────────── */
.alert {
  display: flex;
  align-items: flex-start;
  gap: 0.75rem;
  padding: 0.75rem 1rem;
  border-radius: var(--radius-xs);
  border: 1px solid;
  font-size: 0.78rem;
}

.alert-title {
  font-family: var(--font-mono);
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  margin-bottom: 0.15rem;
  font-size: 0.72rem;
}

.alert-success { background: var(--success-bg); border-color: var(--success-border); color: var(--success); }
.alert-danger  { background: var(--danger-bg);  border-color: var(--danger-border);  color: var(--danger); }
.alert-warning { background: var(--warning-bg); border-color: var(--warning-border); color: var(--warning); }
.alert-info    { background: var(--surface-2);  border-color: var(--border);         color: var(--text-secondary); }

/* ── Skeletons & Progress Indicator ────────────────────────────────── */
@keyframes shimmerPulse {
  0%   { opacity: 0.45; }
  50%  { opacity: 0.85; }
  100% { opacity: 0.45; }
}

.skeleton {
  background: var(--surface-2);
  border-radius: var(--radius-xs);
  animation: shimmerPulse 1.6s infinite ease-in-out;
}

.skeleton-line { height: 0.75rem; margin: 0.35rem 0; }
.skeleton-box  { min-height: 120px; }

.spinner {
  display: inline-block;
  width: 12px; height: 12px;
  border: 2px solid var(--surface-3);
  border-top-color: var(--accent);
  border-radius: 50%;
  animation: spin 0.75s linear infinite;
}
@keyframes spin { to { transform: rotate(360deg); } }

/* ── BrandShield Overview Hero ─────────────────────────────────────── */
.editorial-hero {
  border: 1px solid var(--border);
  background: var(--surface-1);
  padding: 1.75rem 2rem;
  margin-bottom: 1.5rem;
  position: relative;
  border-radius: var(--radius-xs);
}

.editorial-hero::before {
  content: '';
  position: absolute;
  top: 0; left: 0; right: 0; height: 1px;
  background: linear-gradient(90deg, var(--accent) 0%, transparent 60%);
}

.hero-meta-row {
  display: flex;
  align-items: center;
  gap: 0.75rem;
  margin-bottom: 0.65rem;
}

.hero-meta-badge {
  font-family: var(--font-mono);
  font-size: 0.6rem;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.16em;
  color: var(--accent);
}

.hero-desc {
  font-size: 0.86rem;
  color: var(--text-secondary);
  line-height: 1.65;
  max-width: 64ch;
  margin-top: 0.6rem;
  margin-bottom: 1.25rem;
}

.pipeline-cards {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 0.85rem;
  margin-bottom: 1.5rem;
}

.pipeline-card {
  background: var(--surface-1);
  border: 1px solid var(--border);
  border-radius: var(--radius-xs);
  padding: 1.15rem;
  text-decoration: none;
  color: var(--text-primary);
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  transition: all 0.12s ease;
  position: relative;
}

.pipeline-card::before {
  content: '';
  position: absolute;
  left: 0; top: 0; bottom: 0; width: 2px;
  background: transparent;
  transition: background 0.15s;
}

.pipeline-card:hover {
  background: var(--surface-2);
  border-color: var(--border-active);
}

.pipeline-card:hover::before {
  background: var(--accent);
}

.pipeline-card-label {
  font-family: var(--font-mono);
  font-size: 0.6rem;
  font-weight: 700;
  letter-spacing: 0.14em;
  text-transform: uppercase;
  color: var(--text-dim);
}

.pipeline-card-title {
  font-family: var(--font-serif);
  font-size: 1.15rem;
  font-weight: 400;
  letter-spacing: -0.01em;
}

.pipeline-card-desc {
  font-size: 0.76rem;
  color: var(--text-secondary);
  line-height: 1.5;
  flex: 1;
}

.pipeline-card-footer {
  margin-top: 0.4rem;
  font-family: var(--font-mono);
  font-size: 0.65rem;
  color: var(--accent-bright);
  display: flex;
  align-items: center;
  gap: 0.35rem;
}

/* ── Status Telemetry Grid ─────────────────────────────────────────── */
.status-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(270px, 1fr));
  gap: 0.85rem;
}

.status-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 0.4rem 0;
  font-size: 0.74rem;
  border-bottom: 1px solid var(--border-subtle);
}

.status-row:last-child { border-bottom: none; }
.status-row-label { color: var(--text-muted); font-family: var(--font-mono); font-size: 0.68rem; }
.status-row-value { color: var(--text-primary); font-family: var(--font-mono); font-size: 0.72rem; }

/* ── Utility Classes ───────────────────────────────────────────────── */
.flex { display: flex; }
.flex-col { flex-direction: column; }
.items-center { align-items: center; }
.justify-between { justify-content: space-between; }
.gap-xs { gap: 0.25rem; }
.gap-sm { gap: 0.5rem; }
.gap-md { gap: 0.85rem; }
.gap-lg { gap: 1.25rem; }
.mt-xs { margin-top: 0.25rem; }
.mt-sm { margin-top: 0.5rem; }
.mt-md { margin-top: 0.85rem; }
.mt-lg { margin-top: 1.25rem; }
.mb-xs { margin-bottom: 0.25rem; }
.mb-sm { margin-bottom: 0.5rem; }
.mb-md { margin-bottom: 0.85rem; }
.text-muted { color: var(--text-secondary); }
.text-dim { color: var(--text-dim); }
.text-sm { font-size: 0.78rem; }
.text-xs { font-size: 0.7rem; }
.font-mono { font-family: var(--font-mono); }
.truncate { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.w-full { width: 100%; }
.divider { border: none; border-top: 1px solid var(--border); margin: 0.85rem 0; }
.scroll-x { overflow-x: auto; }

.empty-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 0.6rem;
  padding: 3rem 1.5rem;
  text-align: center;
  color: var(--text-dim);
  font-family: var(--font-mono);
  font-size: 0.75rem;
}

.empty-state-icon { font-size: 1.5rem; opacity: 0.4; }

.mobile-menu-btn {
  display: none;
  align-items: center;
  justify-content: center;
  width: 28px; height: 28px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-xs);
  color: var(--text-secondary);
  cursor: pointer;
  font-size: 0.9rem;
}

.sidebar-overlay {
  display: none;
  position: fixed; inset: 0;
  background: rgba(0, 0, 0, 0.75);
  z-index: 99;
}
.sidebar-overlay.open { display: block; }

@media (max-width: 768px) {
  .sidebar { transform: translateX(-100%); transition: transform 0.2s ease; }
  .sidebar.open { transform: translateX(0); }
  .main-wrapper { margin-left: 0; }
  .mobile-menu-btn { display: flex !important; }
  .candidate-grid { grid-template-columns: 1fr; }
  .stat-grid { grid-template-columns: repeat(2, 1fr); }
  .page-content { padding: 1rem; }
}
</style>'''

SHARED_JS = '''<script>
// ── Utilities ────────────────────────────────────────────────────────────
const esc = v => String(v ?? '').replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
const errMsg = d => Array.isArray(d) ? d.map(i => i?.msg || String(i)).join('; ') : (typeof d === 'string' ? d : 'Request failed.');
const fmtMs = ms => ms == null ? '—' : ms < 1000 ? `${Math.round(ms)} ms` : `${(ms/1000).toFixed(2)} s`;
const fmtDate = s => s ? new Date(s).toLocaleString() : '—';
const ago = s => {
  if (!s) return '—';
  const d = Date.now() - new Date(s);
  if (d < 60000) return 'just now';
  if (d < 3600000) return `${Math.round(d/60000)}m ago`;
  if (d < 86400000) return `${Math.round(d/3600000)}h ago`;
  return `${Math.round(d/86400000)}d ago`;
};

// ── Mobile Sidebar Controls ──────────────────────────────────────────────
const sidebar = document.querySelector('.sidebar');
const overlay = document.querySelector('.sidebar-overlay');
const mobileBtn = document.querySelector('.mobile-menu-btn');
function openSidebar() { sidebar?.classList.add('open'); overlay?.classList.add('open'); }
function closeSidebar() { sidebar?.classList.remove('open'); overlay?.classList.remove('open'); }
mobileBtn?.addEventListener('click', openSidebar);
overlay?.addEventListener('click', closeSidebar);

// ── Tabs Initializer ─────────────────────────────────────────────────────
function initTabs(container) {
  const root = container || document;
  root.querySelectorAll('.tabs').forEach(tabs => {
    tabs.querySelectorAll('.tab-btn').forEach(btn => {
      btn.addEventListener('click', () => {
        const target = btn.dataset.tab;
        tabs.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b === btn));
        root.querySelectorAll('.tab-panel[data-tab]').forEach(p => p.classList.toggle('active', p.dataset.tab === target));
      });
    });
  });
}
initTabs();

// ── Status Badges ────────────────────────────────────────────────────────
function statusBadge(status) {
  const map = { succeeded: 'success', exhausted: 'danger', running: 'warning' };
  return `<span class="badge badge-${map[status] || 'muted'}">${esc(status)}</span>`;
}

function passBadge(passed, label) {
  if (passed === null || passed === undefined) return `<span class="badge badge-muted">—</span>`;
  return `<span class="badge badge-${passed ? 'success' : 'danger'}">${passed ? '✓' : '✗'} ${esc(label || '')}</span>`;
}

// ── Test List Renderer ───────────────────────────────────────────────────
function renderTestList(tests) {
  if (!tests || !tests.length) return '<p class="text-dim font-mono text-xs">NO PER-TEST LOGS RECORDED.</p>';
  return '<div class="test-list">' + tests.map(t => `
    <div class="test-row ${t.passed ? 'pass' : 'fail'}">
      <span class="test-icon">${t.passed ? '✓' : '✗'}</span>
      <div class="flex-col flex" style="flex:1;min-width:0">
        <span class="test-name">${esc(t.name)}</span>
        ${t.error ? `<span class="test-error">${esc(t.error)}</span>` : ''}
      </div>
    </div>`).join('') + '</div>';
}

// ── Candidate Card Renderer ─────────────────────────────────────────────
function renderCandidateCard(attempt, evidence, label, index) {
  const passed = evidence ? evidence.filter(t => t.passed).length : 0;
  const total  = evidence ? evidence.length : 0;
  const isPass = total > 0 && passed === total;
  const isFail = total > 0 && passed < total;
  const cls = attempt.is_selected ? 'selected' : (isPass ? 'passed' : (isFail ? 'failed' : ''));
  return `<article class="candidate-card ${cls}">
    <div class="candidate-card-header">
      <span class="candidate-card-title">${esc(label)} ${index + 1}${attempt.is_selected ? ' // SELECTED' : ''}</span>
      <div class="flex gap-xs">
        ${total > 0 ? `<span class="badge badge-${isPass ? 'success' : 'danger'}">${passed}/${total} TESTS</span>` : ''}
        ${attempt.is_selected ? '<span class="badge badge-accent">SELECTED</span>' : ''}
      </div>
    </div>
    <div class="candidate-card-body">
      <div class="candidate-meta">
        LATENCY: ${fmtMs(attempt.duration_ms)} · TOKENS: ${attempt.token_usage ? attempt.token_usage : '—'}
      </div>
      <div class="code-wrap">
        <div class="code-header">
          <span>PYTHON 3</span>
          <button class="btn btn-ghost btn-sm copy-btn" data-code="${esc(attempt.candidate_code)}">COPY</button>
        </div>
        <pre class="code-block candidate-code">${esc(attempt.candidate_code)}</pre>
      </div>
      ${evidence && evidence.length ? `<details style="margin-top:.3rem">
        <summary style="cursor:pointer;font-family:var(--font-mono);font-size:.65rem;color:var(--text-muted);padding:.2rem 0">INSPECT ASSERTION EVIDENCE (${evidence.length})</summary>
        ${renderTestList(evidence)}
      </details>` : ''}
      ${attempt.error_summary ? `<div class="alert alert-danger" style="margin-top:.4rem;padding:.4rem .6rem;font-size:.7rem"><div class="font-mono">${esc(attempt.error_summary)}</div></div>` : ''}
    </div>
  </article>`;
}

// ── Global Copy Handler ──────────────────────────────────────────────────
document.addEventListener('click', async e => {
  const btn = e.target.closest('.copy-btn');
  if (!btn) return;
  try {
    const code = btn.dataset.code || btn.closest('.code-wrap')?.querySelector('.code-block')?.textContent || '';
    await navigator.clipboard.writeText(code);
    const orig = btn.textContent;
    btn.textContent = 'COPIED';
    setTimeout(() => btn.textContent = orig, 1400);
  } catch {}
});
</script>'''


def page_shell(title: str, active: str, content: str, extra_script: str = "") -> str:
    links = [
        ("overview",     "/",            "01", "Overview"),
        ("interactive",  "/interactive", "02", "Interactive"),
        ("humaneval",    "/humaneval",   "03", "Benchmark"),
        ("sessions",     "/sessions",    "04", "Sessions"),
        ("status",       "/status",      "05", "Telemetry"),
    ]
    nav_items = "".join(
        f'<a href="{href}" class="sidebar-link{" active" if key == active else ""}">'
        f'<span class="sidebar-link-index">{idx}</span>{label}</a>'
        for key, href, idx, label in links
    )
    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} — Self-Verifying AI</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600;700&family=Newsreader:ital,opsz,wght@0,6..72,400;0,6..72,500;0,6..72,600;1,6..72,400&family=Plus+Jakarta+Sans:wght@400;500;600;700&display=swap" rel="stylesheet">
{DESIGN_SYSTEM_CSS}
</head>
<body>

<!-- Mobile overlay -->
<div class="sidebar-overlay"></div>

<!-- Narrow Sidebar with Connected Navigation Indicators -->
<nav class="sidebar" aria-label="Primary navigation">
  <a href="/" class="sidebar-brand" title="Self-Verifying AI">
    <div class="sidebar-emblem">⟐</div>
    <div>
      <div class="sidebar-brand-name">Self-Verifying</div>
      <div class="sidebar-brand-sub">RESEARCH PLATFORM</div>
    </div>
  </a>

  <div class="sidebar-section">
    <div class="sidebar-section-label">NAVIGATION</div>
    <div class="sidebar-nav">
      {nav_items}
    </div>
  </div>

  <div class="sidebar-footer">
    <div class="sidebar-footer-row">
      <span><span class="telemetry-dot"></span>SANDBOX</span>
      <span style="color:var(--accent-bright)">ISOLATED</span>
    </div>
    <div class="sidebar-footer-row">
      <span>PROTOCOL</span>
      <span>V1.0</span>
    </div>
  </div>
</nav>

<!-- Main wrapper -->
<div class="main-wrapper">
  <!-- Top bar -->
  <header class="topbar">
    <button class="mobile-menu-btn" aria-label="Open menu">☰</button>
    <div class="topbar-meta">
      <span>SVA-CORE</span> // <span>{title.upper()}</span>
    </div>
    <div class="topbar-spacer"></div>
    <div class="topbar-badge">RESEARCH BUILD</div>
    <a href="/docs" class="btn btn-ghost btn-sm" target="_blank" rel="noopener" style="margin-left:.4rem">API SPECS</a>
  </header>

  <!-- Page content -->
  <main class="page-content">
    {content}
  </main>
</div>

{SHARED_JS}
{extra_script}
</body>
</html>'''


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def home_page():
    content = '''
<div class="editorial-hero">
  <div class="hero-meta-row">
    <span class="hero-meta-badge">AUTONOMOUS GROUND-TRUTH SYNTHESIS</span>
    <span class="badge badge-muted">PROTOCOL // SVA-CORE-V1</span>
  </div>
  <h1 class="editorial-title">Self-Verifying Code Engine &amp; Experimentation Platform</h1>
  <p class="hero-desc">Generate multi-candidate Python implementations, execute inside an ephemeral restricted container sandbox before presenting results, pool consistency oracles, and transparently audit verification evidence.</p>
  <div class="flex gap-sm" style="flex-wrap:wrap">
    <a href="/interactive" class="btn btn-primary btn-lg">LAUNCH INTERACTIVE STUDIO →</a>
    <a href="/humaneval"   class="btn btn-secondary btn-lg">HUMANEVAL BENCHMARK</a>
  </div>
</div>

<div class="section-title">SYSTEM EXPERIMENT TELEMETRY</div>
<div class="stat-grid mb-md">
  <div class="stat-card stat-accent">
    <div class="stat-label">BENCHMARK CORPUS</div>
    <div class="stat-value">164</div>
    <div class="stat-sub">HUMANEVAL PROBLEMS</div>
  </div>
  <div class="stat-card">
    <div class="stat-label">BATCH CANDIDATES</div>
    <div class="stat-value">03</div>
    <div class="stat-sub">SAMPLES PER TRIAL</div>
  </div>
  <div class="stat-card">
    <div class="stat-label">MAX REPAIR CYCLES</div>
    <div class="stat-value">02</div>
    <div class="stat-sub">FEEDBACK-DIRECTED</div>
  </div>
  <div class="stat-card stat-success">
    <div class="stat-label">SANDBOX STATUS</div>
    <div class="stat-value">100%</div>
    <div class="stat-sub">EPHEMERAL DOCKER JAIL</div>
  </div>
</div>

<div class="section-title">VERIFICATION PIPELINES</div>
<div class="pipeline-cards">
  <a href="/humaneval#baseline" class="pipeline-card">
    <div class="pipeline-card-label">PIPELINE 01 // STOCHASTIC</div>
    <div class="pipeline-card-title">Baseline Pipeline</div>
    <div class="pipeline-card-desc">Single-pass unverified generation tested directly against hidden unit tests. Establishes the empirical baseline.</div>
    <div class="pipeline-card-footer">INITIALIZE EVALUATION <span>→</span></div>
  </a>
  <a href="/humaneval#verified" class="pipeline-card">
    <div class="pipeline-card-label">PIPELINE 02 // MULTI-CANDIDATE</div>
    <div class="pipeline-card-title">Verified Pipeline</div>
    <div class="pipeline-card-desc">Multi-candidate generation, visible oracle ranking, sandboxed selection, and targeted iterative repair loops.</div>
    <div class="pipeline-card-footer">RUN BENCHMARK ENGINE <span>→</span></div>
  </a>
  <a href="/interactive" class="pipeline-card">
    <div class="pipeline-card-label">PIPELINE 03 // AD-HOC</div>
    <div class="pipeline-card-title">Interactive Studio</div>
    <div class="pipeline-card-desc">Free-form task synthesis with self-generated consistency tests or user-supplied ground truth assertions.</div>
    <div class="pipeline-card-footer">OPEN STUDIO TERMINAL <span>→</span></div>
  </a>
  <a href="/sessions" class="pipeline-card">
    <div class="pipeline-card-label">LEDGER // IMMUTABLE</div>
    <div class="pipeline-card-title">Session Audit Logs</div>
    <div class="pipeline-card-desc">Inspect real historical verification sessions, candidate spectra, test executions, and repair traces.</div>
    <div class="pipeline-card-footer">BROWSE AUDIT TRAIL <span>→</span></div>
  </a>
</div>

<div class="section-title">ARCHITECTURAL GUARANTEES &amp; ASSURANCES</div>
<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:.85rem">
  <div class="panel">
    <div class="panel-header">
      <span class="panel-title">[01] EPHEMERAL SANDBOX</span>
      <span class="badge badge-accent">ISOLATED</span>
    </div>
    <div class="panel-body">
      <p class="text-sm text-muted">Every candidate executes in an ephemeral Linux container with strict memory limits, wall-clock timeouts, and no network egress.</p>
    </div>
  </div>
  <div class="panel">
    <div class="panel-header">
      <span class="panel-title">[02] TRANSPARENT ORACLES</span>
      <span class="badge badge-warning">AUDITED</span>
    </div>
    <div class="panel-body">
      <p class="text-sm text-muted">Self-generated test consistency is transparently distinguished from independent ground truth assertions to prevent false confidence.</p>
    </div>
  </div>
  <div class="panel">
    <div class="panel-header">
      <span class="panel-title">[03] ITERATIVE REPAIR</span>
      <span class="badge badge-success">BOUNDED</span>
    </div>
    <div class="panel-body">
      <p class="text-sm text-muted">Failed candidates receive diagnostic exception metadata without leaking test code, triggering bounded autonomous repair cycles.</p>
    </div>
  </div>
  <div class="panel">
    <div class="panel-header">
      <span class="panel-title">[04] AUDIT LEDGER</span>
      <span class="badge badge-muted">PERSISTENT</span>
    </div>
    <div class="panel-body">
      <p class="text-sm text-muted">Complete candidate traces, compiler stdout/stderr, and selection scores are committed to PostgreSQL for full scientific auditability.</p>
    </div>
  </div>
</div>
'''
    return HTMLResponse(page_shell("Overview", "overview", content))


@app.get("/interactive", response_class=HTMLResponse)
def interactive_page():
    content = '''
<div class="flex items-center justify-between mb-md">
  <div>
    <h1 class="page-title">Interactive Verification Studio</h1>
    <p class="page-subtitle">Submit free-form programming tasks. Inspect candidate consensus, sandbox executions, oracle pooling, and autonomous repairs.</p>
  </div>
  <span class="badge badge-accent">PIPELINE 03 // INTERACTIVE</span>
</div>

<div style="display:grid;grid-template-columns:1fr 1.6fr;gap:1.25rem;align-items:start">
  <!-- Input terminal panel -->
  <div class="panel" style="position:sticky;top:calc(var(--topbar-h) + 1rem)">
    <div class="panel-header">
      <span class="panel-title">SPECIFICATION TERMINAL</span>
      <span class="badge badge-muted">INPUT</span>
    </div>
    <div class="panel-body">
      <div class="form-group">
        <label class="form-label" for="question">FUNCTION SPECIFICATION <span style="color:var(--danger)">*</span></label>
        <textarea class="form-textarea" id="question" rows="4" placeholder="Write a Python function `find_primes(n)` that returns all prime numbers strictly less than n."></textarea>
      </div>
      <div class="form-group">
        <label class="form-label" for="code">EXISTING OR SEED CODE (OPTIONAL)</label>
        <textarea class="form-textarea" id="code" rows="3" placeholder="# Paste partially working or buggy code for optimization/repair"></textarea>
      </div>
      <div class="form-group">
        <label class="form-label" for="tests">ASSERTION SUITE (OPTIONAL — ONE `assert` PER LINE)</label>
        <textarea class="form-textarea" id="tests" rows="3" placeholder="assert find_primes(10) == [2, 3, 5, 7]&#10;assert find_primes(2) == []"></textarea>
        <div class="form-hint">LEAVE EMPTY TO AUTO-GENERATE CONSISTENCY ORACLE CHECKS.</div>
      </div>
      <button id="run-interactive" class="btn btn-primary w-full" style="margin-top:.4rem">
        <span id="run-icon">▶</span> EXECUTE VERIFICATION CYCLE
      </button>
    </div>
  </div>

  <!-- Real-time results stream -->
  <div id="interactive-results">
    <div class="empty-state">
      <div class="empty-state-icon">⟐</div>
      <div>READY FOR EXECUTION. ENTER SPECIFICATION TO BEGIN.</div>
    </div>
  </div>
</div>
'''
    script = '''<script>
const resultsEl = document.querySelector('#interactive-results');
const runBtn    = document.querySelector('#run-interactive');
const runIcon   = document.querySelector('#run-icon');

function skeletonCandidates(n) {
  return '<div class="candidate-grid">' + Array.from({length: n}, (_, i) => `
    <article class="candidate-card">
      <div class="candidate-card-header">
        <span class="candidate-card-title">CANDIDATE 0${i+1}</span>
        <div class="spinner"></div>
      </div>
      <div class="candidate-card-body">
        <div class="skeleton skeleton-line" style="width:65%"></div>
        <div class="skeleton skeleton-box" style="margin-top:.4rem"></div>
      </div>
    </article>`).join('') + '</div>';
}

function evidenceFor(data, attempt) {
  if (attempt.phase === 'candidate') return data.candidate_test_results[attempt.attempt_index] || [];
  if (attempt.phase === 'repair')    return data.repair_test_results[attempt.attempt_index] || [];
  return [];
}

function renderInteractiveResult(data) {
  const { session, attempts } = data;
  const working    = session.status === 'succeeded';
  const candidates = attempts.filter(a => a.phase === 'candidate');
  const repairs    = attempts.filter(a => a.phase === 'repair');
  const selected   = attempts.find(a => a.is_selected);

  const scores = candidates.map(a => {
    const ev = evidenceFor(data, a);
    return { attempt: a, passed: ev.filter(t => t.passed).length, total: ev.length };
  });
  const bestScore = scores.reduce((b, s) => !b || s.passed > b.passed ? s : b, null);

  const selectedScore = scores.find(s => s.attempt === selected);
  let explanation = scores.map(s => `Candidate ${s.attempt.attempt_index + 1} passed ${s.passed}/${s.total} checks.`).join(' ');
  if (selectedScore) {
    explanation += ` Candidate ${selectedScore.attempt.attempt_index + 1} was selected (highest consistency score: ${selectedScore.passed}/${selectedScore.total}).`;
    const ties = scores.filter(s => s.attempt !== selected && s.passed === selectedScore.passed);
    if (ties.length) explanation += ` First generated candidate was retained on score tie.`;
  }
  if (repairs.length) {
    const finalR = repairs.at(-1);
    const ev = evidenceFor(data, finalR);
    explanation += ` Selected candidate was dispatched for repair; final attempt passed ${ev.filter(t=>t.passed).length}/${ev.length} tests.`;
  }

  const isGroundTruth = session.oracle_kind === 'user_supplied';
  const oracleBanner = isGroundTruth
    ? '<div class="oracle-banner ground-truth"><span>🔒</span> [ORACLE // USER_SUPPLIED] Independent ground truth assertions applied.</div>'
    : '<div class="oracle-banner consistency"><span>⚠</span> [ORACLE // SELF_GENERATED] Consistency heuristic applied — not independent ground truth.</div>';

  const answerCode = (bestScore?.attempt || selected)?.candidate_code || '';

  let html = `
    <div class="alert alert-${working ? 'success' : 'danger'} mb-md">
      <div class="flex-col flex">
        <div class="alert-title">${working ? '[STATUS // VERIFIED SOLUTION LOCATED]' : '[STATUS // UNVERIFIED CANDIDATE]'}</div>
        <div style="font-size:.76rem;line-height:1.5">${esc(explanation)}</div>
      </div>
    </div>

    ${oracleBanner}

    <div class="tabs mt-md" id="result-tabs">
      <button class="tab-btn active" data-tab="answer">CONSENSUS SOLUTION</button>
      <button class="tab-btn" data-tab="candidates">CANDIDATE SPECTRUM (${candidates.length})</button>
      ${repairs.length ? `<button class="tab-btn" data-tab="repairs">REPAIR ATTEMPTS (${repairs.length})</button>` : ''}
      <button class="tab-btn" data-tab="oracle">POOLED ORACLE SPECTRUM</button>
      <button class="tab-btn" data-tab="selection">SELECTION SCORECARD</button>
    </div>

    <div class="tab-panel active" data-tab="answer">
      <div class="panel">
        <div class="panel-header">
          <span class="panel-title">${working ? '✓ VERIFIED SOLUTION' : '⚠ BEST UNVERIFIED CANDIDATE'}</span>
          <button class="btn btn-secondary btn-sm copy-btn" data-code="${esc(answerCode)}">COPY PYTHON CODE</button>
        </div>
        <div class="panel-body">
          <pre class="code-block">${esc(answerCode)}</pre>
        </div>
        <div class="panel-footer">
          <div class="flex justify-between items-center font-mono text-xs">
            <span>SESSION: #${session.id} · STATUS: ${esc(session.status).toUpperCase()}</span>
            <span>CANDIDATES: ${candidates.length} · REPAIRS: ${repairs.length}</span>
          </div>
        </div>
      </div>
    </div>

    <div class="tab-panel" data-tab="candidates">
      <div class="candidate-grid">
        ${candidates.map((a, i) => renderCandidateCard(a, evidenceFor(data, a), 'Candidate', i)).join('')}
      </div>
    </div>

    ${repairs.length ? `<div class="tab-panel" data-tab="repairs">
      <div class="panel mb-md" style="padding:.65rem .85rem">
        <div class="font-mono text-xs text-muted">Autonomous repair cycles are triggered when a selected candidate fails sandbox tests. Diagnostic exception metadata is provided without disclosing test code source.</div>
      </div>
      <div class="candidate-grid">
        ${repairs.map((a, i) => renderCandidateCard(a, evidenceFor(data, a), 'Repair', i)).join('')}
      </div>
    </div>` : ''}

    <div class="tab-panel" data-tab="oracle">
      <div class="panel">
        <div class="panel-header">
          <span class="panel-title">POOLED ORACLE TESTS (${data.session.oracle_tests?.length || 0})</span>
          <span class="badge badge-${isGroundTruth ? 'accent' : 'warning'}">${esc(session.oracle_kind).toUpperCase()}</span>
        </div>
        <div class="panel-body">
          <pre class="code-block">${(data.session.oracle_tests || []).map(esc).join('\n')}</pre>
        </div>
      </div>
      ${session.canonical_function_name ? `<div class="oracle-banner ground-truth mt-sm">CANONICAL IDENTIFIER: <code class="font-mono" style="margin-left:.35rem">${esc(session.canonical_function_name)}</code></div>` : ''}
      ${session.canonical_name_note ? `<div class="alert alert-warning mt-sm"><span>${esc(session.canonical_name_note)}</span></div>` : ''}
    </div>

    <div class="tab-panel" data-tab="selection">
      <div class="panel">
        <div class="panel-header"><span class="panel-title">CONSENSUS SELECTION SCORECARD</span></div>
        <div class="scroll-x">
          <table class="data-table">
            <thead><tr>
              <th>CANDIDATE</th><th>PHASE</th><th>TESTS PASSED</th><th>TOTAL CHECKS</th><th>CONSISTENCY RATIO</th><th>SELECTED</th>
            </tr></thead>
            <tbody>
              ${scores.map(s => `<tr>
                <td class="cell-primary font-mono">Candidate 0${s.attempt.attempt_index + 1}</td>
                <td><span class="badge badge-muted">${esc(s.attempt.phase).toUpperCase()}</span></td>
                <td class="font-mono">${s.passed}</td>
                <td class="font-mono">${s.total}</td>
                <td><span class="badge badge-${s.passed === s.total && s.total > 0 ? 'success' : (s.passed > 0 ? 'warning' : 'danger')}">${s.passed}/${s.total}</span></td>
                <td>${s.attempt.is_selected ? '<span class="badge badge-accent">PRIMARY ✓</span>' : '—'}</td>
              </tr>`).join('')}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  `;

  resultsEl.innerHTML = html;
  initTabs(resultsEl);
}

runBtn.addEventListener('click', async () => {
  const question = document.querySelector('#question').value.trim();
  if (!question) {
    resultsEl.innerHTML = '<div class="alert alert-danger"><div class="font-mono">[ERROR] SPECIFICATION CANNOT BE EMPTY. ENTER FUNCTION REQUIREMENT.</div></div>';
    document.querySelector('#question').focus();
    return;
  }
  const testsRaw = document.querySelector('#tests').value.split('\n').filter(v => v.trim());
  runBtn.disabled = true;
  runIcon.innerHTML = '<span class="spinner"></span>';
  resultsEl.innerHTML = `<div class="panel mb-md"><div class="panel-header"><span class="panel-title">EXECUTING SANDBOXED VERIFICATION BATCH…</span><div class="spinner"></div></div></div>${skeletonCandidates(3)}`;

  try {
    const res  = await fetch('/interactive/run', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ question, code: document.querySelector('#code').value || null, tests: testsRaw.length ? testsRaw : null })
    });
    const raw  = await res.text();
    let data;
    try { data = JSON.parse(raw); } catch { throw new Error(raw || 'Request failed.'); }
    if (!res.ok) throw new Error(errMsg(data.detail));
    renderInteractiveResult(data);
  } catch (err) {
    resultsEl.innerHTML = `<div class="alert alert-danger"><div class="flex-col flex"><div class="alert-title">[PIPELINE ERROR]</div><div class="font-mono">${esc(err.message)}</div></div></div>`;
  } finally {
    runBtn.disabled = false;
    runIcon.textContent = '▶';
  }
});
</script>'''
    return HTMLResponse(page_shell("Interactive Verification", "interactive", content, script))


@app.get("/humaneval", response_class=HTMLResponse)
def humaneval_page():
    content = '''
<div class="flex items-center justify-between mb-md">
  <div>
    <h1 class="page-title">HumanEval Benchmark Demonstration</h1>
    <p class="page-subtitle">Direct empirical comparison: Single-pass baseline vs Multi-candidate verified pipeline on official HumanEval problems.</p>
  </div>
  <div class="flex gap-xs">
    <span class="badge badge-muted">PIPELINE 01 // BASELINE</span>
    <span class="badge badge-accent">PIPELINE 02 // VERIFIED</span>
  </div>
</div>

<!-- Task selection panel -->
<div class="panel mb-md">
  <div class="panel-header">
    <span class="panel-title">BENCHMARK PROBLEM SELECTION</span>
    <span id="task-count-badge" class="badge badge-muted">LOADING DATASET…</span>
  </div>
  <div class="panel-body">
    <div class="flex gap-md items-center" style="flex-wrap:wrap">
      <div class="form-group" style="flex:1;min-width:220px;margin:0">
        <label class="form-label" for="task-select">SELECT HUMANEVAL PROBLEM ID</label>
        <select class="form-select" id="task-select" disabled>
          <option>Loading HumanEval corpus…</option>
        </select>
      </div>
      <div class="flex gap-sm" style="margin-top:1.2rem;flex-shrink:0">
        <button id="run-baseline" class="btn btn-secondary" disabled>
          <span id="baseline-icon">▶</span> RUN BASELINE (SINGLE-PASS)
        </button>
        <button id="run-verified" class="btn btn-primary" disabled>
          <span id="verified-icon">▶</span> RUN VERIFIED PIPELINE
        </button>
      </div>
    </div>
  </div>
</div>

<div id="humaneval-results"></div>
'''
    script = '''<script>
const taskSelect     = document.querySelector('#task-select');
const baselineBtn    = document.querySelector('#run-baseline');
const verifiedBtn    = document.querySelector('#run-verified');
const resultsEl      = document.querySelector('#humaneval-results');
const taskCountBadge = document.querySelector('#task-count-badge');

function skeletonCandidates(n) {
  return '<div class="candidate-grid">' + Array.from({length: n}, (_, i) => `
    <article class="candidate-card">
      <div class="candidate-card-header">
        <span class="candidate-card-title">CANDIDATE 0${i+1}</span>
        <div class="spinner"></div>
      </div>
      <div class="candidate-card-body">
        <div class="skeleton skeleton-line" style="width:60%"></div>
        <div class="skeleton skeleton-box" style="margin-top:.4rem"></div>
      </div>
    </article>`).join('') + '</div>';
}

async function loadTasks() {
  try {
    const res = await fetch('/tasks/humaneval');
    const tasks = await res.json();
    if (!res.ok || !Array.isArray(tasks) || !tasks.length) throw new Error('No HumanEval tasks available.');
    taskSelect.innerHTML = tasks.map(t => `<option value="${esc(t)}">${esc(t)}</option>`).join('');
    taskSelect.disabled = false;
    baselineBtn.disabled = false;
    verifiedBtn.disabled = false;
    taskCountBadge.textContent = `${tasks.length} BENCHMARK TASKS`;
    taskCountBadge.className = 'badge badge-accent';

    const hash = location.hash.replace('#', '');
    if (hash === 'baseline') baselineBtn.click();
    if (hash === 'verified') verifiedBtn.click();
  } catch (err) {
    taskSelect.innerHTML = '<option>Tasks unavailable</option>';
    taskCountBadge.textContent = 'UNAVAILABLE';
    taskCountBadge.className = 'badge badge-danger';
    resultsEl.innerHTML = `<div class="alert alert-danger"><div class="font-mono">[ERROR] ${esc(err.message)}</div></div>`;
  }
}

async function runHumanEval(mode) {
  const task_id = taskSelect.value;
  if (!task_id || task_id === 'Tasks unavailable') return;
  baselineBtn.disabled = true;
  verifiedBtn.disabled = true;
  document.querySelector('#baseline-icon').innerHTML = mode === 'baseline' ? '<span class="spinner"></span>' : '▶';
  document.querySelector('#verified-icon').innerHTML  = mode === 'verified'  ? '<span class="spinner"></span>' : '▶';

  resultsEl.innerHTML = `<div class="panel mb-md"><div class="panel-header"><span class="panel-title">EXECUTING ${esc(mode).toUpperCase()} PIPELINE ON ${esc(task_id)}…</span><div class="spinner"></div></div></div>${mode === 'verified' ? skeletonCandidates(3) : ''}`;

  try {
    const res = await fetch(mode === 'baseline' ? '/baseline/run' : '/verified/run', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ task_id })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(errMsg(data.detail));

    if (mode === 'baseline') {
      resultsEl.innerHTML = `
        <div class="alert alert-${data.hidden_passed ? 'success' : 'danger'} mb-md">
          <div class="flex-col flex">
            <div class="alert-title">BASELINE TRIAL: ${data.hidden_passed ? 'PASSED HIDDEN UNIT TESTS' : 'FAILED HIDDEN TESTS'}</div>
            <div class="font-mono text-xs">PROBLEM: ${esc(data.task_id)} · LATENCY: ${fmtMs(data.duration_ms)} · TOKENS: ${data.token_usage ?? '—'}</div>
          </div>
        </div>
        <div class="panel">
          <div class="panel-header">
            <span class="panel-title">GENERATED BASELINE CODE // RUN #${data.run_id ?? '—'}</span>
            ${passBadge(data.hidden_passed, 'HIDDEN TESTS')}
          </div>
          <div class="panel-body">
            <div class="stat-grid mb-md">
              <div class="stat-card ${data.hidden_passed ? 'stat-success' : 'stat-danger'}">
                <div class="stat-label">HIDDEN TEST VERDICT</div>
                <div class="stat-value">${data.hidden_passed ? 'PASS' : 'FAIL'}</div>
              </div>
              <div class="stat-card stat-accent">
                <div class="stat-label">EXECUTION TIME</div>
                <div class="stat-value" style="font-size:1.8rem">${fmtMs(data.duration_ms)}</div>
              </div>
              <div class="stat-card">
                <div class="stat-label">TOKEN CONSUMPTION</div>
                <div class="stat-value" style="font-size:1.8rem">${data.token_usage ?? '—'}</div>
              </div>
            </div>
          </div>
        </div>`;
      return;
    }

    // Verified Pipeline mode
    const session    = data.session;
    const attempts   = data.attempts || [];
    const candidates = attempts.filter(a => a.phase === 'candidate');
    const repairs    = attempts.filter(a => a.phase === 'repair');
    const selected   = attempts.find(a => a.is_selected);
    const worked     = session.status === 'succeeded';

    resultsEl.innerHTML = `
      <div class="alert alert-${worked ? 'success' : 'danger'} mb-md">
        <div class="flex-col flex">
          <div class="alert-title">VERIFIED PIPELINE: STATUS // ${esc(session.status).toUpperCase()}</div>
          <div class="font-mono text-xs">PROBLEM: ${esc(session.task_id)} · SESSION #${session.id} · CANDIDATES: ${candidates.length} · REPAIRS: ${repairs.length}</div>
        </div>
      </div>

      <div class="stat-grid mb-md">
        <div class="stat-card ${worked ? 'stat-success' : 'stat-danger'}">
          <div class="stat-label">FINAL VERDICT</div>
          <div class="stat-value">${worked ? 'PASS' : 'EXHAUSTED'}</div>
        </div>
        <div class="stat-card stat-accent">
          <div class="stat-label">CANDIDATES EVALUATED</div>
          <div class="stat-value">${candidates.length}</div>
        </div>
        <div class="stat-card">
          <div class="stat-label">REPAIRS TRIGGERED</div>
          <div class="stat-value">${repairs.length}</div>
        </div>
        <div class="stat-card">
          <div class="stat-label">SELECTED CANDIDATE</div>
          <div class="stat-value">${selected ? '#0' + (selected.attempt_index + 1) : '—'}</div>
        </div>
      </div>

      <div class="tabs" id="v-tabs">
        <button class="tab-btn active" data-tab="candidates">CANDIDATE SPECTRUM (${candidates.length})</button>
        ${repairs.length ? `<button class="tab-btn" data-tab="repairs">REPAIR ATTEMPTS (${repairs.length})</button>` : ''}
        ${selected ? `<button class="tab-btn" data-tab="answer">SELECTED CODE</button>` : ''}
      </div>

      <div class="tab-panel active" data-tab="candidates">
        <div class="candidate-grid">
          ${candidates.map((a, i) => {
            const isPass = a.passed_visible_tests;
            const hiddenPassed = a.passed_hidden_tests;
            const isSel = a.is_selected;
            return `<article class="candidate-card ${isSel ? 'selected' : (isPass ? 'passed' : 'failed')}">
              <div class="candidate-card-header">
                <span class="candidate-card-title">CANDIDATE 0${a.attempt_index + 1}${isSel ? ' // SELECTED' : ''}</span>
                <div class="flex gap-xs">
                  ${passBadge(isPass, 'VISIBLE')}
                  ${a.passed_hidden_tests !== null ? passBadge(hiddenPassed, 'HIDDEN') : ''}
                  ${isSel ? '<span class="badge badge-accent">PRIMARY</span>' : ''}
                </div>
              </div>
              <div class="candidate-card-body">
                <div class="candidate-meta">LATENCY: ${fmtMs(a.duration_ms)} · TOKENS: ${a.token_usage ? a.token_usage : '—'}</div>
                <div class="code-wrap">
                  <div class="code-header"><span>PYTHON 3</span><button class="btn btn-ghost btn-sm copy-btn" data-code="${esc(a.candidate_code)}">COPY</button></div>
                  <pre class="code-block candidate-code">${esc(a.candidate_code)}</pre>
                </div>
                ${a.error_summary ? `<div class="alert alert-danger" style="margin-top:.4rem;padding:.4rem .6rem;font-size:.7rem"><div class="font-mono">${esc(a.error_summary)}</div></div>` : ''}
              </div>
            </article>`;
          }).join('')}
        </div>
      </div>

      ${repairs.length ? `<div class="tab-panel" data-tab="repairs">
        <div class="oracle-banner ground-truth mb-sm">AUTONOMOUS REPAIRS: Error type metadata only was provided to prevent prompt data leakage.</div>
        <div class="candidate-grid">
          ${repairs.map((a, i) => `<article class="candidate-card ${a.passed_hidden_tests ? 'passed' : 'failed'}">
            <div class="candidate-card-header">
              <span class="candidate-card-title">REPAIR ATTEMPT 0${i + 1}</span>
              ${passBadge(a.passed_hidden_tests, 'HIDDEN')}
            </div>
            <div class="candidate-card-body">
              <div class="candidate-meta">LATENCY: ${fmtMs(a.duration_ms)} · TOKENS: ${a.token_usage ? a.token_usage : '—'}</div>
              <div class="code-wrap">
                <div class="code-header"><span>PYTHON 3</span><button class="btn btn-ghost btn-sm copy-btn" data-code="${esc(a.candidate_code)}">COPY</button></div>
                <pre class="code-block candidate-code">${esc(a.candidate_code)}</pre>
              </div>
              ${a.error_summary ? `<div class="alert alert-danger" style="margin-top:.4rem;padding:.4rem .6rem;font-size:.7rem"><div class="font-mono">${esc(a.error_summary)}</div></div>` : ''}
            </div>
          </article>`).join('')}
        </div>
      </div>` : ''}

      ${selected ? `<div class="tab-panel" data-tab="answer">
        <div class="panel">
          <div class="panel-header">
            <span class="panel-title">CONSENSUS CODE // CANDIDATE 0${selected.attempt_index + 1}</span>
            <div class="flex gap-xs">
              ${passBadge(selected.passed_visible_tests, 'VISIBLE')}
              ${passBadge(selected.passed_hidden_tests, 'HIDDEN')}
              <button class="btn btn-secondary btn-sm copy-btn" data-code="${esc(selected.candidate_code)}">COPY PYTHON</button>
            </div>
          </div>
          <div class="panel-body">
            <pre class="code-block">${esc(selected.candidate_code)}</pre>
          </div>
        </div>
      </div>` : ''}
    `;

    initTabs(resultsEl);
  } catch (err) {
    resultsEl.innerHTML = `<div class="alert alert-danger"><div class="font-mono">[PIPELINE ERROR] ${esc(err.message)}</div></div>`;
  } finally {
    baselineBtn.disabled = false;
    verifiedBtn.disabled = false;
    document.querySelector('#baseline-icon').textContent = '▶';
    document.querySelector('#verified-icon').textContent = '▶';
  }
}

baselineBtn.addEventListener('click', () => runHumanEval('baseline'));
verifiedBtn.addEventListener('click', () => runHumanEval('verified'));
loadTasks();
</script>'''
    return HTMLResponse(page_shell("HumanEval Benchmark", "humaneval", content, script))


@app.get("/sessions", response_class=HTMLResponse)
def sessions_page():
    content = '''
<div class="flex items-center justify-between mb-md">
  <div>
    <h1 class="page-title">Session Audit Ledger</h1>
    <p class="page-subtitle">Persistent execution records, candidate attempts, test evidences, and telemetry traces.</p>
  </div>
  <button id="refresh-btn" class="btn btn-secondary btn-sm">↺ REFRESH LEDGER</button>
</div>

<div class="tabs" id="history-tabs">
  <button class="tab-btn active" data-tab="verified-tab">VERIFIED SESSIONS</button>
  <button class="tab-btn" data-tab="baseline-tab">BASELINE RUNS</button>
</div>

<div class="tab-panel active" data-tab="verified-tab">
  <div class="panel">
    <div class="panel-header">
      <span class="panel-title">VERIFICATION SESSIONS</span>
      <span id="session-count" class="badge badge-muted">—</span>
    </div>
    <div class="scroll-x">
      <table class="data-table" id="sessions-table">
        <thead><tr>
          <th>ID</th>
          <th>TASK / SPECIFICATION</th>
          <th>ORIGIN</th>
          <th>ORACLE TYPE</th>
          <th>STATUS</th>
          <th>CANDIDATES</th>
          <th>REPAIRS</th>
          <th>TIMESTAMP</th>
        </tr></thead>
        <tbody id="sessions-body">
          <tr><td colspan="8" style="text-align:center;padding:2.5rem;color:var(--text-dim)"><div class="spinner" style="margin:0 auto"></div></td></tr>
        </tbody>
      </table>
    </div>
  </div>
</div>

<div class="tab-panel" data-tab="baseline-tab">
  <div class="panel">
    <div class="panel-header">
      <span class="panel-title">BASELINE TRIAL RECORDS</span>
      <span id="run-count" class="badge badge-muted">—</span>
    </div>
    <div class="scroll-x">
      <table class="data-table" id="runs-table">
        <thead><tr>
          <th>RUN ID</th>
          <th>TASK IDENTIFIER</th>
          <th>HIDDEN VERDICT</th>
          <th>LATENCY</th>
          <th>TOKEN USAGE</th>
          <th>TIMESTAMP</th>
        </tr></thead>
        <tbody id="runs-body">
          <tr><td colspan="6" style="text-align:center;padding:2.5rem;color:var(--text-dim)"><div class="spinner" style="margin:0 auto"></div></td></tr>
        </tbody>
      </table>
    </div>
  </div>
</div>

<!-- Technical slide-over session inspector drawer -->
<div id="session-drawer" style="display:none;position:fixed;right:0;top:0;bottom:0;width:min(520px,100vw);background:var(--surface-0);border-left:1px solid var(--border);z-index:200;overflow-y:auto;box-shadow:0 0 30px rgba(0,0,0,0.85)">
  <div style="padding:1rem 1.25rem;border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between">
    <span class="panel-title">SESSION AUDIT INSPECTOR</span>
    <button id="close-drawer" class="btn btn-ghost btn-sm">✕</button>
  </div>
  <div id="drawer-body" style="padding:1.25rem"></div>
</div>
<div id="drawer-overlay" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,0.7);z-index:199"></div>
'''
    script = '''<script>
const drawer        = document.querySelector('#session-drawer');
const drawerBody    = document.querySelector('#drawer-body');
const drawerOverlay = document.querySelector('#drawer-overlay');

function openDrawer(session) {
  const sel = session.selected_code;
  drawerBody.innerHTML = `
    <div class="mb-sm flex items-center justify-between">
      <span class="font-mono text-xs text-muted">SESSION #${session.id}</span>
      <span class="badge badge-${session.status === 'succeeded' ? 'success' : (session.status === 'exhausted' ? 'danger' : 'warning')}">${esc(session.status).toUpperCase()}</span>
    </div>
    <div class="stat-grid mb-md">
      <div class="stat-card"><div class="stat-label">ORIGIN</div><div class="stat-value" style="font-size:1.1rem">${esc(session.source).toUpperCase()}</div></div>
      <div class="stat-card"><div class="stat-label">CANDIDATES</div><div class="stat-value" style="font-size:1.4rem">${session.candidate_count}</div></div>
      <div class="stat-card"><div class="stat-label">REPAIRS</div><div class="stat-value" style="font-size:1.4rem">${session.repair_count}</div></div>
    </div>
    ${session.question ? `<div class="mb-md"><div class="section-title">SPECIFICATION</div><div class="code-wrap" style="padding:.75rem;font-size:.76rem;color:var(--text-secondary)">${esc(session.question)}</div></div>` : ''}
    ${sel ? `<div><div class="section-title">SELECTED SOLUTION CODE</div><div class="code-wrap"><div class="code-header"><span>PYTHON 3</span><button class="btn btn-ghost btn-sm copy-btn" data-code="${esc(sel)}">COPY</button></div><pre class="code-block">${esc(sel)}</pre></div></div>` : '<div class="empty-state">NO SELECTED CODE RECORDED.</div>'}
    <hr class="divider">
    <div class="font-mono text-xs text-dim" style="line-height:1.7">
      TASK: <span style="color:var(--text-secondary)">${esc(session.task_id)}</span><br>
      ORACLE: <span style="color:var(--text-secondary)">${esc(session.oracle_kind || '—')}</span><br>
      CREATED: ${fmtDate(session.created_at)}<br>
      COMPLETED: ${fmtDate(session.completed_at)}
    </div>
  `;
  drawer.style.display = 'block';
  drawerOverlay.style.display = 'block';
}

document.querySelector('#close-drawer').addEventListener('click', () => {
  drawer.style.display = 'none';
  drawerOverlay.style.display = 'none';
});
drawerOverlay.addEventListener('click', () => {
  drawer.style.display = 'none';
  drawerOverlay.style.display = 'none';
});

async function loadSessions() {
  const sessionsBody = document.querySelector('#sessions-body');
  const runsBody     = document.querySelector('#runs-body');
  const sessionCount = document.querySelector('#session-count');
  const runCount     = document.querySelector('#run-count');
  try {
    const res  = await fetch('/api/sessions?limit=100');
    const data = await res.json();
    if (!res.ok) throw new Error(errMsg(data.detail));

    const sessions = data.sessions || [];
    sessionCount.textContent = `${sessions.length} SESSIONS`;
    sessionCount.className = 'badge badge-accent';
    if (sessions.length === 0) {
      sessionsBody.innerHTML = '<tr><td colspan="8"><div class="empty-state">NO RECORDED SESSIONS IN DATABASE. RUN A PIPELINE TO POPULATE.</div></td></tr>';
    } else {
      sessionsBody.innerHTML = sessions.map(s => `<tr class="session-row" data-idx="${esc(JSON.stringify(s))}" style="cursor:pointer">
        <td class="cell-code">#${s.id}</td>
        <td class="cell-primary" style="max-width:240px"><div class="truncate">${esc(s.question || s.task_id)}</div></td>
        <td><span class="badge badge-muted">${esc(s.source).toUpperCase()}</span></td>
        <td>${s.oracle_kind ? `<span class="badge badge-${s.oracle_kind === 'user_supplied' ? 'accent' : 'warning'}">${esc(s.oracle_kind).toUpperCase()}</span>` : '—'}</td>
        <td>${statusBadge(s.status)}</td>
        <td class="font-mono">${s.candidate_count}</td>
        <td class="font-mono">${s.repair_count > 0 ? `<span class="badge badge-warning">${s.repair_count}</span>` : '0'}</td>
        <td class="font-mono text-xs text-dim">${ago(s.created_at)}</td>
      </tr>`).join('');
      sessionsBody.querySelectorAll('.session-row').forEach(row => {
        row.addEventListener('click', () => openDrawer(JSON.parse(row.dataset.idx)));
      });
    }

    const runs = data.baseline_runs || [];
    runCount.textContent = `${runs.length} RUNS`;
    runCount.className = 'badge badge-muted';
    if (runs.length === 0) {
      runsBody.innerHTML = '<tr><td colspan="6"><div class="empty-state">NO RECORDED BASELINE RUNS.</div></td></tr>';
    } else {
      runsBody.innerHTML = runs.map(r => `<tr>
        <td class="cell-code">#${r.id}</td>
        <td class="cell-primary font-mono">${esc(r.task_id)}</td>
        <td>${passBadge(r.hidden_passed, 'HIDDEN')}</td>
        <td class="font-mono">${fmtMs(r.duration_ms)}</td>
        <td class="font-mono">${r.token_usage ?? '—'}</td>
        <td class="font-mono text-xs text-dim">${ago(r.created_at)}</td>
      </tr>`).join('');
    }
  } catch (err) {
    sessionsBody.innerHTML = `<tr><td colspan="8"><div class="alert alert-danger font-mono" style="margin:1rem">${esc(err.message)}</div></td></tr>`;
  }
}

document.querySelector('#refresh-btn').addEventListener('click', loadSessions);
loadSessions();
</script>'''
    return HTMLResponse(page_shell("Session History", "sessions", content, script))


@app.get("/status", response_class=HTMLResponse)
def status_page():
    content = '''
<div class="flex items-center justify-between mb-md">
  <div>
    <h1 class="page-title">System Status &amp; Telemetry</h1>
    <p class="page-subtitle">Real-time health telemetry across datastore, container sandbox, benchmark corpus, and inference gateway.</p>
  </div>
  <button id="refresh-status" class="btn btn-secondary btn-sm">↺ PROBE TELEMETRY</button>
</div>

<div id="status-content">
  <div class="empty-state"><div class="spinner" style="width:20px;height:20px"></div><div>PROBING SUBSYSTEMS…</div></div>
</div>
'''
    script = '''<script>
async function loadStatus() {
  const el = document.querySelector('#status-content');
  try {
    const res  = await fetch('/api/status');
    const data = await res.json();
    if (!res.ok) throw new Error(errMsg(data.detail));

    const { database, docker, humaneval, llm, pipeline } = data;
    const overall = database.ok && docker.ok && humaneval.ok && llm.ok;

    el.innerHTML = `
      <div class="alert alert-${overall ? 'success' : 'warning'} mb-md">
        <div class="flex-col flex">
          <div class="alert-title">${overall ? '[STATUS // ALL SYSTEMS NOMINAL]' : '[STATUS // SUBSYSTEM ATTENTION REQUIRED]'}</div>
          <div class="font-mono text-xs">LAST PROBE: ${new Date().toLocaleTimeString()}</div>
        </div>
      </div>

      <div class="stat-grid mb-md">
        <div class="stat-card ${database.ok ? 'stat-success' : 'stat-danger'}">
          <div class="stat-label">DATASTORE</div>
          <div class="stat-value" style="font-size:1.8rem">${database.ok ? 'ONLINE' : 'OFFLINE'}</div>
          <div class="stat-sub">POSTGRESQL</div>
        </div>
        <div class="stat-card ${docker.ok ? 'stat-success' : 'stat-danger'}">
          <div class="stat-label">SANDBOX ENGINE</div>
          <div class="stat-value" style="font-size:1.8rem">${docker.ok ? 'READY' : 'OFFLINE'}</div>
          <div class="stat-sub">${docker.version ? 'DOCKER ' + esc(docker.version) : 'UNREACHABLE'}</div>
        </div>
        <div class="stat-card ${humaneval.ok ? 'stat-success' : 'stat-danger'}">
          <div class="stat-label">BENCHMARK CORPUS</div>
          <div class="stat-value">${humaneval.ok ? humaneval.task_count : 'ERR'}</div>
          <div class="stat-sub">${humaneval.ok ? 'TASKS CACHED' : 'CACHE MISSING'}</div>
        </div>
        <div class="stat-card ${llm.ok ? 'stat-accent' : 'stat-warning'}">
          <div class="stat-label">INFERENCE GATEWAY</div>
          <div class="stat-value" style="font-size:1.8rem">${llm.ok ? 'ACTIVE' : 'NO KEY'}</div>
          <div class="stat-sub">${esc(llm.model)}</div>
        </div>
      </div>

      <div class="status-grid">
        <div class="panel">
          <div class="panel-header">
            <span class="panel-title">POSTGRESQL DATASTORE</span>
            <span class="badge badge-${database.ok ? 'success' : 'danger'}">${database.ok ? 'ONLINE' : 'ERROR'}</span>
          </div>
          <div class="panel-body">
            <div class="status-row"><span class="status-row-label">DSN TARGET</span><span class="status-row-value">${esc(database.url_prefix)}</span></div>
            <div class="status-row"><span class="status-row-label">CONNECTION STATE</span><span class="status-row-value">${database.ok ? 'ESTABLISHED' : 'FAILED'}</span></div>
          </div>
        </div>

        <div class="panel">
          <div class="panel-header">
            <span class="panel-title">CONTAINER SANDBOX</span>
            <span class="badge badge-${docker.ok ? 'success' : 'danger'}">${docker.ok ? 'READY' : 'OFFLINE'}</span>
          </div>
          <div class="panel-body">
            <div class="status-row"><span class="status-row-label">DAEMON VERSION</span><span class="status-row-value">${docker.version ? esc(docker.version) : '—'}</span></div>
            <div class="status-row"><span class="status-row-label">SANDBOX IMAGE</span><span class="status-row-value">${esc(docker.image)}</span></div>
            <div class="status-row"><span class="status-row-label">ISOLATION</span><span class="status-row-value" style="color:var(--accent-bright)">RESTRICTED LINUX JAIL</span></div>
          </div>
        </div>

        <div class="panel">
          <div class="panel-header">
            <span class="panel-title">LLM INFERENCE GATEWAY</span>
            <span class="badge badge-${llm.ok ? 'accent' : 'warning'}">${llm.ok ? 'CONFIGURED' : 'UNSET'}</span>
          </div>
          <div class="panel-body">
            <div class="status-row"><span class="status-row-label">TARGET MODEL</span><span class="status-row-value">${esc(llm.model)}</span></div>
            <div class="status-row"><span class="status-row-label">BASE URL</span><span class="status-row-value">${llm.base_url ? esc(llm.base_url) : 'DEFAULT (OPENAI)'}</span></div>
            <div class="status-row"><span class="status-row-label">API KEY STATUS</span><span class="status-row-value">${llm.ok ? 'AUTHENTICATED' : 'MISSING'}</span></div>
          </div>
        </div>

        <div class="panel">
          <div class="panel-header">
            <span class="panel-title">PIPELINE HYPERPARAMETERS</span>
            <span class="badge badge-accent">ACTIVE</span>
          </div>
          <div class="panel-body">
            <div class="status-row"><span class="status-row-label">CANDIDATES / TRIAL</span><span class="status-row-value">${pipeline.verification_candidates}</span></div>
            <div class="status-row"><span class="status-row-label">MAX REPAIR ATTEMPTS</span><span class="status-row-value">${pipeline.max_repair_attempts}</span></div>
            <div class="status-row"><span class="status-row-label">BENCHMARK PROBLEMS</span><span class="status-row-value">${humaneval.task_count}</span></div>
          </div>
        </div>
      </div>
    `;
  } catch (err) {
    el.innerHTML = `<div class="alert alert-danger font-mono">[ERROR] ${esc(err.message)}</div>`;
  }
}

document.querySelector('#refresh-status').addEventListener('click', loadStatus);
loadStatus();
</script>'''
    return HTMLResponse(page_shell("System Status", "status", content, script))
