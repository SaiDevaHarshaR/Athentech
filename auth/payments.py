"""Smart Report payments: provider-neutral, per-client merchant, confirmed ONLY by a signed webhook.

Rules enforced here (each has a test):
  * The amount comes from the client's merchant row on the server. The browser never sends or changes a price.
  * An order is bound to ONE (client, audience, subject, bill). It cannot be used for another bill, person or client.
  * An order becomes PAID only when the provider's webhook verifies against THAT client's webhook secret and the amount matches.
  * One payment = one report: valid for ENTITLEMENT_HOURS and at most MAX_DOWNLOADS downloads of that one bill.
  * The "mock" provider (no real money) refuses to run outside an explicitly enabled test environment.
Real providers (Razorpay / Cashfree / PhonePe / PayU ...) are added by registering an adapter with register_provider().
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from datetime import timezone, datetime, timedelta
from typing import Optional
from urllib.parse import quote

ORDER_MINUTES = 15
ENTITLEMENT_HOURS = 24
MAX_DOWNLOADS = 3
AUDIENCES = ("b2b", "b2c")

_DDL = """
IF OBJECT_ID('dbo.sahasra_payments', 'U') IS NULL
CREATE TABLE dbo.sahasra_payments (
    order_id NVARCHAR(40) NOT NULL PRIMARY KEY,
    institution_id INT NOT NULL,
    audience NVARCHAR(4) NOT NULL,
    subject_id NVARCHAR(120) NOT NULL,
    bill_no NVARCHAR(60) NOT NULL,
    amount_paise INT NOT NULL,
    provider NVARCHAR(20) NOT NULL,
    provider_order_id NVARCHAR(160) NULL,
    status NVARCHAR(10) NOT NULL,
    payer_ref NVARCHAR(160) NULL,
    created_at NVARCHAR(40) NOT NULL,
    expires_at NVARCHAR(40) NOT NULL,
    paid_at NVARCHAR(40) NULL,
    downloads INT NOT NULL DEFAULT 0
)
"""


class PaymentError(Exception):
    """Message is safe to show to the user."""


def _conn():
    from database.license_db import get_conn
    return get_conn()


def _now() -> datetime:
    return datetime.utcnow()


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="seconds")


def _row(cur):
    r = cur.fetchone()
    if r is None:
        return None
    return dict(zip([d[0] for d in cur.description], tuple(r)))


def ensure_table(conn):
    conn.cursor().execute(_DDL)
    conn.commit()


# ------------------------------------------------------------------ providers
def upi_intent(vpa: str, payee: str, amount_paise: int, ref: str, note: str) -> str:
    """Standard UPI deep link (works as a QR payload and opens the UPI app on a phone)."""
    return ("upi://pay?pa=%s&pn=%s&am=%d.%02d&cu=INR&tr=%s&tn=%s"
            % (quote(vpa, safe="@"), quote(payee, safe=""), amount_paise // 100, amount_paise % 100, quote(ref, safe=""), quote(note, safe="")))


class Provider:
    name = "base"

    def create_order(self, merchant: dict, order: dict) -> dict:
        """-> {'provider_order_id': str, 'upi_intent': str}"""
        raise NotImplementedError

    def verify_webhook(self, merchant: dict, raw: bytes, headers: dict) -> Optional[dict]:
        """Return {'provider_order_id','status':'PAID'|'FAILED','amount_paise','payer_ref'} ONLY if the signature is valid, else None."""
        raise NotImplementedError


class MockProvider(Provider):
    """Staging only. The 'webhook' is signed with the client's webhook secret: X-Mock-Signature = hex HMAC-SHA256(raw body)."""
    name = "mock"

    def create_order(self, merchant, order):
        return {"provider_order_id": order["order_id"],
                "upi_intent": upi_intent(merchant["upi_vpa"], merchant["payee_name"], order["amount_paise"], order["order_id"], "Smart Report")}

    def verify_webhook(self, merchant, raw, headers):
        secret = (merchant.get("webhook_secret") or "").encode()
        got = {k.lower(): v for k, v in headers.items()}.get("x-mock-signature", "")
        good = hmac.new(secret, raw, hashlib.sha256).hexdigest() if secret else ""
        if not secret or not hmac.compare_digest(got, good):
            return None
        try:
            d = json.loads(raw.decode())
            return {"provider_order_id": str(d["order_id"]), "status": "PAID" if d.get("status") == "PAID" else "FAILED",
                    "amount_paise": int(d["amount_paise"]), "payer_ref": str(d.get("payer_ref") or "")[:160]}
        except (ValueError, KeyError, TypeError):
            return None


class RazorpayProvider(Provider):
    """ONE AthenTech Razorpay account (keys from env: RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET / RAZORPAY_WEBHOOK_SECRET).
    Uses Payment Links (UPI). Order = payment link, reference_id = our order_id, notes carry the client id."""
    name = "razorpay"

    @staticmethod
    def _keys():
        k, s = os.environ.get("RAZORPAY_KEY_ID", ""), os.environ.get("RAZORPAY_KEY_SECRET", "")
        if not (k and s):
            raise PaymentError("Online payment is not available yet for this client.")
        return k, s

    def create_order(self, merchant, order):
        import base64
        from urllib.request import Request, urlopen
        from urllib.error import URLError, HTTPError
        k, s = self._keys()
        body = {"amount": int(order["amount_paise"]), "currency": "INR", "accept_partial": False, "upi_link": True,
                "reference_id": order["order_id"], "description": "Smart Report",
                "notes": {"institution_id": str(order["institution_id"]), "audience": order["audience"], "order_id": order["order_id"]}}
        req = Request("https://api.razorpay.com/v1/payment_links", data=json.dumps(body).encode(), method="POST",
                      headers={"Content-Type": "application/json", "Authorization": "Basic " + base64.b64encode((k + ":" + s).encode()).decode()})
        try:
            with urlopen(req, timeout=15) as r:
                d = json.loads(r.read(65536).decode())
        except (HTTPError, URLError, TimeoutError, OSError, ValueError):
            raise PaymentError("Payment could not be started. Please try again.")
        if not str(d.get("short_url", "")).startswith("https://") or not d.get("id"):
            raise PaymentError("Payment could not be started. Please try again.")
        return {"provider_order_id": d["id"], "upi_intent": d["short_url"]}

    def verify_webhook(self, merchant, raw, headers):
        secret = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "").encode()
        got = {k.lower(): v for k, v in headers.items()}.get("x-razorpay-signature", "")
        if not secret or not hmac.compare_digest(got, hmac.new(secret, raw, hashlib.sha256).hexdigest()):
            return None
        try:
            d = json.loads(raw.decode())
            ent = d["payload"]["payment_link"]["entity"]
            if d.get("event") == "payment_link.paid" and ent.get("status") == "paid":
                st = "PAID"
            elif d.get("event") in ("payment_link.cancelled", "payment_link.expired"):
                st = "FAILED"
            else:
                return None
            pay_id = ((d["payload"].get("payment") or {}).get("entity") or {}).get("id", "")
            return {"provider_order_id": str(ent["id"]), "status": st, "amount_paise": int(ent["amount_paid"] if st == "PAID" else ent["amount"]),
                    "payer_ref": str(pay_id)[:160]}
        except (ValueError, KeyError, TypeError):
            return None


def institution_from_razorpay_webhook(raw: bytes) -> Optional[int]:
    """Untrusted until the signature is checked by apply_webhook; used only to choose which client's order to look up."""
    try:
        return int(json.loads(raw.decode())["payload"]["payment_link"]["entity"]["notes"]["institution_id"])
    except (ValueError, KeyError, TypeError):
        return None


_PROVIDERS = {"mock": MockProvider(), "razorpay": RazorpayProvider()}


def register_provider(p: Provider) -> None:
    _PROVIDERS[p.name] = p


def _test_env() -> bool:
    return os.environ.get("SAHASRA_ENV", "").strip().lower() in ("development", "staging", "test")


def get_provider(name: str) -> Provider:
    if name == "mock" and not _test_env():
        raise PaymentError("Online payment is not available yet for this client.")
    p = _PROVIDERS.get(name)
    if p is None:
        raise PaymentError("Online payment is not available yet for this client.")
    return p


# --------------------------------------------------------------------- orders
def _expired(row: dict, now: datetime) -> bool:
    return datetime.fromisoformat(row["expires_at"]) <= now


def public_order(row: dict, merchant: Optional[dict] = None, intent: Optional[str] = None) -> dict:
    out = {"order_id": row["order_id"], "status": row["status"], "amount_inr": row["amount_paise"] / 100,
           "expires_at": row["expires_at"], "downloads_left": max(0, MAX_DOWNLOADS - int(row["downloads"]))}
    if merchant:
        out["payee_name"] = merchant["payee_name"]
    if intent:
        out["upi_intent"] = intent
    return out


def create_order(institution_id: int, audience: str, subject_id: str, bill_no: str) -> dict:
    """Caller has ALREADY authorised that this subject may buy this bill. Re-uses an open order or a live paid entitlement."""
    from auth import merchant as mer
    if audience not in AUDIENCES:
        raise PaymentError("Unknown audience.")
    m = mer.get_for_payment(institution_id)
    if mer.is_complete_row(m):
        raise PaymentError("Online payment is not available yet for this client.")
    provider = get_provider(m["provider"])
    now = _now()
    conn = _conn()
    try:
        ensure_table(conn)
        cur = conn.cursor()
        cur.execute("SELECT * FROM sahasra_payments WHERE institution_id=? AND audience=? AND subject_id=? AND bill_no=? "
                    "AND status IN ('PAID','CREATED') ORDER BY created_at DESC", (institution_id, audience, subject_id, bill_no))
        cols = [d[0] for d in cur.description]
        for r in (dict(zip(cols, tuple(x))) for x in cur.fetchall()):
            if r["status"] == "PAID" and _entitled(r, now) and r["downloads"] < MAX_DOWNLOADS:
                return public_order(r, m)
            if r["status"] == "CREATED" and not _expired(r, now) and r["amount_paise"] == m["price_paise"]:
                return public_order(r, m, provider.create_order(m, r)["upi_intent"])
        order = {"order_id": "SR" + secrets.token_urlsafe(18), "institution_id": institution_id, "audience": audience,
                 "subject_id": subject_id, "bill_no": bill_no, "amount_paise": int(m["price_paise"]),
                 "provider": m["provider"], "status": "CREATED", "created_at": _iso(now),
                 "expires_at": _iso(now + timedelta(minutes=ORDER_MINUTES)), "downloads": 0}
        made = provider.create_order(m, order)
        order["provider_order_id"] = made["provider_order_id"]
        keys = ["order_id", "institution_id", "audience", "subject_id", "bill_no", "amount_paise", "provider", "provider_order_id",
                "status", "created_at", "expires_at", "downloads"]
        cur.execute("INSERT INTO sahasra_payments (" + ", ".join(keys) + ") VALUES (" + ", ".join("?" for _ in keys) + ")",
                    tuple(order[k] for k in keys))
        conn.commit()
        return public_order(order, m, made["upi_intent"])
    finally:
        conn.close()


def _entitled(row: dict, now: datetime) -> bool:
    return bool(row.get("paid_at")) and now <= datetime.fromisoformat(row["paid_at"]) + timedelta(hours=ENTITLEMENT_HOURS)


def get_order(order_id: str, institution_id: int, audience: str, subject_id: str) -> Optional[dict]:
    """Only returns the order if it belongs to this exact client + audience + subject (else None, same as 'not found')."""
    conn = _conn()
    try:
        ensure_table(conn)
        cur = conn.cursor()
        cur.execute("SELECT * FROM sahasra_payments WHERE order_id=? AND institution_id=? AND audience=? AND subject_id=?",
                    (order_id, institution_id, audience, subject_id))
        return _row(cur)
    finally:
        conn.close()


def apply_webhook(institution_id: int, raw: bytes, headers: dict) -> dict:
    """Verify with THIS client's secret, match the order of THIS client, check the amount, mark PAID once (idempotent)."""
    from auth import merchant as mer
    m = mer.get_for_payment(institution_id)
    if not m or mer.is_complete_row(m):
        return {"ok": False, "reason": "not_configured"}
    try:
        provider = get_provider(m["provider"])
    except PaymentError:
        return {"ok": False, "reason": "provider_unavailable"}
    ev = provider.verify_webhook(m, raw, headers)
    if ev is None:
        return {"ok": False, "reason": "bad_signature"}
    now = _now()
    conn = _conn()
    try:
        ensure_table(conn)
        cur = conn.cursor()
        cur.execute("SELECT * FROM sahasra_payments WHERE provider_order_id=? AND institution_id=?", (ev["provider_order_id"], institution_id))
        order = _row(cur)
        if not order:
            return {"ok": False, "reason": "unknown_order"}
        if ev["status"] != "PAID":
            if order["status"] == "CREATED":
                cur.execute("UPDATE sahasra_payments SET status='FAILED' WHERE order_id=? AND status='CREATED'", (order["order_id"],))
                conn.commit()
            return {"ok": True, "status": "FAILED"}
        if ev["amount_paise"] != order["amount_paise"]:
            return {"ok": False, "reason": "amount_mismatch"}
        if order["status"] == "PAID":
            return {"ok": True, "status": "PAID", "duplicate": True}
        cur.execute("UPDATE sahasra_payments SET status='PAID', paid_at=?, payer_ref=? WHERE order_id=? AND status IN ('CREATED','EXPIRED','FAILED')",
                    (_iso(now), ev["payer_ref"], order["order_id"]))
        conn.commit()
        return {"ok": True, "status": "PAID"}
    finally:
        conn.close()


def check_download(order: Optional[dict]) -> None:
    now = _now()
    if not order:
        raise PaymentError("Order not found.")
    if order["status"] != "PAID":
        raise PaymentError("Payment is not confirmed yet.")
    if not _entitled(order, now):
        raise PaymentError("This payment is older than %d hours. Please pay again to download." % ENTITLEMENT_HOURS)
    if int(order["downloads"]) >= MAX_DOWNLOADS:
        raise PaymentError("Download limit reached for this payment.")


def consume_download(order_id: str) -> bool:
    """Atomic: counts one download only if still under the cap."""
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE sahasra_payments SET downloads = downloads + 1 WHERE order_id=? AND status='PAID' AND downloads < ?",
                    (order_id, MAX_DOWNLOADS))
        ok = cur.rowcount == 1
        conn.commit()
        return ok
    finally:
        conn.close()


def mock_pay(order: dict) -> bytes:
    """Staging helper: builds the signed body a mock provider webhook would send for this order (caller posts it to the webhook)."""
    return json.dumps({"order_id": order["provider_order_id"], "status": "PAID", "amount_paise": order["amount_paise"], "payer_ref": "mock-upi"}).encode()
