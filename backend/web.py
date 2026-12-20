#!/usr/bin/env python3
"""Verdict Research website (Flask).

    python web.py                 # http://127.0.0.1:5000
    flask --app web run --debug

Jobs run in background threads. The browser starts one with POST /api/research
and polls GET /api/jobs/<id> for progress and the finished report.
Supabase is used for job persistence so jobs survive Render free-tier sleeping.

SaaS monetization: every user has a credit wallet (subscription + purchased
balances). Starting an investigation reserves credits first; a successful report
finalizes the reservation, a failed one releases and refunds it.
"""

from __future__ import annotations

import logging
import os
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
from verdict.credits import (
    CreditService,
    InsufficientCredits,
    MODE_COST,
    store_error_reason,
)
from verdict.errors import VerdictError
from verdict.payments import PaymentNotConfigured, PaymentService
from verdict.pipeline import RESEARCH_MODES, ResearchRequest, run_research

# "js-default" keeps raw HTML disabled, so scraped or AI text can never inject
# markup, and it refuses javascript: links.
_md = MarkdownIt("js-default", {"linkify": False})

JOB_TTL_SECONDS = 60 * 60  # finished jobs are forgotten after an hour
STALE_RESERVATION_SECONDS = 15 * 60  # held credits older than this are refunded
MAX_STEPS = 200

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Supabase client (service role: server-only, never exposed to the browser)
# ---------------------------------------------------------------------------
try:
    from supabase import Client, create_client
except Exception:  # pragma: no cover
    Client = None  # type: ignore
    create_client = None  # type: ignore


def _normalize_supabase_url(url: str) -> str:
    """Return the Supabase project base URL, without a REST/auth path suffix.

    The Supabase clients append ``/rest/v1`` and ``/auth/v1`` themselves. If
    ``SUPABASE_URL`` already contains one of those paths (or a trailing slash),
    every request becomes ``.../rest/v1/rest/v1/...`` and PostgREST answers
    ``PGRST125: Invalid path specified in request URL``. Normalising here makes
    a dashboard value with a stray suffix work instead of breaking the wallet.
    """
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

credit_service = CreditService(sb)
payment_service = PaymentService()


RELAY_SECRET = os.getenv("VERDICT_RELAY_SECRET", "").strip()
DEV_AUTH = os.getenv("VERDICT_DEV", "").strip() == "1"
_CRON_FALLBACK_WARNED = False

PLAN_ALLOWANCE = {"research_pro": 50, "business": 150}
PLAN_PRICES = {
    "research_pro": {"monthly": 1499, "annual": 14999},
    "business": {"monthly": 2999, "annual": 29999},
}

_webhook_events: set[str] = set()
_webhook_lock = threading.Lock()
_HANDLED_WEBHOOK_EVENTS = frozenset(
    {
        "checkout.session.completed",
        "invoice.paid",
        "invoice.payment_failed",
        "customer.subscription.updated",
        "customer.subscription.deleted",
    }
)


def _iso(value: object) -> str | None:
    """Stripe timestamps are unix seconds; Supabase expects ISO timestamps."""
    if value in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc).isoformat()
    except (TypeError, ValueError):
        return None


def _days_left(value: str | None) -> int | None:
    if not value:
        return None
    try:
        end = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return max(0, (end - datetime.now(timezone.utc)).days)


def _cron_secret() -> str:
    """Cron secret from Render's name, falling back to Vercel's name."""
    global _CRON_FALLBACK_WARNED
    verdict = os.getenv("VERDICT_CRON_SECRET", "").strip()
    if verdict:
        return verdict
    vercel = os.getenv("CRON_SECRET", "").strip()
    if vercel and not _CRON_FALLBACK_WARNED:
        logger.warning(
            "VERDICT_CRON_SECRET is not set; using CRON_SECRET from the Vercel cron configuration"
        )
        _CRON_FALLBACK_WARNED = True
    return vercel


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
        self.status = "queued"  # queued | running | done | error
        self.steps: list[str] = []
        self.error = ""
        self.title = ""
        self.markdown = ""
        self.html = ""
        self.sources: list[dict] = []
        self.models: list[str] = []
        self.stage_timings: dict = {}
        self.metrics: dict = {}
        self.reserved = False
        self.created = time.time()
        self.finished: float | None = None
        self.lock = threading.Lock()

    def progress(self, message: str) -> None:
        with self.lock:
            if len(self.steps) < MAX_STEPS:
                self.steps.append(message)

    def snapshot(self, since: int = 0) -> dict:
        with self.lock:
            data = {
                "id": self.id,
                "status": self.status,
                "steps": self.steps[since:],
                "step_count": len(self.steps),
                "mode": self.req.mode,
                "cost": MODE_COST.get(self.req.mode, 1),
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
                )
            return data


# ---------------------------------------------------------------------------
# Supabase job persistence helpers
# ---------------------------------------------------------------------------
def _supabase_update_job(job_id: str, data: dict) -> None:
    if sb is None:
        return
    try:
        sb.table("research_jobs").update(data).eq("id", job_id).execute()
    except Exception as exc:  # noqa: BLE001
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
    cost: int = 1,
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
                "cost": cost,
            }
        ).execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to create job %s: %s", job_id, exc)


def _supabase_record_investigation(job: Job) -> None:
    """Keep a durable record of delivered reports for wallet statistics."""
    if sb is None or not job.user_id:
        return
    try:
        sb.table("investigations").upsert(
            {
                "id": job.id,
                "user_id": job.user_id,
                "mode": job.req.mode,
                "cost": MODE_COST.get(job.req.mode, 1),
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


def _subscription_for_user(user_id: str, *, strict: bool = False) -> dict | None:
    """Return the user's current subscription.

    ``strict=True`` re-raises read failures so the wallet endpoint can report
    them instead of falsely rendering "No subscription" during an outage.
    """
    if sb is None:
        return None
    try:
        resp = (
            sb.table("subscriptions")
            .select("*")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .limit(10)
            .execute()
        )
        rows = resp.data or []
        for row in rows:
            if row.get("status") in ("active", "trialing", "past_due", "unpaid"):
                return row
        return rows[0] if rows else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to read subscription for %s: %s", user_id, exc)
        if strict:
            raise
        return None


def _subscription_by_stripe_id(subscription_id: str) -> dict | None:
    if sb is None or not subscription_id:
        return None
    try:
        resp = (
            sb.table("subscriptions")
            .select("*")
            .eq("stripe_subscription_id", subscription_id)
            .limit(1)
            .execute()
        )
        rows = resp.data or []
        return rows[0] if rows else None
    except Exception:  # noqa: BLE001
        return None


def _public_subscription(row: dict | None) -> dict | None:
    if not row:
        return None
    end = row.get("current_period_end")
    canceled = bool(row.get("cancel_at_period_end"))
    status = row.get("status") or "active"
    if canceled and status in ("active", "trialing"):
        display = "cancelled"
    else:
        display = str(status).replace("_", " ")
    plan = row.get("plan")
    interval = row.get("billing_interval")
    return {
        "id": row.get("id"),
        "plan": plan,
        "plan_label": "Research Pro" if plan == "research_pro" else "Business",
        "billing_interval": interval,
        "status": status,
        "display_status": display,
        "cancel_at_period_end": canceled,
        "credits_per_period": row.get("credits_per_period") or 0,
        "price_cents": PLAN_PRICES.get(plan, {}).get(interval),
        "current_period_start": row.get("current_period_start"),
        "current_period_end": end,
        "access_ends_at": end if (canceled or status in ("canceled", "expired", "unpaid")) else None,
        "days_remaining": _days_left(end),
        "canceled_at": row.get("canceled_at"),
        "started_at": row.get("created_at"),
        "last_credit_month": row.get("last_credit_month"),
        "stripe_subscription_id": row.get("stripe_subscription_id"),
        "has_stripe_subscription": bool(row.get("stripe_subscription_id")),
        "renews": not canceled and status in ("active", "trialing"),
    }


def _claim_webhook_event(event_id: str, event_type: str) -> bool:
    """True when this event has not been processed before."""
    if not event_id:
        return True
    if sb is None:
        with _webhook_lock:
            if event_id in _webhook_events:
                return False
            _webhook_events.add(event_id)
            return True
    try:
        result = sb.rpc(
            "verdict_claim_webhook_event",
            {"p_event_id": event_id, "p_type": event_type},
        ).execute().data
        if isinstance(result, list):
            return bool(result[0]) if result else False
        return bool(result)
    except Exception:  # noqa: BLE001
        logger.exception("Could not claim webhook event %s", event_id)
        raise


def _release_webhook_event(event_id: str, event_type: str) -> None:
    if not event_id:
        return
    with _webhook_lock:
        _webhook_events.discard(event_id)
        _webhook_events.discard(f"{event_type}:{event_id}")
    if sb is None:
        return
    try:
        sb.table("stripe_webhook_events").delete().eq("id", event_id).execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not release webhook claim %s: %s", event_id, exc)


def _plan_from_price(price_id: str) -> tuple[str | None, str | None]:
    for key, configured in payment_service.price_ids.items():
        if configured and configured == price_id:
            plan, interval = key.split(":", 1)
            return plan, interval
    return None, None


def _allowance_for(plan: str | None) -> int:
    return PLAN_ALLOWANCE.get(plan or "", 0) or PLAN_ALLOWANCE["research_pro"]


def _grant_subscription(
    user_id: str,
    plan: str | None,
    reference: str,
    *,
    reset: bool = True,
    amount_cents: int | None = None,
    subscription_id: str | None = None,
) -> bool:
    """Allocate monthly credits once per Stripe reference."""
    allowance = _allowance_for(plan)
    if not allowance or not user_id:
        return False
    granted = credit_service.grant_credits(
        user_id,
        allowance,
        kind="subscription",
        type="subscription_grant",
        reference=reference,
        reset=reset,
        amount_cents=amount_cents,
        description=f"Monthly {PLAN_ALLOWANCE.get(plan or '', allowance)} credits",
    )
    if granted and sb is not None and subscription_id:
        try:
            sb.table("subscriptions").update(
                {"last_credit_month": datetime.now(timezone.utc).strftime("%Y-%m")}
            ).eq("stripe_subscription_id", subscription_id).execute()
        except Exception:  # noqa: BLE001
            pass
    return granted


def _process_checkout_session(data: dict) -> dict:
    metadata = data.get("metadata") or {}
    user_id = metadata.get("user_id") or data.get("client_reference_id")
    kind = metadata.get("kind")
    session_id = data.get("id")
    result = {"kind": kind, "granted": False, "error": ""}

    if not user_id:
        result["error"] = "This checkout is not linked to an account."
        return result

    if kind == "credits":
        try:
            quantity = int(metadata.get("quantity") or 0)
        except (TypeError, ValueError):
            result["error"] = "This checkout has no credit quantity."
            return result
        if quantity <= 0:
            result["error"] = "This checkout has no credit quantity."
            return result
        amount_cents = int(metadata.get("total_cents") or 0) or None
        result["granted"] = bool(
            credit_service.grant_credits(
                user_id,
                quantity,
                kind="purchased",
                type="purchase",
                reference=session_id,
                amount_cents=amount_cents,
                description=f"{quantity} research credits purchased",
            )
        )
        credit_service.set_plan(user_id, "pay_as_you_go")
        if sb is not None:
            try:
                sb.table("payments").update(
                    {"status": "succeeded"}
                ).eq("provider_session_id", session_id).execute()
            except Exception:  # noqa: BLE001
                pass
        return result

    if kind == "subscription":
        plan = metadata.get("plan")
        if plan not in PLAN_ALLOWANCE:
            result["error"] = "This checkout has an invalid subscription plan."
            return result
        interval = metadata.get("interval")
        subscription_id = data.get("subscription")
        result["granted"] = bool(
            credit_service.grant_credits(
                user_id,
                _allowance_for(plan),
                kind="subscription",
                type="subscription_grant",
                reference=session_id,
                reset=True,
                amount_cents=int(metadata.get("total_cents") or 0) or None,
                description=f"First month of {plan or 'subscription'} credits",
            )
        )
        credit_service.set_plan(user_id, plan if plan in PLAN_ALLOWANCE else "research_pro")
        if sb is not None and subscription_id:
            existing = _subscription_by_stripe_id(subscription_id)
            record = {
                "user_id": user_id,
                "plan": plan,
                "billing_interval": interval,
                "status": "active",
                "credits_per_period": _allowance_for(plan),
                "stripe_subscription_id": subscription_id,
                "stripe_customer_id": data.get("customer") or None,
                "last_invoice_id": data.get("invoice") or None,
                "last_credit_month": datetime.now(timezone.utc).strftime("%Y-%m"),
            }
            try:
                if existing:
                    sb.table("subscriptions").update(record).eq(
                        "id", existing["id"]
                    ).execute()
                else:
                    sb.table("subscriptions").insert(record).execute()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not store subscription: %s", exc)
            try:
                state = payment_service.retrieve_subscription(subscription_id)
                _apply_stripe_subscription(state, user_id=user_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not refresh subscription state: %s", exc)
        return result

    result["error"] = "Unsupported checkout type."
    return result


def _sync_plan_after_subscription_end(user_id: str | None) -> None:
    if not user_id:
        return
    summary = credit_service.wallet_summary(user_id)
    plan = "pay_as_you_go" if summary["purchased_total"] > 0 else "free"
    credit_service.set_plan(user_id, plan)


def _ensure_free_credits(user_id: str) -> None:
    try:
        credit_service.ensure_free_credits(user_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not grant complimentary credits to %s: %s", user_id, exc)


def _apply_stripe_subscription(state: dict, user_id: str | None = None) -> None:
    """Persist the authoritative Stripe subscription state."""
    if sb is None:
        return
    sub_id = state.get("id") or ""
    if not sub_id:
        return
    plan, interval = _plan_from_price(state.get("price_id") or "")
    meta = state.get("metadata") or {}
    plan = plan or meta.get("plan")
    interval = interval or meta.get("interval")
    data = {
        "status": state.get("status") or "active",
        "cancel_at_period_end": bool(state.get("cancel_at_period_end")),
        "current_period_start": _iso(state.get("current_period_start")),
        "current_period_end": _iso(state.get("current_period_end")),
        "stripe_customer_id": state.get("customer") or None,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if state.get("canceled_at"):
        data["canceled_at"] = _iso(state["canceled_at"])
    if plan in PLAN_ALLOWANCE:
        data["plan"] = plan
        data["credits_per_period"] = PLAN_ALLOWANCE[plan]
    if interval in ("monthly", "annual"):
        data["billing_interval"] = interval

    existing = _subscription_by_stripe_id(sub_id)
    try:
        if existing:
            sb.table("subscriptions").update(data).eq("id", existing["id"]).execute()
        elif user_id:
            sb.table("subscriptions").insert(
                {
                    **data,
                    "user_id": user_id,
                    "plan": plan or "research_pro",
                    "billing_interval": interval or "monthly",
                    "credits_per_period": PLAN_ALLOWANCE.get(plan or "research_pro", 50),
                    "stripe_subscription_id": sub_id,
                    "last_credit_month": datetime.now(timezone.utc).strftime("%Y-%m"),
                }
            ).execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to persist Stripe subscription %s: %s", sub_id, exc)
        return

    if sb is not None and user_id and state.get("status") in ("active", "trialing"):
        credit_service.set_plan(user_id, plan if plan in PLAN_ALLOWANCE else "research_pro")
        try:
            sb.table("subscriptions").update({"status": "canceled"}).eq(
                "user_id", user_id
            ).neq("stripe_subscription_id", sub_id).in_(
                "status", ["active", "trialing"]
            ).execute()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not retire old subscriptions for %s: %s", user_id, exc)


def _public_transaction(row: dict) -> dict:
    """Map an immutable ledger row to the wallet's display fields."""
    kind = row.get("type") or "adjustment"
    labels = {
        "free_grant": "Complimentary investigation credits",
        "subscription_grant": "Subscription credits",
        "purchase": "Credit purchase",
        "reservation": "Research credit used",
        "consumption": "Research credit used",
        "refund": "Investigation refund",
        "adjustment": "Credit adjustment",
    }
    categories = {
        "free_grant": "free_grant",
        "subscription_grant": "subscription_renewal",
        "purchase": "credit_purchase",
        "reservation": "research_consumption",
        "consumption": "research_consumption",
        "refund": "refund",
        "adjustment": "adjustment",
    }
    mode = row.get("mode")
    description = row.get("description") or labels.get(kind, "Credit adjustment")
    if mode and kind in ("reservation", "consumption"):
        description = f"{mode.capitalize()} research"
    return {
        "id": row.get("id"),
        "type": kind,
        "category": categories.get(kind, "adjustment"),
        "description": description,
        "credits": int(row.get("amount") or 0),
        "amount_cents": row.get("amount_cents"),
        "currency": row.get("currency") or "usd",
        "status": row.get("status") or "completed",
        "reference": row.get("payment_reference"),
        "investigation_id": row.get("investigation_id"),
        "balance_after": row.get("balance_after"),
        "created_at": row.get("created_at"),
    }


def _researches_completed(user_id: str) -> int:
    if sb is None:
        return 0
    for table in ("investigations", "credit_reservations"):
        try:
            query = sb.table(table).select("id", count="exact").eq("user_id", user_id)
            if table == "investigations":
                query = query.eq("status", "completed")
            else:
                query = query.eq("status", "finalized")
            resp = query.limit(1).execute()
            return int(resp.count or 0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not count completed research from %s: %s", table, exc)
    return 0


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
        try:
            result = run_research(job.req, app.config["SETTINGS"], job.progress)
            html = _md.render(result.markdown)
            with job.lock:
                job.title = result.title
                job.markdown = result.markdown
                job.html = html
                job.sources = result.sources
                job.models = result.models
                job.stage_timings = getattr(result, "stage_timings", {}) or {}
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

            # Finalize credits only after a report was actually delivered.
            if job.reserved and job.user_id:
                credit_service.finalize(job.user_id, job.id)
        except VerdictError as exc:
            with job.lock:
                job.error = str(exc)
                job.status = "error"
            # Refund the reserved credits: no report was delivered.
            if job.reserved and job.user_id:
                credit_service.release_and_refund(
                    job.user_id, job.id, reason="investigation failed"
                )
        except Exception:  # never leak internals to the browser
            logger.exception("Research job %s crashed", job.id)
            with job.lock:
                job.error = "Something went wrong while researching. Please try again."
                job.status = "error"
            if job.reserved and job.user_id:
                credit_service.release_and_refund(
                    job.user_id, job.id, reason="investigation crashed"
                )
        finally:
            job.finished = time.time()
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
                            "stage_timings": job.stage_timings,
                            "metrics": job.metrics,
                            "updated_at": "now()",
                        },
                    )
                except Exception:  # noqa: BLE001
                    pass

    # ------------------------------------------------------------------ pages

    @app.get("/")
    def index():
        return jsonify(
            name="Verdict research API",
            version=__version__,
            modes=list(RESEARCH_MODES.keys()),
        )

    # ------------------------------------------------------------------ status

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
                name: {
                    "credits": meta["credits"],
                    "target_seconds": meta["target_seconds"],
                }
                for name, meta in RESEARCH_MODES.items()
            },
            payments=payment_service.config_status(),
        )

    @app.get("/healthz")
    def health():
        return jsonify(ok=True)

    # ----------------------------------------------------------------- pricing

    @app.get("/api/pricing")
    def pricing():
        """Public pricing (server-side source of truth)."""
        from verdict.wallet import calculate_price

        cfg = app.config["SETTINGS"]
        payg = cfg.PRICING["pay_as_you_go"]
        tiers = [
            {"quantity": int(qty), "unit_price": price, "total": round(int(qty) * price, 2)}
            for qty, price in sorted(payg["pricing_tiers"].items(), key=lambda i: int(i[0]))
        ]
        return jsonify(
            free=cfg.PRICING["free"],
            pay_as_you_go={**payg, "tiers": tiers},
            research_pro=cfg.PRICING["research_pro"],
            business=cfg.PRICING["business"],
            mode_costs=MODE_COST,
        )

    @app.post("/api/pricing/quote")
    def pricing_quote():
        """Server-calculated quote. The client never sets the total."""
        from verdict.wallet import calculate_price

        payload = request.get_json(silent=True) or {}
        plan = str(payload.get("plan") or "").strip()
        quantity = payload.get("quantity")
        try:
            quantity = int(quantity) if quantity is not None else None
        except (TypeError, ValueError):
            return jsonify(error="quantity must be an integer"), 400
        try:
            quote = calculate_price(
                plan,
                quantity=quantity,
                monthly=bool(payload.get("monthly", True)),
            )
        except (KeyError, ValueError) as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(quote)

    # ------------------------------------------------------------------ wallet

    @app.get("/api/wallet")
    def wallet():
        user = _user_from_request()
        if user is None:
            return jsonify(error="Please log in."), 401
        user_id = user["id"]
        # A failed complimentary grant must not hide an otherwise healthy wallet.
        _ensure_free_credits(user_id)
        try:
            balance = credit_service.get_wallet(user_id, strict=True)
            plan = credit_service.get_plan(user_id, strict=True)
            summary = credit_service.wallet_summary(user_id, strict=True)
            subscription = _subscription_for_user(user_id, strict=True)
            subscription = _public_subscription(subscription)
            researches_completed = _researches_completed(user_id)
        except Exception as exc:  # noqa: BLE001
            # Never answer 200 with zeros when the database read failed: that is
            # indistinguishable from a real empty balance and hides outages.
            logger.error("Wallet read failed for %s: %s", user_id, exc)
            return (
                jsonify(
                    error=(
                        "Your wallet could not be loaded right now because the credit "
                        "store is unavailable. Please try again in a moment."
                    ),
                    code="wallet_unavailable",
                    reason=getattr(exc, "reason", None) or store_error_reason(exc),
                ),
                503,
            )
        return jsonify(
            subscription_credits=balance.subscription_credits,
            purchased_credits=balance.purchased_credits,
            total=balance.total,
            mode_costs=MODE_COST,
            plan=plan,
            free_light_available=False,
            summary=summary,
            subscription=subscription,
            researches_completed=researches_completed,
        )

    @app.get("/api/transactions")
    def transactions():
        user = _user_from_request()
        if user is None:
            return jsonify(error="Please log in."), 401
        try:
            limit = max(1, min(int(request.args.get("limit", 20)), 100))
            offset = max(0, int(request.args.get("offset", 0)))
        except ValueError:
            limit, offset = 20, 0
        rows, total = credit_service.search_transactions(
            user["id"],
            query=request.args.get("q", ""),
            type=request.args.get("type", ""),
            status=request.args.get("status", ""),
            limit=limit,
            offset=offset,
        )
        return jsonify(
            transactions=[_public_transaction(row) for row in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/payments")
    def payments():
        user = _user_from_request()
        if user is None:
            return jsonify(error="Please log in."), 401
        return jsonify(payments=credit_service.payments(user["id"]))

    # ------------------------------------------------------------- research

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
        _ensure_free_credits(user_id)
        cost = MODE_COST[mode]
        job_id = uuid4().hex

        job = Job(req, user_id=user_id)
        job.id = job_id

        try:
            reservation = credit_service.reserve(user_id, job_id, mode)
            job.reserved = True
        except InsufficientCredits as exc:
            return jsonify(
                error=str(exc),
                required=exc.required,
                available=exc.available,
                mode=mode,
            ), 402
        except Exception as exc:  # noqa: BLE001 - no credits were reserved
            logger.exception("Credit reservation failed for %s", user_id)
            return (
                jsonify(
                    error=(
                        "Research cannot start right now because the credit store is "
                        "unavailable. No credits were used. Please try again in a moment."
                    ),
                    code="credit_store_unavailable",
                    reason=getattr(exc, "reason", None) or store_error_reason(exc),
                ),
                503,
            )

        with jobs_lock:
            jobs[job_id] = job
        try:
            _supabase_create_job(job_id, user_id, "queued", [], mode=mode, cost=cost)
            pool.submit(work, job)
        except Exception as exc:  # noqa: BLE001
            with jobs_lock:
                jobs.pop(job_id, None)
            if job.reserved and job.user_id:
                credit_service.release_and_refund(
                    job.user_id, job.id, reason="investigation could not start"
                )
            _supabase_update_job(
                job_id, {"status": "error", "error": "Investigation could not start."}
            )
            logger.exception("Could not queue investigation %s", job_id)
            return jsonify(error="Could not start investigation. Please try again."), 500

        return (
            jsonify(
                id=job_id,
                mode=mode,
                cost=cost,
            ),
            202,
        )

    @app.get("/api/jobs/<job_id>")
    def poll(job_id: str):
        user = _user_from_request()
        if user is None:
            return jsonify(error="Please log in."), 401

        with jobs_lock:
            job = jobs.get(job_id)

        # A job is private to the account that started it.
        if job is not None and job.user_id and job.user_id != user["id"]:
            return jsonify(error="That job expired or doesn't exist."), 404

        if job is not None:
            try:
                since = max(0, int(request.args.get("since", 0)))
            except ValueError:
                since = 0
            return jsonify(job.snapshot(since))

        job_data = _supabase_get_job(job_id)
        if job_data is not None and job_data.get("user_id") not in (None, user["id"]):
            job_data = None
        if job_data is not None:
            return jsonify(
                id=job_data["id"],
                status=job_data.get("status", "queued"),
                steps=job_data.get("progress", []),
                step_count=len(job_data.get("progress", []) or []),
                mode=job_data.get("mode", "light"),
                cost=job_data.get("cost", 1),
                title=job_data.get("title") or "",
                markdown=job_data.get("markdown") or "",
                html=job_data.get("html") or "",
                sources=job_data.get("sources") or [],
                models=job_data.get("models") or [],
                stage_timings=job_data.get("stage_timings") or {},
                error=job_data.get("error", ""),
            )

        return jsonify(error="That job expired or doesn't exist."), 404

    # --------------------------------------------------------------- checkout

    @app.post("/api/checkout/credits")
    def checkout_credits():
        user = _user_from_request()
        if user is None:
            return jsonify(error="Please log in."), 401

        payload = request.get_json(silent=True) or {}
        try:
            quantity = int(payload.get("quantity"))
        except (TypeError, ValueError):
            return jsonify(error="Choose a credit quantity."), 400

        from verdict.wallet import calculate_price

        try:
            quote = calculate_price("pay_as_you_go", quantity=quantity)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

        # Record a pending payment so the webhook can be matched idempotently.
        payment_id = None
        if sb is not None:
            try:
                resp = (
                    sb.table("payments")
                    .insert(
                        {
                            "user_id": user["id"],
                            "kind": "credits",
                            "plan": "pay_as_you_go",
                            "credit_amount": quantity,
                            "amount_cents": quote["total_cents"],
                            "currency": "usd",
                            "status": "pending",
                            "provider": "stripe",
                        }
                    )
                    .execute()
                )
                payment_id = (resp.data or [{}])[0].get("id")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not record pending payment: %s", exc)

        try:
            checkout = payment_service.create_credit_checkout(
                user_id=user["id"],
                email=(user.get("email") or "") if isinstance(user, dict) else "",
                quantity=quantity,
                unit_price_cents=quote["unit_price_cents"],
                total_cents=quote["total_cents"],
            )
        except PaymentNotConfigured as exc:
            return jsonify(error=str(exc), quote=quote, payment_id=payment_id), 503

        if sb is not None and payment_id:
            try:
                sb.table("payments").update(
                    {"provider_session_id": checkout.session_id}
                ).eq("id", payment_id).execute()
            except Exception:  # noqa: BLE001
                pass

        return jsonify(url=checkout.url, session_id=checkout.session_id, quote=quote)

    @app.post("/api/checkout/subscription")
    def checkout_subscription():
        user = _user_from_request()
        if user is None:
            return jsonify(error="Please log in."), 401

        payload = request.get_json(silent=True) or {}
        plan = str(payload.get("plan") or "").strip()
        # Accept either an explicit interval or the UI's `annual` boolean.
        if payload.get("interval"):
            interval = str(payload.get("interval")).strip()
        else:
            interval = "annual" if payload.get("annual") else "monthly"
        if plan not in ("research_pro", "business") or interval not in ("monthly", "annual"):
            return jsonify(error="Invalid plan or interval."), 400

        try:
            checkout = payment_service.create_subscription_checkout(
                user_id=user["id"],
                email=(user.get("email") or "") if isinstance(user, dict) else "",
                plan=plan,
                interval=interval,
            )
        except PaymentNotConfigured as exc:
            return jsonify(error=str(exc)), 503
        return jsonify(url=checkout.url, session_id=checkout.session_id)

    @app.post("/api/checkout/confirm")
    def checkout_confirm():
        user = _user_from_request()
        if user is None:
            return jsonify(error="Please log in."), 401
        payload = request.get_json(silent=True) or {}
        session_id = str(payload.get("session_id") or "").strip()
        if not session_id:
            return jsonify(error="Missing checkout session."), 400
        session = payment_service.retrieve_checkout_session(session_id)
        if not session or (session.get("id") and session.get("id") != session_id):
            return jsonify(error="Could not verify this checkout session."), 400
        metadata = session.get("metadata") or {}
        status = session.get("payment_status")
        if status not in ("paid", "no_payment_required"):
            return jsonify(error="This checkout is not paid yet."), 409
        if metadata.get("kind") == "credits" and status != "paid":
            return jsonify(error="This checkout is not paid yet."), 409
        owner = metadata.get("user_id") or session.get("client_reference_id")
        if not owner or owner != user["id"]:
            return jsonify(error="This checkout does not belong to this account."), 403
        try:
            result = _process_checkout_session(session)
        except Exception as exc:  # noqa: BLE001 - the credit store is the fallible part
            # Stripe has already taken the money, so a database failure must not
            # become an opaque HTML 500. Report it as JSON and let the page retry:
            # granting is idempotent on the Stripe session id, so the retry can
            # never double-credit the purchase.
            logger.exception("Checkout confirmation failed for %s", session_id)
            return (
                jsonify(
                    error=(
                        "Your payment went through, but the credits could not be added "
                        "yet because the credit store is unavailable. Reload this page "
                        "in a moment; the same purchase can only be credited once."
                    ),
                    code="credit_store_unavailable",
                    reason=getattr(exc, "reason", None) or store_error_reason(exc),
                ),
                503,
            )
        if result.get("error"):
            return jsonify(error=result["error"]), 400
        try:
            wallet = credit_service.get_wallet(user["id"])
        except Exception as exc:  # noqa: BLE001
            logger.exception("Wallet read failed after checkout confirm for %s", session_id)
            return (
                jsonify(
                    ok=True,
                    granted=bool(result.get("granted")),
                    kind=result.get("kind") or "credits",
                    purchased_credits=None,
                ),
                200,
            )
        return jsonify(
            ok=True,
            granted=bool(result.get("granted")),
            kind=result.get("kind") or "credits",
            purchased_credits=wallet.purchased_credits,
            subscription_credits=wallet.subscription_credits,
            total=wallet.total,
        )


    def _owned_subscription(user_id: str, response):
        row = _subscription_for_user(user_id)
        if not row:
            response["error"] = "You do not have a subscription to manage."
            return None
        if not row.get("stripe_subscription_id"):
            response["error"] = "This subscription is not linked to Stripe yet."
            return None
        return row

    @app.post("/api/subscription/portal")
    def subscription_portal():
        user = _user_from_request()
        if user is None:
            return jsonify(error="Please log in."), 401
        error: dict = {}
        row = _owned_subscription(user["id"], error)
        if row is None:
            return jsonify(error), 400

        customer_id = row.get("stripe_customer_id")
        if not customer_id:
            try:
                state = payment_service.retrieve_subscription(row["stripe_subscription_id"])
                customer_id = state.get("customer")
                if customer_id and sb is not None:
                    sb.table("subscriptions").update(
                        {"stripe_customer_id": customer_id}
                    ).eq("id", row["id"]).execute()
            except PaymentNotConfigured as exc:
                return jsonify(error=str(exc)), 503
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not resolve Stripe customer: %s", exc)
        if not customer_id:
            return jsonify(
                error="Billing details are not ready yet. Please try again after your next invoice."
            ), 400

        try:
            portal = payment_service.create_billing_portal(
                customer_id, f"{payment_service.app_url}/wallet"
            )
        except PaymentNotConfigured as exc:
            return jsonify(error=str(exc)), 503
        return jsonify(url=portal.url)

    @app.post("/api/subscription/cancel")
    def subscription_cancel():
        user = _user_from_request()
        if user is None:
            return jsonify(error="Please log in."), 401
        error: dict = {}
        row = _owned_subscription(user["id"], error)
        if row is None:
            return jsonify(error), 400
        if row.get("status") in ("canceled", "expired", "incomplete_expired"):
            return jsonify(error="This subscription has already ended."), 400
        if row.get("cancel_at_period_end"):
            return jsonify(
                error="This subscription is already scheduled to cancel.",
                subscription=_public_subscription(row),
            ), 400

        try:
            state = payment_service.cancel_subscription(row["stripe_subscription_id"])
        except PaymentNotConfigured as exc:
            return jsonify(error=str(exc)), 503
        except Exception as exc:  # noqa: BLE001
            logger.warning("Stripe cancellation failed: %s", exc)
            return jsonify(error="Stripe could not cancel the subscription. Please try again."), 502

        _apply_stripe_subscription(state, user_id=user["id"])
        updated = _subscription_by_stripe_id(row["stripe_subscription_id"]) or row
        return jsonify(subscription=_public_subscription(updated))

    @app.post("/api/subscriptions/allocate")
    def allocate_credits():
        """Monthly allocation job for annual plans (and missed monthly invoices).

        Protected by VERDICT_CRON_SECRET (or Vercel's CRON_SECRET). Credits are granted once per
        subscription and calendar month; the ledger reference is the idempotency
        key, so duplicate runs never allocate twice.
        """
        supplied = request.headers.get("X-Cron-Secret", "").strip()
        secret = _cron_secret()
        if not secret or not secrets.compare_digest(supplied, secret):
            return jsonify(error="Unauthorized"), 401
        if sb is None:
            return jsonify(allocated=0, skipped=0)

        month = datetime.now(timezone.utc).strftime("%Y-%m")
        now = datetime.now(timezone.utc)
        try:
            rows = (
                sb.table("subscriptions")
                .select("*")
                .in_("status", ["active", "trialing"])
                .execute()
                .data
                or []
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Credit allocation could not list subscriptions: %s", exc)
            return jsonify(error="Could not read subscriptions"), 502

        allocated, skipped = 0, 0
        for row in rows:
            if row.get("last_credit_month") == month:
                skipped += 1
                continue
            start, end = row.get("current_period_start"), row.get("current_period_end")
            if start and str(start) > now.isoformat():
                skipped += 1
                continue
            if end and str(end)[:10] < now.date().isoformat():
                skipped += 1
                continue
            reference = f"monthly:{row.get('id')}:{month}"
            if _grant_subscription(
                row["user_id"],
                row.get("plan"),
                reference,
                subscription_id=row.get("stripe_subscription_id"),
                description=f"Monthly credits for {month}",
            ):
                allocated += 1
            else:
                skipped += 1
        return jsonify(allocated=allocated, skipped=skipped, month=month)

    @app.post("/api/admin/reconcile-payments")
    def reconcile_payments():
        supplied = request.headers.get("X-Cron-Secret", "").strip()
        secret = _cron_secret()
        if not secret or not secrets.compare_digest(supplied, secret):
            return jsonify(error="Unauthorized"), 401
        if sb is None:
            return jsonify(checked=0, granted=0)

        try:
            rows = (
                sb.table("payments")
                .select("*")
                .eq("status", "pending")
                .execute()
                .data
                or []
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Reconcile could not list payments: %s", exc)
            return jsonify(error="Could not read payments"), 502

        checked = granted = 0
        for row in rows:
            session_id = row.get("provider_session_id")
            if not session_id:
                continue
            checked += 1
            session = payment_service.retrieve_checkout_session(session_id)
            if not session or session.get("payment_status") != "paid":
                continue
            metadata = session.get("metadata") or {}
            user_id = row.get("user_id") or session.get("client_reference_id") or metadata.get("user_id")
            if not user_id or row.get("kind") != "credits":
                continue
            quantity = int(row.get("credit_amount") or metadata.get("quantity") or 0)
            if credit_service.grant_credits(
                user_id,
                quantity,
                kind="purchased",
                type="purchase",
                reference=session_id,
                amount_cents=row.get("amount_cents"),
                description=f"{quantity} research credits purchased",
            ):
                granted += 1
            credit_service.set_plan(user_id, "pay_as_you_go")
            try:
                sb.table("payments").update({"status": "succeeded"}).eq("id", row["id"]).execute()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Reconcile could not update payment %s: %s", row.get("id"), exc)

        return jsonify(checked=checked, granted=granted)

    @app.post("/api/admin/sweep-reservations")
    def sweep_reservations():
        """Refund held reservations whose worker never reported back.

        Protected by VERDICT_CRON_SECRET (or Vercel's CRON_SECRET). A deploy or crash can kill a running
        job before it refunds its own reservation; this sweep catches those
        orphans after the maximum research time has elapsed.
        """
        supplied = request.headers.get("X-Cron-Secret", "").strip()
        secret = _cron_secret()
        if not secret or not secrets.compare_digest(supplied, secret):
            return jsonify(error="Unauthorized"), 401

        stale = credit_service.stale_reservations(STALE_RESERVATION_SECONDS)
        released = 0
        for row in stale:
            investigation_id = row.get("investigation_id")
            user_id = row.get("user_id")
            if not investigation_id or not user_id:
                continue
            if credit_service.release_and_refund(
                user_id, investigation_id, reason="stale reservation"
            ):
                released += 1
        return jsonify(
            checked=len(stale),
            released=released,
            older_than_seconds=STALE_RESERVATION_SECONDS,
        )

    # --------------------------------------------------------------- webhooks

    @app.post("/api/webhooks/stripe")
    def stripe_webhook():
        payload = request.get_data()
        signature = request.headers.get("Stripe-Signature", "")
        event = payment_service.verify_webhook(payload, signature)
        if event is None:
            return jsonify(error="Invalid signature"), 400

        if hasattr(event, "to_dict"):
            event = event.to_dict()
        event_type = event.get("type", "")
        event_id = event.get("id") or ""
        if event_type not in _HANDLED_WEBHOOK_EVENTS:
            logger.info("Ignoring Stripe webhook event %s (%s)", event_id, event_type)
            return jsonify(ok=True)

        data = (event.get("data") or {}).get("object") or {}
        metadata = data.get("metadata") or {}

        try:
            claimed = _claim_webhook_event(event_id, event_type)
        except Exception:  # noqa: BLE001
            return jsonify(error="Could not record webhook event"), 500
        if not claimed:
            return jsonify(ok=True)

        try:
            if event_type == "checkout.session.completed":
                _process_checkout_session(data)

            elif event_type == "invoice.paid":
                sub_details = data.get("subscription_details") or {}
                inv_meta = sub_details.get("metadata") or metadata or {}
                user_id = inv_meta.get("user_id")
                plan = inv_meta.get("plan")
                invoice_id = data.get("id")
                subscription_id = data.get("subscription") or sub_details.get("subscription")

                row = _subscription_by_stripe_id(subscription_id or "")
                if row:
                    user_id = user_id or row.get("user_id")
                    plan = plan or row.get("plan")
                    if invoice_id and row.get("last_invoice_id") == invoice_id:
                        return jsonify(ok=True)
                    month = datetime.now(timezone.utc).strftime("%Y-%m")
                    if row.get("last_credit_month") == month:
                        if sb is not None and invoice_id:
                            sb.table("subscriptions").update(
                                {"last_invoice_id": invoice_id}
                            ).eq("id", row["id"]).execute()
                        return jsonify(ok=True)

                if not user_id:
                    logger.warning("Invoice without a user: %s", invoice_id)
                    return jsonify(ok=True)

                amount_cents = data.get("amount_paid")
                _grant_subscription(
                    user_id,
                    plan,
                    invoice_id or event_id,
                    amount_cents=int(amount_cents) if amount_cents is not None else None,
                    subscription_id=subscription_id,
                )
                if sb is not None and subscription_id:
                    try:
                        sb.table("subscriptions").update(
                            {
                                "status": "active",
                                "last_invoice_id": invoice_id,
                                "current_period_start": _iso(data.get("period_start")),
                                "current_period_end": _iso(data.get("period_end")),
                            }
                        ).eq("stripe_subscription_id", subscription_id).execute()
                    except Exception:  # noqa: BLE001
                        pass

            elif event_type == "invoice.payment_failed":
                sub_details = data.get("subscription_details") or {}
                subscription_id = data.get("subscription") or sub_details.get("subscription")
                row = _subscription_by_stripe_id(subscription_id or "")
                user_id = metadata.get("user_id") or (row or {}).get("user_id")
                if sb is not None:
                    try:
                        query = sb.table("subscriptions").update({"status": "past_due"})
                        if subscription_id:
                            query = query.eq("stripe_subscription_id", subscription_id)
                        elif user_id:
                            query = query.eq("user_id", user_id)
                        else:
                            query = None
                        if query is not None:
                            query.execute()
                    except Exception:  # noqa: BLE001
                        pass

            elif event_type == "customer.subscription.updated":
                subscription_id = data.get("id")
                row = _subscription_by_stripe_id(subscription_id or "")
                user_id = metadata.get("user_id") or (row or {}).get("user_id")
                state = payment_service.subscription_state(data)
                _apply_stripe_subscription(state, user_id=user_id)
                if state.get("status") in ("canceled", "expired", "incomplete_expired"):
                    if user_id:
                        credit_service.clear_subscription_credits(
                            user_id, reference=f"cancel:{subscription_id}"
                        )
                        _sync_plan_after_subscription_end(user_id)

            elif event_type == "customer.subscription.deleted":
                subscription_id = data.get("id")
                row = _subscription_by_stripe_id(subscription_id or "")
                user_id = metadata.get("user_id") or (row or {}).get("user_id")
                if sb is not None:
                    try:
                        query = sb.table("subscriptions").update(
                            {
                                "status": "canceled",
                                "canceled_at": _iso(data.get("canceled_at"))
                                or datetime.now(timezone.utc).isoformat(),
                                "cancel_at_period_end": False,
                            }
                        )
                        if subscription_id:
                            query = query.eq("stripe_subscription_id", subscription_id)
                        elif user_id:
                            query = query.eq("user_id", user_id)
                        else:
                            query = None
                        if query is not None:
                            query.execute()
                    except Exception:  # noqa: BLE001
                        pass
                if user_id:
                    credit_service.clear_subscription_credits(
                        user_id, reference=f"deleted:{subscription_id or event_id}"
                    )
                    _sync_plan_after_subscription_end(user_id)

        except Exception:  # noqa: BLE001
            logger.exception("Webhook handling failed for %s", event_type)
            _release_webhook_event(event_id, event_type)
            return jsonify(error="Could not process webhook"), 500

        return jsonify(ok=True)

    return app


app = create_app()

if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "5000"))
    app.run(host=host, port=port, debug=os.getenv("FLASK_DEBUG") == "1", threaded=True)
