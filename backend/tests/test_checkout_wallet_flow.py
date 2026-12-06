"""End-to-end: a paid Stripe checkout is confirmed and shows up in the wallet.

These tests run the real Flask handlers with the real ``CreditService`` database
path, against an in-memory fake of the Supabase PostgREST client and the
``verdict_*`` credit functions. That covers the production flow that the
in-memory fallback tests cannot: table reads/writes, the atomic grant RPC, the
ledger summary query, and the idempotency of both the free grant and a replayed
checkout confirmation.
"""

from datetime import datetime, timezone
from uuid import uuid4

import pytest

import web as web_module
from verdict.config import Settings
from verdict.credits import CreditService

USER = "flow-user"


# ---------------------------------------------------------------------------
# Fake Supabase client (PostgREST subset + credit RPCs)
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count


class _FakeRpcCall:
    """Mirror supabase-py's ``sb.rpc(name, params).execute()`` shape."""

    def __init__(self, db, name, params):
        self._db = db
        self._name = name
        self._params = params

    def execute(self):
        return _FakeResponse(self._db.run_rpc(self._name, self._params))


class _FakeQuery:
    def __init__(self, db, table):
        self._db = db
        self._table = table
        self._action = "select"
        self._payload = None
        self._filters = []
        self._limit = None
        self._range = None
        self._order = None
        self._wants_count = False

    # -- builder API used by CreditService and the Flask handlers ----------

    def select(self, *columns, count=None):
        self._action = "select"
        self._wants_count = bool(count)
        return self

    def insert(self, rows):
        self._action = "insert"
        self._payload = rows if isinstance(rows, list) else [rows]
        return self

    def upsert(self, row):
        self._action = "upsert"
        self._payload = row
        return self

    def update(self, values):
        self._action = "update"
        self._payload = values
        return self

    def eq(self, column, value):
        self._filters.append((column, "eq", value))
        return self

    def lt(self, column, value):
        self._filters.append((column, "lt", value))
        return self

    def neq(self, column, value):
        self._filters.append((column, "neq", value))
        return self

    def in_(self, column, values):
        self._filters.append((column, "in", list(values)))
        return self

    def order(self, column, desc=False):
        self._order = (column, desc)
        return self

    def limit(self, limit):
        self._limit = limit
        return self

    def range(self, start, end):
        self._range = (start, end)
        return self

    def execute(self):
        rows = self._db.tables.setdefault(self._table, [])
        if self._action == "insert":
            inserted = [self._db.insert(self._table, dict(row)) for row in self._payload]
            rows.extend(inserted)
            return _FakeResponse(inserted)
        if self._action == "upsert":
            row = dict(self._payload)
            key = "user_id" if self._table == "credit_wallets" else "id"
            existing = next((r for r in rows if r.get(key) == row.get(key)), None)
            if existing is None:
                existing = self._db.insert(self._table, row)
                rows.append(existing)
            else:
                existing.update(row)
            return _FakeResponse([existing])

        matched = [row for row in rows if self._matches(row)]
        if self._action == "update":
            for row in matched:
                row.update(self._payload)
                row["updated_at"] = self._now()
            return _FakeResponse(matched)

        total = len(matched)
        if self._order:
            column, desc = self._order
            matched.sort(key=lambda row: row.get(column) or "", reverse=desc)
        if self._range:
            start, end = self._range
            matched = matched[start : end + 1]
        if self._limit is not None:
            matched = matched[: self._limit]
        return _FakeResponse(
            [dict(row) for row in matched], count=total if self._wants_count else None
        )

    # -- helpers ----------------------------------------------------------

    def _matches(self, row):
        for column, operator, expected in self._filters:
            actual = row.get(column)
            if operator == "eq" and actual != expected:
                return False
            if operator == "neq" and actual == expected:
                return False
            if operator == "lt" and not (actual is not None and actual < expected):
                return False
            if operator == "in" and actual not in expected:
                return False
        return True

    def _now(self):
        return datetime.now(timezone.utc).isoformat()


class FakeSupabase:
    """In-memory stand-in for the Supabase client (service-role key)."""

    TABLES = (
        "credit_wallets",
        "credit_transactions",
        "credit_reservations",
        "credit_claims",
        "user_profiles",
        "subscriptions",
        "payments",
        "investigations",
        "stripe_webhook_events",
    )

    def __init__(self):
        self.tables = {name: [] for name in self.TABLES}
        self.rpc_calls = []

    def table(self, name):
        assert name in self.tables, f"unexpected table {name}"
        return _FakeQuery(self, name)

    def rpc(self, name, params):
        self.rpc_calls.append((name, dict(params)))
        assert hasattr(self, f"_rpc_{name}"), f"unexpected RPC {name}"
        return _FakeRpcCall(self, name, dict(params))

    def run_rpc(self, name, params):
        return getattr(self, f"_rpc_{name}")(params)

    def insert(self, table, row):
        row = dict(row)
        row.setdefault("id", uuid4().hex)
        row.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        if table == "credit_wallets":
            row.setdefault("user_id", "")
            row.setdefault("subscription_credits", 0)
            row.setdefault("purchased_credits", 0)
            row.setdefault("updated_at", datetime.now(timezone.utc).isoformat())
        return row

    def _wallet(self, user_id):
        wallet = next(
            (row for row in self.tables["credit_wallets"] if row["user_id"] == user_id),
            None,
        )
        if wallet is None:
            wallet = self.insert("credit_wallets", {"user_id": user_id})
            self.tables["credit_wallets"].append(wallet)
        return wallet

    @staticmethod
    def _total(wallet):
        return int(wallet["subscription_credits"]) + int(wallet["purchased_credits"])

    # -- credit RPCs (mirroring backend/database/migrations) --------------

    def _rpc_verdict_grant_credits(self, params):
        user_id = params["p_user_id"]
        amount = int(params["p_amount"])
        kind = params["p_kind"]
        reference = params.get("p_reference")
        reset = bool(params.get("p_reset"))
        reference_type = "subscription_grant" if kind == "subscription" else params["p_type"]

        if reference is not None:
            duplicate = any(
                row["user_id"] == user_id
                and row["type"] == reference_type
                and row.get("payment_reference") == reference
                for row in self.tables["credit_transactions"]
            )
            if duplicate:
                return {"granted": False, "reason": "duplicate"}

        wallet = self._wallet(user_id)
        before = self._total(wallet)
        if kind == "subscription":
            wallet["subscription_credits"] = (
                amount if reset else int(wallet["subscription_credits"]) + amount
            )
        else:
            wallet["purchased_credits"] = int(wallet["purchased_credits"]) + amount
        after = self._total(wallet)

        self.tables["credit_transactions"].append(
            self.insert(
                "credit_transactions",
                {
                    "user_id": user_id,
                    "type": params["p_type"],
                    "amount": amount,
                    "status": "completed",
                    "payment_reference": reference,
                    "amount_cents": params.get("p_amount_cents"),
                    "currency": "usd",
                    "description": params.get("p_description"),
                    "reference_type": reference_type,
                    "balance_before": before,
                    "balance_after": after,
                },
            )
        )
        return {
            "granted": True,
            "balance_before": before,
            "balance_after": after,
            "subscription_credits": int(wallet["subscription_credits"]),
            "purchased_credits": int(wallet["purchased_credits"]),
        }

    def _rpc_verdict_reserve_credits(self, params):
        raise AssertionError("this flow should not reserve research credits")

    def _rpc_verdict_finalize_credits(self, params):
        raise AssertionError("this flow should not finalize research credits")

    def _rpc_verdict_refund_credits(self, params):
        raise AssertionError("this flow should not refund research credits")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _paid_credits_session(session_id="cs_flow_credits", quantity=25, user=USER):
    return {
        "id": session_id,
        "payment_status": "paid",
        "client_reference_id": user,
        "metadata": {
            "kind": "credits",
            "user_id": user,
            "quantity": str(quantity),
            "total_cents": str(quantity * 100),
        },
    }


@pytest.fixture()
def fake_db(monkeypatch):
    db = FakeSupabase()
    # The handlers and the wallet endpoint resolve credit_service at call time.
    monkeypatch.setattr(web_module, "credit_service", CreditService(db))
    return db


@pytest.fixture()
def client(monkeypatch, fake_db):
    monkeypatch.setattr(web_module, "DEV_AUTH", True)
    app = web_module.create_app(Settings(oxylabs_api_key="x", openrouter_api_key="y"))
    app.config["TESTING"] = True
    return app.test_client()


def _confirm(client, monkeypatch, session):
    monkeypatch.setattr(
        web_module.payment_service,
        "retrieve_checkout_session",
        lambda session_id: session if session_id == session["id"] else None,
    )
    return client.post(
        "/api/checkout/confirm",
        json={"session_id": session["id"]},
        headers={"X-User-Id": session["metadata"]["user_id"]},
    )


# ---------------------------------------------------------------------------
# The flow
# ---------------------------------------------------------------------------


def test_checkout_confirm_grants_credits_that_the_wallet_then_shows(
    client, monkeypatch, fake_db
):
    session = _paid_credits_session()

    confirmed = _confirm(client, monkeypatch, session)
    assert confirmed.status_code == 200
    body = confirmed.get_json()
    assert body["ok"] is True
    assert body["granted"] is True
    assert body["kind"] == "credits"
    assert body["purchased_credits"] == 25

    wallet = client.get("/api/wallet", headers={"X-User-Id": USER})
    assert wallet.status_code == 200
    payload = wallet.get_json()
    # 25 purchased by the checkout + the 3 complimentary credits.
    assert payload["purchased_credits"] == 28
    assert payload["subscription_credits"] == 0
    assert payload["total"] == 28
    assert payload["plan"] == "pay_as_you_go"
    assert payload["summary"] == {
        "purchased_total": 25,
        "subscription_total": 0,
        "free_total": 3,
        "consumed": 0,
        "refunded": 0,
    }
    assert payload["mode_costs"] == {"light": 1, "medium": 2, "deep": 3}
    assert payload["subscription"] is None
    assert payload["researches_completed"] == 0

    # Reloading the wallet must not re-grant the complimentary credits.
    again = client.get("/api/wallet", headers={"X-User-Id": USER}).get_json()
    assert again["purchased_credits"] == 28
    assert again["summary"]["free_total"] == 3
    assert again["summary"]["purchased_total"] == 25


def test_replayed_confirmation_does_not_grant_the_purchase_twice(
    client, monkeypatch, fake_db
):
    session = _paid_credits_session(session_id="cs_flow_replay")

    assert _confirm(client, monkeypatch, session).get_json()["granted"] is True
    replay = _confirm(client, monkeypatch, session)
    assert replay.status_code == 200
    assert replay.get_json()["granted"] is False

    wallet = client.get("/api/wallet", headers={"X-User-Id": USER}).get_json()
    assert wallet["purchased_credits"] == 28
    assert wallet["summary"]["purchased_total"] == 25

    purchases = [
        row
        for row in fake_db.tables["credit_transactions"]
        if row["type"] == "purchase"
    ]
    assert len(purchases) == 1
    assert purchases[0]["payment_reference"] == session["id"]


def test_wallet_transaction_history_lists_the_confirmed_purchase(
    client, monkeypatch, fake_db
):
    session = _paid_credits_session(session_id="cs_flow_history")
    _confirm(client, monkeypatch, session)
    client.get("/api/wallet", headers={"X-User-Id": USER})

    history = client.get("/api/transactions", headers={"X-User-Id": USER})
    assert history.status_code == 200
    payload = history.get_json()
    assert payload["total"] == 2  # the purchase + the complimentary grant
    entries = {row["type"]: row for row in payload["transactions"]}
    assert entries["purchase"]["credits"] == 25
    assert entries["purchase"]["reference"] == session["id"]
    assert entries["purchase"]["amount_cents"] == 2500
    assert entries["free_grant"]["credits"] == 3


def test_wallet_is_not_written_when_the_credit_grant_fails(
    client, monkeypatch, fake_db
):
    session = _paid_credits_session(session_id="cs_flow_failure")

    def boom(*args, **kwargs):
        raise RuntimeError(
            "Could not find the function public.verdict_grant_credits in the schema cache"
        )

    monkeypatch.setattr(
        CreditService, "grant_credits", boom, raising=True
    )

    res = _confirm(client, monkeypatch, session)
    assert res.status_code == 503
    assert res.get_json()["code"] == "credit_store_unavailable"
    assert res.get_json()["reason"] == "missing_schema"
    assert fake_db.tables["credit_wallets"] == []
    assert fake_db.tables["credit_transactions"] == []
