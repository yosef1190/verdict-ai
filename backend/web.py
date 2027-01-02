#!/usr/bin/env python3
"""Verdict Research website (Flask).

    python web.py                 # http://127.0.0.1:5000
    flask --app web run --debug

Jobs run in background threads. The browser starts one with POST /api/research
and polls GET /api/jobs/<id> for progress and the finished report.
Supabase is used for job persistence so jobs survive Render free-tier sleeping.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from uuid import uuid4

from flask import Flask, jsonify, request
from markdown_it import MarkdownIt

try:
    import sentry_sdk  # optional; only used if configured
except Exception:  # pragma: no cover
    sentry_sdk = None

from verdict import __version__
from verdict.config import Settings
from verdict.errors import VerdictError
from verdict.pipeline import RESEARCH_MODES, ResearchRequest, run_research

_md = MarkdownIt("js-default", {"linkify": False})

JOB_TTL_SECONDS = 60 * 60
MAX_STEPS = 200
INVESTIGATION_COST_COLUMN = {"light": 1, "medium": 2, "deep": 3}

logger = logging.getLogger(__name__)


try:
    from supabase import Client, create_client
except Exception:  # pragma: no cover
    Client = None  # type: ignore
    create_client = None  # type: ignore


def _normalize_supabase_url(url: str) -> str:
    base = (url or "").strip().rstrip("/")
    for suffix in ("/rest/v1", "/auth/v1", "/storage/v1"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
    return base


_RAW_SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_URL = _normalize_supabase_url(_RAW_SUPABASE_URL)
if SUPABASE_URL != _RAW_SUPABASE_URL.strip().rstrip("/"):
    logger.warning(
        "SUPABASE_URL included a REST/auth path; set it to the project base URL "
        "(https://<project>.supabase.co) in the Render environment."
    )
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")

if create_client and SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY:
    sb: Client | None = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
else:
    sb = None


RELAY_SECRET = os.getenv("VERDICT_RELAY_SECRET", "").strip()
DEV_AUTH = os.getenv("VERDICT_DEV", "").strip() == "1"


def _user_from_request():
    """Return the authenticated user for the request, or None.

    A bearer token is always verified with Supabase when Supabase is
    configured, so a caller cannot simply claim another account.

    The Next.js relay forwards the already-verified user id in ``X-User-Id``.
    That header is trusted only when a shared relay secret is configured and
    matches, which stops anyone who can reach this service directly from
    impersonating an account.
    """
    token = (request.headers.get("Authorization") or "").replace("Bearer ", "").strip()
    if token:
        auth_user = None
        if sb is not None:
            try:
                resp = sb.auth.get_user(token)
                auth_user = getattr(resp, "user", None)
            except Exception:  # noqa: BLE001 - fall through to the relay check
                auth_user = None
        if auth_user is not None:
            return {"id": auth_user.id, "email": getattr(auth_user, "email", None)}
        logger.warning("Authentication failed: token rejected")

    forwarded = (request.headers.get("X-User-Id") or "").strip()
    relay_secret = (request.headers.get("X-Relay-Secret") or "").strip()
    secret_ok = bool(RELAY_SECRET) and secrets.compare_digest(relay_secret, RELAY_SECRET)

    if forwarded and secret_ok:
        return {"id": forwarded}

    if forwarded and not RELAY_SECRET and sb is None and DEV_AUTH:
        return {"id": forwarded}

    if forwarded:
        if not RELAY_SECRET or not relay_secret:
            logger.warning("Authentication failed: relay secret missing")
        else:
            logger.warning("Authentication failed: relay secret mismatch")

    return None


class Job:
    def __init__(self, req: ResearchRequest, user_id: str | None = None) -> None:
        self.id = uuid.uuid4().hex
        self.req = req
        self.user_id = user_id
        self.status = "queued"
        self.steps: list[str] = []
        self.error = ""
        self.title = ""
        self.markdown = ""
        self.html = ""
        self.sources: list[dict] = []
        self.models: list[str] = []
        self.stage_timings: dict = {}
        self.metrics: dict = {}
        self.diagnostics: dict = {}
        self.assessment: dict | None = None
        self.created = time.time()
        self.finished: float | None = None
        self.lock = threading.Lock()

    def progress(self, message: str) -> None:
        with self.lock:
            if len(self.steps) < MAX_STEPS:
                self.steps.append(message)
                steps = list(self.steps)
            else:
                steps = None
        logger.info(
            "job_progress job_id=%s status=%s elapsed=%.1f step=%s",
            self.id,
            self.status,
            time.time() - self.created,
            message,
        )
        if steps is not None:
            _supabase_update_job(
                self.id,
                {"status": self.status, "progress": steps, "updated_at": "now()"},
            )

    def snapshot(self, since: int = 0) -> dict:
        with self.lock:
            data = {
                "id": self.id,
                "status": self.status,
                "steps": self.steps[since:],
                "step_count": len(self.steps),
                "mode": self.req.mode,
                "stage_timings": self.stage_timings,
                "metrics": self.metrics,
            }
            if self.status == "error":
                data["error"] = self.error
            if self.status == "done":
                data.update(
                    title=self.title,
                    markdown=self.markdown,
                    html=self.html,
                    sources=self.sources,
                    models=self.models,
                    assessment=self.assessment,
                )
            return data


def _missing_assessment_column(exc: Exception) -> bool:
    message = str(exc).lower()
    return "assessment" in message and ("column" in message or "schema cache" in message)


def _supabase_update_job(job_id: str, data: dict) -> None:
    if sb is None:
        return
    try:
        sb.table("research_jobs").update(data).eq("id", job_id).execute()
    except Exception as exc:  # noqa: BLE001
        if "assessment" in data and _missing_assessment_column(exc):
            _supabase_update_job(job_id, {k: v for k, v in data.items() if k != "assessment"})
            return
        logger.warning("Failed to update job %s: %s", job_id, exc)


def _supabase_get_job(job_id: str) -> dict | None:
    if sb is None:
        return None
    try:
        resp = sb.table("research_jobs").select("*").eq("id", job_id).single().execute()
        return resp.data if resp.data else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to get job %s: %s", job_id, exc)
        return None


def _supabase_create_job(
    job_id: str,
    user_id: str | None,
    status: str,
    progress: list,
    mode: str = "light",
) -> None:
    if sb is None:
        return
    try:
        sb.table("research_jobs").insert(
            {
                "id": job_id,
                "user_id": user_id,
                "status": status,
                "progress": progress,
                "error": "",
                "mode": mode,
            }
        ).execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to create job %s: %s", job_id, exc)


def _supabase_record_investigation(job: Job) -> None:
    if sb is None or not job.user_id:
        return
    try:
        sb.table("investigations").upsert(
            {
                "id": job.id,
                "user_id": job.user_id,
                "mode": job.req.mode,
                "cost": INVESTIGATION_COST_COLUMN.get(job.req.mode, 1),
                "status": "completed",
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "report_title": job.title,
                "report_markdown": job.markdown,
                "report_html": job.html,
                "sources": job.sources,
                "stage_timings": job.stage_timings,
            }
        ).execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to record investigation %s: %s", job.id, exc)
        return
    if job.assessment is not None:
        try:
            sb.table("investigations").update({"assessment": job.assessment}).eq("id", job.id).execute()
        except Exception as exc:  # noqa: BLE001
            if not _missing_assessment_column(exc):
                logger.warning("Failed to save assessment for %s: %s", job.id, exc)



_REDACT_PATTERNS = (
    re.compile(r"Bearer\s+\S+", re.I),
    re.compile(r"\b(?:sk|op|ox|nv|ai)-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
)


def _redact(value: object) -> object:
    if isinstance(value, str):
        for pattern in _REDACT_PATTERNS:
            value = pattern.sub("[redacted]", value)
        return value
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact(item) for key, item in value.items()}
    return value


def _admin_diagnostics_authorized() -> tuple[bool, int]:
    expected = (
        os.getenv("VERDICT_ADMIN_SECRET")
        or os.getenv("VERDICT_CRON_SECRET")
        or os.getenv("CRON_SECRET")
        or ""
    ).strip()
    if not expected:
        return False, 503
    provided = (
        request.headers.get("X-Admin-Secret")
        or request.headers.get("X-Cron-Secret")
        or ""
    ).strip()
    return secrets.compare_digest(expected, provided), 401


def create_app(settings: Settings | None = None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
    app.config["SETTINGS"] = settings or Settings.from_env()

    jobs: dict[str, Job] = {}
    jobs_lock = threading.Lock()
    max_concurrent = int(os.getenv("VERDICT_WEB_CONCURRENCY", "3") or 3)
    pool = ThreadPoolExecutor(
        max_workers=max(1, max_concurrent), thread_name_prefix="verdict-job"
    )
    app.config["JOBS"] = jobs
    app.config["POOL"] = pool

    def prune() -> None:
        now = time.time()
        with jobs_lock:
            stale = [
                job_id
                for job_id, job in jobs.items()
                if job.finished and now - job.finished > JOB_TTL_SECONDS
            ]
            for job_id in stale:
                del jobs[job_id]
                if sb is not None:
                    try:
                        sb.table("research_jobs").delete().eq("id", job_id).execute()
                    except Exception:  # noqa: BLE001
                        pass

    def work(job: Job) -> None:
        job.status = "running"
        _supabase_update_job(
            job.id,
            {"status": "running", "updated_at": "now()"},
        )
        logger.info("job_started job_id=%s mode=%s", job.id, job.req.mode)
        try:
            result = run_research(job.req, app.config["SETTINGS"], job.progress)
            accounting = (getattr(result, "diagnostics", {}) or {}).get("source_accounting", {})
            logger.info(
                "job_research_evidence job_id=%s discovered=%s retrieved=%s analyzed=%s usable=%s",
                job.id, accounting.get("discovered"), accounting.get("retrieved"),
                accounting.get("analyzed"), accounting.get("usable"),
            )
            for source in (getattr(result, "diagnostics", {}) or {}).get("source_ledger", []):
                if source.get("retrieved"):
                    logger.info(
                        "job_research_source job_id=%s source_id=%s type=%s match=%s analysis=%s verification=%s reasons=%s",
                        job.id, source.get("id"), source.get("source_type"), source.get("match"),
                        source.get("analysis_status"), source.get("verification_status"),
                        source.get("rejection_reasons", {}),
                    )
            html = _md.render(result.markdown)
            with job.lock:
                job.title = result.title
                job.markdown = result.markdown
                job.html = html
                job.sources = result.sources
                job.models = result.models
                job.assessment = getattr(result, "assessment", None)
                job.stage_timings = getattr(result, "stage_timings", {}) or {}
                job.diagnostics = dict(getattr(result, "diagnostics", {}) or {})
                job.diagnostics["research_id"] = job.id
                job.metrics = {
                    key: getattr(result, key, None)
                    for key in (
                        "search_queries",
                        "sources_found",
                        "sources_accepted",
                        "sources_rejected",
                        "retry_count",
                        "api_failures",
                    )
                }
                job.status = "done"
        except VerdictError as exc:
            logger.warning("job_failed job_id=%s error=%s", job.id, str(exc)[:300])
            with job.lock:
                job.error = str(exc)
                job.diagnostics = dict(getattr(exc, "diagnostics", {}) or {})
                job.diagnostics.setdefault("research_id", job.id)
                job.diagnostics.setdefault("errors", []).append(str(exc)[:300])
                job.status = "error"
        except Exception:  # never leak internals to the browser
            logger.exception("Research job %s crashed", job.id)
            with job.lock:
                job.error = "Something went wrong while researching. Please try again."
                job.diagnostics = {"research_id": job.id, "errors": ["internal_failure"]}
                job.status = "error"
        finally:
            job.finished = time.time()
            logger.info(
                "job_finished job_id=%s status=%s elapsed=%.1f",
                job.id,
                job.status,
                job.finished - job.created,
            )
            if job.status == "done":
                _supabase_record_investigation(job)
            if sb is not None:
                try:
                    _supabase_update_job(
                        job.id,
                        {
                            "status": job.status,
                            "error": job.error,
                            "title": job.title,
                            "markdown": job.markdown,
                            "html": job.html,
                            "sources": job.sources,
                            "models": job.models,
                            "assessment": job.assessment,
                            "stage_timings": job.stage_timings,
                            "metrics": job.metrics,
                            "updated_at": "now()",
                        },
                    )
                except Exception:  # noqa: BLE001
                    pass

    @app.get("/")
    def index():
        return jsonify(
            name="Verdict research API",
            version=__version__,
            modes=list(RESEARCH_MODES.keys()),
        )

    @app.get("/api/status")
    def status():
        from verdict.llm import ai_available

        cfg = app.config["SETTINGS"]
        return jsonify(
            version=__version__,
            engines=["yahoo", "brave", "duckduckgo", "bing", "google"],
            ai_ready=ai_available(cfg),
            scrape_ready=bool(cfg.oxylabs_api_key),
            modes={
                name: {"target_seconds": meta["target_seconds"]}
                for name, meta in RESEARCH_MODES.items()
            },
        )

    @app.get("/healthz")
    def health():
        return jsonify(ok=True)

    @app.post("/api/research")
    def start():
        prune()
        user = _user_from_request()
        if user is None:
            return jsonify(error="Please log in to run research."), 401

        payload = request.get_json(silent=True) or {}
        mode = str(payload.get("mode") or "light").strip().lower()
        if mode not in RESEARCH_MODES:
            return jsonify(error=f"Unknown mode '{mode}'."), 400

        req = ResearchRequest(
            text=str(payload.get("text") or ""),
            keywords=str(payload.get("keywords") or ""),
            focus=str(payload.get("focus") or ""),
            engine=str(payload.get("engine") or "yahoo"),
            render=RESEARCH_MODES[mode]["run_js"],
            no_ai=bool(payload.get("no_ai", False)),
            mode=mode,
        )
        if not req.text.strip():
            return jsonify(error="Paste a product URL."), 400

        user_id = user["id"]
        job_id = uuid4().hex
        job = Job(req, user_id=user_id)
        job.id = job_id

        with jobs_lock:
            jobs[job_id] = job
        try:
            _supabase_create_job(job_id, user_id, "queued", [], mode=mode)
            pool.submit(work, job)
        except Exception as exc:  # noqa: BLE001
            with jobs_lock:
                jobs.pop(job_id, None)
            _supabase_update_job(
                job_id, {"status": "error", "error": "Investigation could not start."}
            )
            logger.exception("Could not queue investigation %s", job_id)
            return jsonify(error="Could not start investigation. Please try again."), 500

        return jsonify(id=job_id, mode=mode), 202

    @app.get("/api/jobs/<job_id>")
    def poll(job_id: str):
        user = _user_from_request()
        if user is None:
            return jsonify(error="Please log in."), 401

        with jobs_lock:
            job = jobs.get(job_id)

        if job is not None and job.user_id and job.user_id != user["id"]:
            return jsonify(error="That job expired or doesn't exist."), 404

        if job is not None:
            try:
                since = max(0, int(request.args.get("since", 0)))
            except ValueError:
                since = 0
            return jsonify(job.snapshot(since))

        try:
            since = max(0, int(request.args.get("since", 0)))
        except ValueError:
            since = 0
        job_data = _supabase_get_job(job_id)
        if job_data is not None and job_data.get("user_id") not in (None, user["id"]):
            job_data = None
        if job_data is not None:
            progress = job_data.get("progress", []) or []
            return jsonify(
                id=job_data["id"],
                status=job_data.get("status", "queued"),
                steps=progress[since:],
                step_count=len(progress),
                mode=job_data.get("mode", "light"),
                title=job_data.get("title") or "",
                markdown=job_data.get("markdown") or "",
                html=job_data.get("html") or "",
                sources=job_data.get("sources") or [],
                models=job_data.get("models") or [],
                assessment=job_data.get("assessment"),
                stage_timings=job_data.get("stage_timings") or {},
                error=job_data.get("error", ""),
            )

        return jsonify(error="That job expired or doesn't exist."), 404

    @app.get("/api/admin/diagnostics")
    @app.get("/api/admin/diagnostics/<job_id>")
    def admin_diagnostics(job_id: str | None = None):
        allowed, code = _admin_diagnostics_authorized()
        if not allowed:
            reason = (
                "Admin diagnostics are not configured on this server."
                if code == 503
                else "Admin access required."
            )
            return jsonify(error=reason), code

        with jobs_lock:
            if job_id is not None:
                job = jobs.get(job_id)
                if job is None:
                    return jsonify(error="Diagnostics not found."), 404
                return jsonify(_redact(job.diagnostics or {"research_id": job.id, "status": job.status}))

            try:
                limit = max(1, min(int(request.args.get("limit", 20)), 50))
            except ValueError:
                limit = 20
            recent = sorted(jobs.values(), key=lambda item: item.created, reverse=True)[:limit]
            return jsonify(
                jobs=[
                    {
                        "status": job.status,
                        "diagnostics": _redact(job.diagnostics or {"research_id": job.id}),
                    }
                    for job in recent
                ]
            )

    return app


app = create_app()

if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "5000"))
    app.run(host=host, port=port, debug=os.getenv("FLASK_DEBUG") == "1", threaded=True)
