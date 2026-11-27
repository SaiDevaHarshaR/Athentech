"""Per-client MERCHANT details for the paid Smart Report PDF (B2B and/or B2C).

Each diagnostic centre (client) is paid directly: its own price, payee name, UPI id and payment-provider keys live here,
in the AthenTech admin database. Secrets are encrypted at rest and are NEVER returned by any endpoint (the admin screen only
learns "a secret is saved"). The price is fixed here on the server; the browser can never set an amount.

A UPI id alone is only shown to the patient (payee name / intent link). Payment is confirmed ONLY by the provider's signed
webhook (see auth/payments.py), never by the patient's browser.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

PROVIDERS = ("mock", "razorpay", "cashfree", "phonepe", "payu", "other")
_VPA = re.compile(r"^[A-Za-z0-9._-]{2,64}@[A-Za-z][A-Za-z0-9.-]{1,40}$")
MIN_PAISE, MAX_PAISE = 100, 5_000_000            # Rs 1 .. Rs 50,000

_DDL = """
IF OBJECT_ID('dbo.sahasra_merchants', 'U') IS NULL
CREATE TABLE dbo.sahasra_merchants (
    institution_id INT NOT NULL PRIMARY KEY,
    provider NVARCHAR(20) NOT NULL,
    payee_name NVARCHAR(120) NOT NULL,
    upi_vpa NVARCHAR(120) NOT NULL,
    price_paise INT NOT NULL,
    key_id NVARCHAR(160) NULL,
    key_secret_enc NVARCHAR(800) NULL,
    webhook_secret_enc NVARCHAR(800) NULL,
    updated_at NVARCHAR(40) NULL,
    updated_by NVARCHAR(100) NULL
)
"""


def _conn():
    from database.license_db import get_conn      # late import: keeps this module testable without a live SQL Server
    return get_conn()


def ensure_table(conn):
    cur = conn.cursor()
    cur.execute(_DDL)
    conn.commit()


def _row(cur):
    r = cur.fetchone()
    if r is None:
        return None
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, tuple(r)))


def _enc(v: str) -> str:
    from auth.secrets_crypto import encrypt_secret
    out = encrypt_secret(v)
    if not out.startswith("enc::"):
        raise ValueError("Encryption key is not configured on the server; secrets cannot be saved.")
    return out


def _dec(v: Optional[str]) -> str:
    from auth.secrets_crypto import decrypt_secret
    return decrypt_secret(v) if v else ""


def _fetch(conn, institution_id: int) -> Optional[dict]:
    ensure_table(conn)
    cur = conn.cursor()
    cur.execute("SELECT * FROM sahasra_merchants WHERE institution_id = ?", (int(institution_id),))
    return _row(cur)


def get_public_view(institution_id: int) -> dict:
    """What the ADMIN screen may see. Secrets are reported only as booleans; key id is masked."""
    conn = _conn()
    try:
        m = _fetch(conn, institution_id)
    finally:
        conn.close()
    if not m:
        return {"configured": False}
    kid = m.get("key_id") or ""
    return {"configured": True, "provider": m["provider"], "payee_name": m["payee_name"], "upi_vpa": m["upi_vpa"],
            "price_inr": round(m["price_paise"] / 100, 2), "key_id_masked": (kid[:4] + "…" + kid[-3:]) if len(kid) > 8 else ("•••" if kid else ""),
            "has_key_secret": bool(m.get("key_secret_enc")), "has_webhook_secret": bool(m.get("webhook_secret_enc")),
            "updated_at": m.get("updated_at"), "updated_by": m.get("updated_by")}


def get_for_payment(institution_id: int) -> Optional[dict]:
    """INTERNAL use by payments only: decrypted secrets. Never serialise this into a response."""
    conn = _conn()
    try:
        m = _fetch(conn, institution_id)
    finally:
        conn.close()
    if not m:
        return None
    m["key_secret"] = _dec(m.get("key_secret_enc"))
    m["webhook_secret"] = _dec(m.get("webhook_secret_enc"))
    return m


def is_complete_row(m: Optional[dict]) -> Optional[str]:
    """None when usable, else the human reason."""
    if not m:
        return "Merchant details are not saved for this client yet."
    if not (m.get("payee_name") or "").strip():
        return "Payee name is missing."
    if not _VPA.match(m.get("upi_vpa") or ""):
        return "UPI id is missing or invalid."
    if not (MIN_PAISE <= int(m.get("price_paise") or 0) <= MAX_PAISE):
        return "Price must be between Rs 1 and Rs 50,000."
    if m.get("provider") not in ("mock", "razorpay") and not ((m.get("key_id") or "").strip() and m.get("key_secret_enc") and m.get("webhook_secret_enc")):
        return "Provider key id, key secret and webhook secret are required."
    return None


def require_complete(institution_id: int) -> None:
    """Raises ValueError (surfaced to the admin) when a paid Smart Report is switched on without usable merchant details."""
    conn = _conn()
    try:
        m = _fetch(conn, institution_id)
    finally:
        conn.close()
    why = is_complete_row(m)
    if why:
        raise ValueError("Save this client's merchant details before enabling paid Smart Report PDFs. " + why)


def save(institution_id: int, *, provider: str, payee_name: str, upi_vpa: str, price_inr: float,
         key_id: str = "", key_secret: str = "", webhook_secret: str = "", admin: str = "") -> dict:
    provider = (provider or "").strip().lower()
    if provider not in PROVIDERS:
        raise ValueError("Unknown payment provider.")
    payee_name = " ".join((payee_name or "").split())
    if not payee_name or len(payee_name) > 120 or re.search(r"[<>\"'&]", payee_name):
        raise ValueError("Enter the payee name exactly as the client's bank account shows it (no special characters).")
    upi_vpa = (upi_vpa or "").strip()
    if not _VPA.match(upi_vpa):
        raise ValueError("UPI id must look like name@bank.")
    try:
        price_paise = int(round(float(price_inr) * 100))
    except (TypeError, ValueError):
        raise ValueError("Enter the price in rupees.")
    if not (MIN_PAISE <= price_paise <= MAX_PAISE):
        raise ValueError("Price must be between Rs 1 and Rs 50,000.")
    key_id = (key_id or "").strip()
    if len(key_id) > 160 or re.search(r"\s", key_id):
        raise ValueError("Key id looks wrong.")

    conn = _conn()
    try:
        old = _fetch(conn, institution_id)
        ks = _enc(key_secret.strip()) if key_secret and key_secret.strip() else (old or {}).get("key_secret_enc")
        ws = _enc(webhook_secret.strip()) if webhook_secret and webhook_secret.strip() else (old or {}).get("webhook_secret_enc")
        row = {"provider": provider, "payee_name": payee_name, "upi_vpa": upi_vpa, "price_paise": price_paise,
               "key_id": key_id or None, "key_secret_enc": ks, "webhook_secret_enc": ws,
               "updated_at": datetime.utcnow().isoformat(timespec="seconds"), "updated_by": admin[:100]}
        why = is_complete_row(row)
        if why:
            raise ValueError(why)
        cur = conn.cursor()
        if old:
            cols = list(row)
            cur.execute("UPDATE sahasra_merchants SET " + ", ".join(c + " = ?" for c in cols) + " WHERE institution_id = ?",
                        tuple(row[c] for c in cols) + (int(institution_id),))
        else:
            cols = ["institution_id"] + list(row)
            cur.execute("INSERT INTO sahasra_merchants (" + ", ".join(cols) + ") VALUES (" + ", ".join("?" for _ in cols) + ")",
                        (int(institution_id),) + tuple(row[c] for c in row))
        conn.commit()
    finally:
        conn.close()
    return get_public_view(institution_id)


class MerchantIn(BaseModel):
    provider: str = Field(max_length=20)
    payee_name: str = Field(max_length=120)
    upi_vpa: str = Field(max_length=120)
    price_inr: float
    key_id: str = Field(default="", max_length=160)
    key_secret: str = Field(default="", max_length=400)         # blank = keep the saved one
    webhook_secret: str = Field(default="", max_length=400)     # blank = keep the saved one


def build_router(require_admin, log_admin_action, institution_name) -> APIRouter:
    router = APIRouter()

    @router.get("/admin/merchant/{institution_id}")
    def merchant_get(institution_id: int, admin: str = Depends(require_admin)):
        return {"status": "success", "merchant": get_public_view(institution_id), "providers": list(PROVIDERS)}

    @router.put("/admin/merchant/{institution_id}")
    def merchant_save(institution_id: int, body: MerchantIn, admin: str = Depends(require_admin)):
        try:
            view = save(institution_id, provider=body.provider, payee_name=body.payee_name, upi_vpa=body.upi_vpa,
                        price_inr=body.price_inr, key_id=body.key_id, key_secret=body.key_secret,
                        webhook_secret=body.webhook_secret, admin=admin)
        except ValueError as e:
            raise HTTPException(400, str(e))
        log_admin_action(admin, "Updated merchant details", institution_name(institution_id) or str(institution_id),
                         meta={"provider": body.provider, "price_inr": body.price_inr})      # secrets never logged
        return {"status": "success", "merchant": view}

    return router
