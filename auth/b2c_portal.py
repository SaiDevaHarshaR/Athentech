"""Sahasra white-label B2C: patient logs in with the mobile number registered at the centre -> WhatsApp OTP (Pinnacle) ->
picks which family member -> sees ONLY that person's bills/reports.

Isolation rules (each has a test):
  * A phone gets an OTP only if that centre's own LIS already has bills for it (nothing is sent to random numbers).
  * Every response for an unknown phone is identical (no enumeration).
  * The patient list and bill list are always recomputed on the server from the LIS for THIS centre and THIS phone.
    A bill number or patient reference from the browser is never trusted: it must be in the recomputed set.
  * Sessions are per centre; a token from centre A is rejected at centre B.
  * OTPs are stored hashed, expire in 5 minutes, allow 5 tries, and are single-use.
  * No free-form SQL/LLM runs in this portal: only the fixed, read-only queries below.

UNVERIFIED against a real LIS: the column names in `_cols()` (mobile / name / age / gender / uhid). It fails closed with a clear
message if a centre's trnINVLABPRI has no recognisable mobile column; map it in `_PHONE_COLS` etc. after checking with the DBA.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import List, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request as URLRequest, urlopen

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

OTP_MINUTES = 5
MAX_PEOPLE = 5          # most recent patients shown for one phone number
MAX_BILLS = 5           # most recent bills shown for the picked patient
SESSION_HOURS = 8
_lock = threading.Lock()
_hits = defaultdict(deque)

_PHONE_COLS = ("MOBILENO", "MOBILE", "PHONENO", "PHONE", "CONTACTNO", "MOBILE_NO", "MOBNO")
_NAME_COLS = ("NAME", "PATIENTNAME")
_AGE_COLS = ("AGE", "PATIENTAGE")
_SEX_COLS = ("GENDER", "SEX")
_UHID_COLS = ("UHID", "PATIENTID")

_DDL = [
    """
IF OBJECT_ID('dbo.sahasra_b2c_otp', 'U') IS NULL
CREATE TABLE dbo.sahasra_b2c_otp (
    institution_id INT NOT NULL,
    phone_hash CHAR(64) NOT NULL,
    code_hash CHAR(64) NOT NULL,
    expires_at NVARCHAR(40) NOT NULL,
    attempts INT NOT NULL DEFAULT 0,
    consumed INT NOT NULL DEFAULT 0,
    PRIMARY KEY (institution_id, phone_hash)
)""",
    """
IF OBJECT_ID('dbo.sahasra_b2c_sessions', 'U') IS NULL
CREATE TABLE dbo.sahasra_b2c_sessions (
    token_hash CHAR(64) NOT NULL PRIMARY KEY,
    institution_id INT NOT NULL,
    phone10 NVARCHAR(10) NOT NULL,
    expires_at NVARCHAR(40) NOT NULL,
    revoked INT NOT NULL DEFAULT 0,
    picked_ref NVARCHAR(40) NULL
)""",
]


# --------------------------------------------------------------- plumbing
def _utc() -> datetime:
    return datetime.utcnow()


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="seconds")


def _conn():
    from database.license_db import get_conn
    return get_conn()


def ensure_tables(conn=None):
    own = conn is None
    conn = conn or _conn()
    try:
        cur = conn.cursor()
        for ddl in _DDL:
            cur.execute(ddl)
        conn.commit()
    finally:
        if own:
            conn.close()


def _row(cur):
    r = cur.fetchone()
    return None if r is None else dict(zip([d[0] for d in cur.description], tuple(r)))


def phone10(value: str) -> str:
    p = re.sub(r"[\s().+-]", "", value or "")
    if p.startswith("91") and len(p) == 12:
        p = p[2:]
    if p.startswith("0") and len(p) == 11:
        p = p[1:]
    if not re.fullmatch(r"[6-9]\d{9}", p):
        raise HTTPException(400, "Enter the 10-digit mobile number registered with the centre.")
    return p


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _otp_hash(inst_id: int, phone: str, code: str) -> str:
    pepper = os.environ.get("B2C_OTP_PEPPER", "") or os.environ.get("ENCRYPTION_KEY", "")
    return hmac.new(pepper.encode() or b"x", ("%d|%s|%s" % (inst_id, phone, code)).encode(), "sha256").hexdigest()


def _rate(kind: str, ip: str, inst_id: int, phone: str, limit: int, window: int = 600):
    key = (kind, str(ip)[:100], int(inst_id), _hash(phone))
    now = time.monotonic()
    with _lock:
        b = _hits[key]
        while b and now - b[0] >= window:
            b.popleft()
        if len(b) >= limit:
            raise HTTPException(429, "Too many attempts. Please try again later.")
        b.append(now)
        if len(_hits) > 5000:
            for k in [k for k, v in _hits.items() if not v or now - v[-1] >= 3600]:
                _hits.pop(k, None)


def _test_env() -> bool:
    return os.environ.get("SAHASRA_ENV", "").strip().lower() in ("development", "staging", "test")


# ------------------------------------------------------- institution + LIS
def institution_by_prefix(prefix: str) -> Optional[dict]:
    from auth.b2b_portal import _institution_by_prefix
    return _institution_by_prefix(prefix)


def b2c_login_enabled(inst: Optional[dict]) -> bool:
    if not inst or str(inst.get("status") or "").lower() != "active":
        return False
    from auth.whitelabel import get_config
    cfg = get_config(int(inst["id"]))
    return bool(cfg["configured"] and cfg["enabled"] and cfg["b2c_enabled"] and cfg["b2c_login_enabled"])


def _lis(inst):
    from auth.b2b_portal import _lis as lis
    return lis(inst)


def _cols(conn) -> dict:
    from auth.b2b_portal import _columns
    have = _columns(conn, "trnINVLABPRI")
    pick = lambda names: next((n for n in names if n in have), None)
    out = {"phone": pick(_PHONE_COLS), "name": pick(_NAME_COLS), "age": pick(_AGE_COLS), "sex": pick(_SEX_COLS), "uhid": pick(_UHID_COLS)}
    if not ({"BILLNO", "BILLDATE"} <= have) or not out["phone"] or not out["name"]:
        raise HTTPException(422, "This centre's LIS is not mapped for patient login yet. Please contact support.")
    return out


def _bypass(ph: str) -> Optional[List[str]]:
    """TEST ONLY. B2C_TEST_PHONE=<10 digits> + B2C_TEST_BILLS=<bill,bill> + SAHASRA_ENV in development/staging/test:
    that one phone signs in with the fixed code B2C_TEST_CODE (default 123456) and sees exactly those bills. Off otherwise."""
    if not _test_env() or ph != os.environ.get("B2C_TEST_PHONE", "").strip():
        return None
    bills = [b.strip() for b in os.environ.get("B2C_TEST_BILLS", "").split(",") if re.fullmatch(r"[A-Za-z0-9_\-/]{3,40}", b.strip())]
    return bills or None


def _bill_rows_by_bills(inst: dict, bills: List[str]) -> List[dict]:
    conn = _lis(inst)
    try:
        from auth.b2b_portal import _columns
        have = _columns(conn, "trnINVLABPRI")
        pick = lambda names: next((n for n in names if n in have), None)
        nm, ag, sx, uh = pick(_NAME_COLS), pick(_AGE_COLS), pick(_SEX_COLS), pick(_UHID_COLS)
        sel = ["BILLNO", "BILLDATE", (nm + " AS PNAME") if nm else "CAST(NULL AS VARCHAR(40)) AS PNAME"]
        for col, alias in ((ag, "PAGE"), (sx, "PSEX"), (uh, "PUHID")):
            sel.append((col + " AS " + alias) if col else ("CAST(NULL AS VARCHAR(40)) AS " + alias))
        cur = conn.cursor()
        cur.execute("SELECT " + ", ".join(sel) + " FROM trnINVLABPRI WHERE BILLNO IN (" + ",".join("?" for _ in bills) + ")", tuple(bills[:20]))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, tuple(r))) for r in cur.fetchall()]
    finally:
        conn.close()


def _bill_rows(inst: dict, ph: str, days: int = 365) -> List[dict]:
    """Read-only: this phone's bills at THIS centre (last `days`). Identity fields as the LIS stores them."""
    tb = _bypass(ph)
    if tb:
        return _bill_rows_by_bills(inst, tb)
    conn = _lis(inst)
    try:
        c = _cols(conn)
        sel = ["BILLNO", "BILLDATE", c["name"] + " AS PNAME"]
        for key, alias in (("age", "PAGE"), ("sex", "PSEX"), ("uhid", "PUHID")):
            sel.append((c[key] + " AS " + alias) if c[key] else ("CAST(NULL AS VARCHAR(40)) AS " + alias))
        cur = conn.cursor()
        cur.execute("SELECT TOP 400 " + ", ".join(sel) + " FROM trnINVLABPRI WHERE "
                    "RIGHT(REPLACE(REPLACE(CAST(" + c["phone"] + " AS VARCHAR(40)),' ',''),'+',''),10) = ? "
                    "AND BILLDATE >= DATEADD(day, -?, CAST(GETDATE() AS date)) ORDER BY BILLDATE DESC", (ph, int(days)))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, tuple(r))) for r in cur.fetchall()]
    finally:
        conn.close()


def _key(r: dict) -> str:
    uhid = str(r.get("PUHID") or "").strip()
    if uhid:
        return "u:" + uhid.lower()
    return "n:%s|%s|%s" % (str(r.get("PNAME") or "").strip().lower(), str(r.get("PAGE") or "").strip(), str(r.get("PSEX") or "").strip().lower())


def _ref(inst_id: int, key: str) -> str:
    return _hash("b2c|%d|%s" % (inst_id, key))[:20]


def patients_for_phone(inst: dict, ph: str, rows: Optional[List[dict]] = None) -> List[dict]:
    rows = _bill_rows(inst, ph) if rows is None else rows
    people = {}
    for r in rows:
        k = _key(r)
        p = people.setdefault(k, {"ref": _ref(int(inst["id"]), k), "name": str(r.get("PNAME") or "").strip() or "(name not on file)",
                                  "age": str(r.get("PAGE") or "").strip(), "gender": str(r.get("PSEX") or "").strip(), "visits": 0, "last_visit": ""})
        p["visits"] += 1
        d = str(r.get("BILLDATE") or "")[:10]
        if d > p["last_visit"]:
            p["last_visit"] = d
    return sorted(people.values(), key=lambda p: p["last_visit"], reverse=True)[:MAX_PEOPLE]


def bills_for_patient(inst: dict, ph: str, ref: str) -> List[dict]:
    """Bills of ONE patient (by server-recomputed ref) with authenticated-results counts. Empty if the ref is not on this phone."""
    rows = _bill_rows(inst, ph)
    mine = [r for r in rows if _ref(int(inst["id"]), _key(r)) == ref]
    if not mine:
        return []
    bills = {}
    for r in sorted(mine, key=lambda r: str(r.get("BILLDATE") or ""), reverse=True):
        bills.setdefault(str(r["BILLNO"]).strip(), str(r.get("BILLDATE") or "")[:10])
    nos = list(bills)[:MAX_BILLS]
    ready = {}
    conn = _lis(inst)
    try:
        cur = conn.cursor()
        cur.execute("SELECT BILLNO, COUNT(*), SUM(CASE WHEN LOWER(LTRIM(RTRIM(STATUS)))='authenticated' THEN 1 ELSE 0 END) FROM trnInvStatus "
                    "WHERE BILLNO IN (" + ",".join("?" for _ in nos) + ") GROUP BY BILLNO", tuple(nos))
        for b, t, k in cur.fetchall():
            ready[str(b).strip()] = (int(t), int(k or 0))
    finally:
        conn.close()
    out = []
    for n in nos:
        t, k = ready.get(n, (0, 0))
        out.append({"bill_no": n, "date": bills[n], "tests": t, "ready": k, "report_ready": t > 0 and k > 0})
    return out


# ----------------------------------------------------------- OTP delivery
def _send_otp(phone: str, code: str) -> None:
    """Pinnacle WhatsApp AUTHENTICATION template (body {{1}} = code, copy-code button). 'test' provider = staging only."""
    mode = os.environ.get("B2C_OTP_PROVIDER", "pinnacle").strip().lower()
    if mode == "test":
        if not _test_env():
            raise HTTPException(503, "Test verification is disabled outside an explicitly enabled test environment.")
        print("[b2c test otp] %s -> %s" % (phone[-4:].rjust(10, "*"), code), flush=True)
        return
    url, key, tpl = os.environ.get("PINNACLE_WA_URL", ""), os.environ.get("PINNACLE_WA_APIKEY", ""), os.environ.get("B2C_OTP_TEMPLATE", "")
    if not (url.startswith("https://") and key and tpl):
        raise HTTPException(503, "Verification by WhatsApp is not configured yet. Please contact the centre.")
    body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": "91" + phone, "type": "template",
            "template": {"name": tpl, "language": {"code": os.environ.get("B2C_OTP_LANG", "en")},
                         "components": [{"type": "body", "parameters": [{"type": "text", "text": code}]}]}}
    if os.environ.get("B2C_OTP_BUTTON", "").strip().lower() == "copy":          # only for a real Authentication template with a copy-code button
        body["template"]["components"].append({"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": code}]})
    req = URLRequest(url, data=json.dumps(body).encode(), method="POST",
                     headers={"Content-Type": "application/json", "apikey": os.environ.get("PINNACLE_WA_AUTH_HEADER_VALUE", key)})
    try:
        with urlopen(req, timeout=12) as resp:
            resp.read(4096)
    except HTTPError:
        raise HTTPException(502, "Could not send the verification code. Please try again later.")
    except (URLError, TimeoutError, OSError):
        raise HTTPException(503, "Verification is temporarily unreachable.")


def issue_otp(inst_id: int, ph: str) -> str:
    code = "%06d" % secrets.randbelow(1000000)
    conn = _conn()
    try:
        ensure_tables(conn)
        cur = conn.cursor()
        cur.execute("DELETE FROM sahasra_b2c_otp WHERE institution_id=? AND phone_hash=?", (inst_id, _hash(ph)))
        cur.execute("INSERT INTO sahasra_b2c_otp (institution_id, phone_hash, code_hash, expires_at, attempts, consumed) VALUES (?,?,?,?,0,0)",
                    (inst_id, _hash(ph), _otp_hash(inst_id, ph, code), _iso(_utc() + timedelta(minutes=OTP_MINUTES))))
        conn.commit()
    finally:
        conn.close()
    return code


def check_otp(inst_id: int, ph: str, code: str) -> bool:
    if _bypass(ph):
        return hmac.compare_digest(code, os.environ.get("B2C_TEST_CODE", "123456"))
    conn = _conn()
    try:
        ensure_tables(conn)
        cur = conn.cursor()
        cur.execute("SELECT code_hash, expires_at, attempts, consumed FROM sahasra_b2c_otp WHERE institution_id=? AND phone_hash=?", (inst_id, _hash(ph)))
        r = _row(cur)
        if not r or r["consumed"] or int(r["attempts"]) >= 5 or datetime.fromisoformat(r["expires_at"]) <= _utc():
            return False
        ok = hmac.compare_digest(r["code_hash"], _otp_hash(inst_id, ph, code))
        cur.execute("UPDATE sahasra_b2c_otp SET attempts = attempts + 1, consumed = ? WHERE institution_id=? AND phone_hash=? AND consumed = 0",
                    (1 if ok else 0, inst_id, _hash(ph)))
        conn.commit()
        return ok and cur.rowcount == 1
    finally:
        conn.close()


# ---------------------------------------------------------------- sessions
def new_session(inst_id: int, ph: str) -> str:
    token = secrets.token_urlsafe(48)
    conn = _conn()
    try:
        ensure_tables(conn)
        conn.cursor().execute("INSERT INTO sahasra_b2c_sessions (token_hash, institution_id, phone10, expires_at, revoked) VALUES (?,?,?,?,0)",
                              (_hash(token), inst_id, ph, _iso(_utc() + timedelta(hours=SESSION_HOURS))))
        conn.commit()
    finally:
        conn.close()
    return token


def session_from_request(request: Request, client: str):
    """-> (inst, session dict). Token must belong to THIS centre."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not re.fullmatch(r"[A-Za-z0-9_-]{30,200}", token):
        raise HTTPException(401, "Please sign in with your mobile number.")
    inst = institution_by_prefix(client)
    if not b2c_login_enabled(inst):
        raise HTTPException(403, "Patient login is not available for this centre.")
    conn = _conn()
    try:
        ensure_tables(conn)
        cur = conn.cursor()
        cur.execute("SELECT * FROM sahasra_b2c_sessions WHERE token_hash=? AND institution_id=? AND revoked=0", (_hash(token), int(inst["id"])))
        s = _row(cur)
    finally:
        conn.close()
    if not s or datetime.fromisoformat(s["expires_at"]) <= _utc():
        raise HTTPException(401, "Session expired. Please verify your mobile number again.")
    s["token_hash"] = _hash(token)
    return inst, s


def subject_id(inst: dict, sess: dict) -> str:
    """Stable id of the picked patient (same person = same id across sessions). Used to bind payments."""
    if not sess.get("picked_ref"):
        raise HTTPException(409, "Choose who the report is for first.")
    return "%s:%s" % (_hash("%d|%s" % (int(inst["id"]), sess["phone10"]))[:24], sess["picked_ref"])


def authorize_bill(inst: dict, sess: dict, bill_no: str) -> dict:
    """Server-side proof that this bill is one of the PICKED patient's bills on THIS phone at THIS centre."""
    if not re.fullmatch(r"[A-Za-z0-9_\-/]{3,40}", bill_no or ""):
        raise HTTPException(400, "Invalid bill number.")
    subject_id(inst, sess)
    for b in bills_for_patient(inst, sess["phone10"], sess["picked_ref"]):
        if b["bill_no"] == bill_no:
            return b
    raise HTTPException(404, "No report found for this bill.")


# ------------------------------------------------------------------ router
class OtpStart(BaseModel):
    client: str = Field(min_length=1, max_length=50)
    phone: str = Field(max_length=20)


class OtpCheck(OtpStart):
    code: str = Field(max_length=10)


class Pick(BaseModel):
    client: str = Field(min_length=1, max_length=50)
    ref: str = Field(max_length=40)


def build_router() -> APIRouter:
    router = APIRouter()

    @router.post("/public/b2c/request-otp")
    def request_otp(body: OtpStart, request: Request):
        inst = institution_by_prefix(body.client)
        if not b2c_login_enabled(inst):
            raise HTTPException(404, "Patient login is not available for this centre.")
        ph = phone10(body.phone)
        ip = request.client.host if request.client else "unknown"
        _rate("start-ip", ip, inst["id"], "ip", 15)
        _rate("start-phone", "global", inst["id"], ph, 3)
        msg = "If this number is registered with the centre, a verification code has been sent on WhatsApp."
        if _bypass(ph):
            print("[b2c] TEST BYPASS phone in use (no WhatsApp sent) - disable B2C_TEST_PHONE after testing", flush=True)
        elif patients_for_phone(inst, ph):                     # only real patients of THIS centre ever get a code
            _send_otp(ph, issue_otp(int(inst["id"]), ph))
        return {"status": "success", "message": msg}

    @router.post("/public/b2c/verify-otp")
    def verify_otp(body: OtpCheck, request: Request):
        inst = institution_by_prefix(body.client)
        if not b2c_login_enabled(inst):
            raise HTTPException(404, "Patient login is not available for this centre.")
        ph = phone10(body.phone)
        if not re.fullmatch(r"\d{6}", body.code or ""):
            raise HTTPException(400, "Enter the 6-digit code.")
        ip = request.client.host if request.client else "unknown"
        _rate("verify-ip", ip, inst["id"], "ip", 30)
        _rate("verify-phone", "global", inst["id"], ph, 8)
        if not check_otp(int(inst["id"]), ph, body.code):
            raise HTTPException(401, "Invalid or expired code.")
        people = patients_for_phone(inst, ph)
        if not people:
            raise HTTPException(401, "Invalid or expired code.")
        return {"status": "success", "access_token": new_session(int(inst["id"]), ph), "expires_in": SESSION_HOURS * 3600,
                "count": len(people), "patients": people}

    @router.get("/public/b2c/patients")
    def patients(request: Request, client: str = Query(..., min_length=1, max_length=50)):
        inst, s = session_from_request(request, client)
        people = patients_for_phone(inst, s["phone10"])
        return {"status": "success", "count": len(people), "patients": people, "picked": s.get("picked_ref")}

    @router.post("/public/b2c/select")
    def select(body: Pick, request: Request):
        inst, s = session_from_request(request, body.client)
        if body.ref not in {p["ref"] for p in patients_for_phone(inst, s["phone10"])}:        # server-recomputed; browser value is only a key
            raise HTTPException(404, "That person is not on this number.")
        conn = _conn()
        try:
            conn.cursor().execute("UPDATE sahasra_b2c_sessions SET picked_ref=? WHERE token_hash=? AND institution_id=?",
                                  (body.ref, s["token_hash"], int(inst["id"])))
            conn.commit()
        finally:
            conn.close()
        return {"status": "success"}

    @router.get("/public/b2c/bills")
    def bills(request: Request, client: str = Query(..., min_length=1, max_length=50)):
        inst, s = session_from_request(request, client)
        subject_id(inst, s)
        from auth.whitelabel import get_config
        from auth import merchant as mer
        cfg = get_config(int(inst["id"]))
        premium = bool(cfg["smart_report_b2c"]) and not mer.is_complete_row(mer.get_for_payment(int(inst["id"])))
        items = bills_for_patient(inst, s["phone10"], s["picked_ref"])
        return {"status": "success", "bills": items, "premium_available": premium}

    @router.get("/public/b2c/report/free/{bill_no}")
    def free_report(bill_no: str, request: Request, client: str = Query(..., min_length=1, max_length=50)):
        inst, s = session_from_request(request, client)
        bill = authorize_bill(inst, s, bill_no)
        if not bill["report_ready"]:
            raise HTTPException(409, "This report is not ready yet.")
        try:
            from reports.free_report import build_free_report
        except ImportError:
            raise HTTPException(501, "The free report is not set up yet.")
        try:
            pdf = build_free_report(inst, bill_no)
        except NotImplementedError:
            raise HTTPException(501, "The free report is not set up yet.")
        except ValueError:
            raise HTTPException(409, "This report is not ready yet.")
        except Exception as exc:
            if type(exc).__name__ == "ReportBlocked":      # the centre refused (e.g. dues pending): show their reason, no fallback
                raise HTTPException(403, str(exc) or "This report cannot be released right now. Please contact the centre.")
            raise
        return Response(content=pdf, media_type="application/pdf", headers={
            "Content-Disposition": 'attachment; filename="report_%s.pdf"' % re.sub(r"[^A-Za-z0-9_-]", "_", bill_no),
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    @router.post("/public/b2c/logout")
    def logout(request: Request, client: str = Query(..., min_length=1, max_length=50)):
        inst, s = session_from_request(request, client)
        conn = _conn()
        try:
            conn.cursor().execute("UPDATE sahasra_b2c_sessions SET revoked=1 WHERE token_hash=? AND institution_id=?", (s["token_hash"], int(inst["id"])))
            conn.commit()
        finally:
            conn.close()
        return {"status": "success"}

    return router
