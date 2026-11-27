"""Server-side session token for premium (activation-code) chat.  patch186

Issued only after /verify-otp succeeds. Stored (hash only) in the same Upstash Redis already used for the device lock -
NO SQL write, nothing is written to any hospital database. One live token per activation code (a new login replaces the
old one). /ask must present it as 'Authorization: Bearer <token>'.

PREMIUM_TOKEN_ENFORCE=0 (default): log-only, requests without a valid token are still served (safe roll-out).
PREMIUM_TOKEN_ENFORCE=1           : requests without a valid token are refused.
PREMIUM_TOKEN_HOURS (default 8)   : token lifetime.
The licence check (revoked / expired code) still runs on every request, as before.
"""
import hashlib
import os
import secrets

from auth.device_lock import _redis_command


def _ttl() -> int:
    try:
        return max(300, int(float(os.environ.get("PREMIUM_TOKEN_HOURS", "8")) * 3600))
    except ValueError:
        return 8 * 3600


def _enforce() -> bool:
    return os.environ.get("PREMIUM_TOKEN_ENFORCE", "0").strip() == "1"


def _h(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue(code: str):
    """New token for this code (replaces any earlier one). None if the store is unreachable."""
    code = (code or "").upper()
    token = secrets.token_urlsafe(32)
    try:
        old = _redis_command("GET", "ptokc:" + code).get("result")
        if old:
            _redis_command("DEL", "ptok:" + old)
        _redis_command("SET", "ptok:" + _h(token), code, "EX", _ttl())
        _redis_command("SET", "ptokc:" + code, _h(token), "EX", _ttl())
        return token
    except Exception as e:
        print("[premium_token] issue failed:", type(e).__name__, flush=True)
        return None


def revoke(code: str) -> None:
    code = (code or "").upper()
    try:
        old = _redis_command("GET", "ptokc:" + code).get("result")
        if old:
            _redis_command("DEL", "ptok:" + old)
        _redis_command("DEL", "ptokc:" + code)
    except Exception as e:
        print("[premium_token] revoke failed:", type(e).__name__, flush=True)


def check_request(request, code: str):
    """None = let the request through; otherwise the message to show the user."""
    auth = request.headers.get("authorization", "") or ""
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    problem = None
    if not token:
        problem = "missing"
    else:
        try:
            owner = _redis_command("GET", "ptok:" + _h(token)).get("result")
            if owner is None:
                problem = "invalid_or_expired"
            elif owner != (code or "").upper():
                problem = "wrong_code"
        except Exception as e:
            problem = "store_error:" + type(e).__name__
    if not problem:
        return None
    print("[premium_token] %s code=%s*** enforce=%s" % (problem, (code or "")[:4], _enforce()), flush=True)
    if not _enforce():
        return None
    return "Your session has expired. Please enter your activation code again."
