"""Paid Smart Report for white-label B2B and B2C (per-client merchant from auth.merchant, orders from auth.payments).

Rules (each has a test):
  * The browser never sends a price, a payee, a patient or an org. Price/UPI come from the client's merchant row;
    patient/org come from the authenticated session; the bill is re-authorised on the server every time.
  * An order is bound to (client, audience, subject, bill). Another session/client/bill cannot read or download it.
  * PAID is set only by the provider webhook, verified with THAT client's webhook secret, and only if the amount matches.
  * A download needs a PAID, unexpired, under-limit order; the report is generated first and the download counted only on success.
"""
from __future__ import annotations

import io
import os
import re

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from auth import merchant as mer
from auth import payments as pay

_BILL = re.compile(r"[A-Za-z0-9_\-/]{3,40}")


class OrderIn(BaseModel):
    client: str = Field(min_length=1, max_length=50)
    audience: str = Field(max_length=3)
    bill_no: str = Field(max_length=40)


def _qr_svg(text: str) -> str:
    try:
        import segno
    except ImportError:
        return ""
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=4, border=2, xmldecl=False, svgns=True)
    return buf.getvalue().decode()


def _flag(inst: dict, audience: str) -> bool:
    from auth.whitelabel import get_config
    cfg = get_config(int(inst["id"]))
    return bool(cfg["configured"] and cfg["enabled"] and cfg["smart_report_" + audience])


def _audience_ctx(request: Request, client: str, audience: str, bill_no: str):
    """-> (inst, subject_id). Authenticates the right kind of session and re-authorises the bill server-side."""
    if audience not in ("b2c", "b2b"):
        raise HTTPException(400, "Unknown audience.")
    if not _BILL.fullmatch(bill_no or ""):
        raise HTTPException(400, "Invalid bill number.")
    if audience == "b2c":
        from auth import b2c_portal as b2c
        inst, sess = b2c.session_from_request(request, client)
        b2c.authorize_bill(inst, sess, bill_no)
        subject = b2c.subject_id(inst, sess)
    else:
        from auth import b2b_portal as b2b
        inst, contact = b2b._auth_session(request, client)
        if not b2b._b2b_enabled(inst):
            raise HTTPException(403, "Not available.")
        conn = b2b._lis(inst)
        try:
            ok = conn.execute("SELECT TOP 1 BILLNO FROM trnINVLABPRI WHERE BILLNO=? AND ORGANISATIONCODE=?",
                              (bill_no, contact["organisation_code"])).fetchone()
        finally:
            conn.close()
        if ok is None:
            raise HTTPException(404, "No report found for this bill.")
        subject = "org:%s" % contact["organisation_code"]
    if not _flag(inst, audience):
        raise HTTPException(403, "Smart Report is not available for this centre.")
    return inst, subject


def _build_pdf(inst: dict, bill_no: str) -> bytes:
    from auth.secrets_crypto import decrypt_secret
    from agent.agent import _data_chain
    from reports.ready_patients import build_any
    from reports.pdf_generator import generate_smart_report
    chain = _data_chain(inst.get("institution_code") or inst.get("db_name"), True)
    if not chain:
        raise HTTPException(503, "The report service is busy. Please try again shortly. You have not been charged again.")
    _, llm = chain[0]
    pw = decrypt_secret(inst["db_password"]) if inst.get("db_password") else None
    data = build_any("BILL:" + bill_no, inst["db_name"], os.environ.get("PAID_REPORT_ROLE", "doctor"),
                     inst.get("name") or "Laboratory", llm, inst.get("db_server"), inst.get("db_user"), pw)
    if data.get("_has_lab_data") and not data.get("all_findings"):
        raise HTTPException(502, "We could not build this report just now. You have not lost your payment; please retry.")
    out = generate_smart_report(data)
    return out.getvalue() if hasattr(out, "getvalue") else bytes(out)


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/public/smart-report/offer")
    def offer(request: Request, client: str = Query(..., min_length=1, max_length=50), audience: str = Query(..., max_length=3),
              bill_no: str = Query(..., max_length=40)):
        inst, _ = _audience_ctx(request, client, audience, bill_no)
        m = mer.get_for_payment(int(inst["id"]))
        if mer.is_complete_row(m):
            return {"status": "success", "available": False}
        return {"status": "success", "available": True, "amount_inr": m["price_paise"] / 100, "payee_name": m["payee_name"]}

    @router.post("/public/smart-report/order")
    def order(body: OrderIn, request: Request):
        inst, subject = _audience_ctx(request, body.client, body.audience, body.bill_no)
        try:
            o = pay.create_order(int(inst["id"]), body.audience, subject, body.bill_no)
        except pay.PaymentError as e:
            raise HTTPException(409, str(e))
        if o.get("upi_intent"):
            o["qr_svg"] = _qr_svg(o["upi_intent"])
        return {"status": "success", "order": o}

    @router.get("/public/smart-report/status/{order_id}")
    def status(order_id: str, request: Request, client: str = Query(..., min_length=1, max_length=50),
               audience: str = Query(..., max_length=3), bill_no: str = Query(..., max_length=40)):
        inst, subject = _audience_ctx(request, client, audience, bill_no)
        o = pay.get_order(order_id, int(inst["id"]), audience, subject)
        if not o or o["bill_no"] != bill_no:
            raise HTTPException(404, "Order not found.")
        return {"status": "success", "order": pay.public_order(o)}

    @router.get("/public/smart-report/download/{order_id}")
    def download(order_id: str, request: Request, client: str = Query(..., min_length=1, max_length=50),
                 audience: str = Query(..., max_length=3), bill_no: str = Query(..., max_length=40)):
        inst, subject = _audience_ctx(request, client, audience, bill_no)
        o = pay.get_order(order_id, int(inst["id"]), audience, subject)
        if o and o["bill_no"] != bill_no:
            o = None
        try:
            pay.check_download(o)
        except pay.PaymentError as e:
            raise HTTPException(402, str(e))
        pdf = _build_pdf(inst, bill_no)
        if not pay.consume_download(order_id):
            raise HTTPException(402, "Download limit reached for this payment.")
        return Response(content=pdf, media_type="application/pdf", headers={
            "Content-Disposition": 'attachment; filename="smart_report_%s.pdf"' % re.sub(r"[^A-Za-z0-9_-]", "_", bill_no),
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    @router.post("/public/payments/webhook/razorpay")
    async def webhook_razorpay(request: Request):
        raw = await request.body()
        if len(raw) > 64_000:
            raise HTTPException(413, "Too large.")
        iid = pay.institution_from_razorpay_webhook(raw)
        if iid is None:
            raise HTTPException(400, "Rejected.")
        res = pay.apply_webhook(iid, raw, dict(request.headers))     # signature checked inside with the AthenTech Razorpay secret
        if not res.get("ok"):
            raise HTTPException(400, "Rejected.")
        return {"status": "ok"}

    @router.post("/public/payments/webhook/{institution_id}")
    async def webhook(institution_id: int, request: Request):
        raw = await request.body()
        if len(raw) > 64_000:
            raise HTTPException(413, "Too large.")
        try:
            res = pay.apply_webhook(institution_id, raw, dict(request.headers))
        except pay.PaymentError:
            raise HTTPException(400, "Rejected.")
        if not res.get("ok"):
            raise HTTPException(400, "Rejected.")
        return {"status": "ok"}

    if os.environ.get("SAHASRA_ENV", "").strip().lower() in ("development", "staging", "test"):
        @router.post("/public/smart-report/mock-pay/{order_id}")
        def mock_pay(order_id: str, institution_id: int):
            """Staging only: simulate the provider confirming payment (goes through the real webhook verification)."""
            import hashlib
            import hmac
            conn = pay._conn()
            try:
                cur = conn.cursor()
                cur.execute("SELECT * FROM sahasra_payments WHERE order_id=? AND institution_id=?", (order_id, institution_id))
                cols = [d[0] for d in cur.description]
                r = cur.fetchone()
            finally:
                conn.close()
            if not r:
                raise HTTPException(404, "Order not found.")
            o = dict(zip(cols, tuple(r)))
            m = mer.get_for_payment(institution_id)
            raw = pay.mock_pay(o)
            sig = hmac.new(m["webhook_secret"].encode(), raw, hashlib.sha256).hexdigest()
            return pay.apply_webhook(institution_id, raw, {"X-Mock-Signature": sig})

    return router
