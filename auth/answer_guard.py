"""Answer checking + monitoring for the B2B chat (patch176). Read-only: touches no client data, writes only logs/sahasra_metrics.jsonl."""
import json, os, re, threading, time
from fastapi import HTTPException

try:        # patch178: extra native table labels
    from auth import label_extra as _le
    _le.install()
except Exception as _e:
    print("[label_extra] skipped:", type(_e).__name__, flush=True)

_BRACE = re.compile(r"\{([^{}A-Za-z0-9][^{}]*)\}")        # stray {braces} left around a translated phrase
CTX = threading.local()
_LOCK = threading.Lock()
_LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
_LOG = os.path.join(_LOG_DIR, "sahasra_metrics.jsonl")
_MAX_BYTES = 20 * 1024 * 1024
SAFE_MSG = "Sorry, I could not prepare that answer just now. Please try again in a moment, or ask in English."
_LEAK = re.compile(r"(?is)traceback \(most recent|pyodbc|\[sql server\]|sqlstate|\bselect\b.{0,80}\bfrom\b\s+\w+|\bexception\b:|\bhttpexception\b|sahasra_b2b_|\bapi[_-]?key\b|bearer\s+[a-z0-9._-]{12,}")
_CANNED = ("you can ask:", "sorry, i could not", "i can only access")
_AI_INTENTS = {"ai_support"}
_CANT_INTENTS = {"clarify", "unknown", "fallback", "forbidden"}


def note_lang(lang):
    CTX.lang = lang


def _lo():
    try:
        from agent import lang_out
        return lang_out
    except Exception:
        return None


def verify(res):
    """Final check on the reply. Returns (res, flags). Never raises."""
    flags = {"lang_ok": None, "nums_ok": None, "leak": False, "english_fallback": False}
    try:
        if not isinstance(res, dict) or res.get("status") not in ("success", None):
            return res, flags
        ans = res.get("answer")
        if not isinstance(ans, str) or not ans.strip():
            return res, flags
        fixed = _BRACE.sub(r"\1", ans)
        if fixed != ans:
            res = dict(res); res["answer"] = ans = fixed
        if _LEAK.search(ans):                      # internal detail must never reach a client
            flags["leak"] = True
            out = dict(res); out["answer"] = SAFE_MSG
            for k in ("table", "table2", "answer_en"):
                out.pop(k, None)
            return out, flags
        lo = _lo(); lang = getattr(CTX, "lang", None)
        if lo is None or not lang:
            return res, flags
        en = res.get("answer_en")
        if isinstance(en, str) and en.strip() and en != ans:       # numbers/dates in the source must survive translation
            try:
                ok = lo._nums(lo._iso_dates(en)) <= lo._nums(ans)
            except Exception:
                ok = True
            flags["nums_ok"] = bool(ok)
            if not ok:                                              # a correct English answer beats a wrong translated one
                out = dict(res); out["answer"] = en
                return out, flags
        roman_reply = len(lang) > 2 and lang[2] == "roman" and os.getenv("SAHASRA_ROMAN_REPLY", "native").lower() == "roman"
        if not roman_reply and sum(1 for c in ans if c.isascii() and c.isalpha()) >= 6:
            flags["lang_ok"] = bool(lo._in_script(ans, lang[0]))
            flags["english_fallback"] = not flags["lang_ok"]
        elif not roman_reply:
            flags["lang_ok"] = True
    except Exception:
        pass
    return res, flags


def _write(ev):
    try:
        os.makedirs(_LOG_DIR, exist_ok=True)
        with _LOCK:
            if os.path.exists(_LOG) and os.path.getsize(_LOG) > _MAX_BYTES:
                os.replace(_LOG, _LOG + ".1")
            with open(_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception:
        pass


def monitored_chat(inner, body, request):
    q = str(getattr(body, "message", "") or "")
    client = str(getattr(body, "client", "") or "").upper()
    CTX.lang = None
    t0 = time.time()
    ev = {"ts": int(t0), "client": client}
    try:
        res = inner(body, request)
    except HTTPException as e:
        ev.update(status=e.status_code, ms=int((time.time() - t0) * 1000)); _write(ev); raise
    except Exception as e:
        ev.update(status=500, error=type(e).__name__, ms=int((time.time() - t0) * 1000)); _write(ev); raise
    res, fl = verify(res)
    lang = getattr(CTX, "lang", None)
    intent = res.get("intent") if isinstance(res, dict) else None
    ans = (res.get("answer") if isinstance(res, dict) else "") or ""
    canned = isinstance(ans, str) and ans.strip().lower().startswith(_CANNED)
    ev.update(status=200, intent=intent, lang=(lang[0] if lang else "en"), script=(lang[2] if lang and len(lang) > 2 else ("native" if lang else "")),
              ai_path=intent in _AI_INTENTS, cant=bool(intent in _CANT_INTENTS or canned), ms=int((time.time() - t0) * 1000), **fl)
    if ev["ai_path"] or ev["cant"] or ev["english_fallback"] or fl["leak"] or fl["nums_ok"] is False:
        ev["q"] = q[:120]            # question text kept only for flagged cases, to turn into fast rules; never the answer
    _write(ev)
    return res


def _pct(v, p):
    if not v: return 0
    v = sorted(v); return v[min(len(v) - 1, int(len(v) * p))]


def summary(hours=24):
    since = time.time() - hours * 3600
    rows = []
    for path in (_LOG + ".1", _LOG):
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    try:
                        e = json.loads(line)
                        if e.get("ts", 0) >= since: rows.append(e)
                    except Exception:
                        pass
        except OSError:
            pass
    def block(rs):
        n = len(rs); ms = [r.get("ms", 0) for r in rs if r.get("status") == 200]
        c = lambda k: sum(1 for r in rs if r.get(k) is True)
        nl = [r for r in rs if r.get("lang_ok") is not None]
        return {"requests": n, "errors": sum(1 for r in rs if r.get("status") != 200),
                "p50_ms": _pct(ms, .5), "p95_ms": _pct(ms, .95),
                "ai_path_rate": round(c("ai_path") / n, 3) if n else 0, "cant_answer_rate": round(c("cant") / n, 3) if n else 0,
                "non_english_requests": len(nl), "english_fallback": c("english_fallback"),
                "reply_language_ok_rate": round(sum(1 for r in nl if r["lang_ok"]) / len(nl), 3) if nl else None,
                "numbers_mismatch": sum(1 for r in rs if r.get("nums_ok") is False), "leaks_blocked": c("leak")}
    by = {}
    for r in rows: by.setdefault(r.get("client") or "?", []).append(r)
    flagged = {}
    for r in rows:
        if r.get("q") and (r.get("ai_path") or r.get("cant")):
            k = (r["q"].strip().lower(), r.get("lang"))
            flagged[k] = flagged.get(k, 0) + 1
    top = sorted(flagged.items(), key=lambda x: -x[1])[:20]
    return {"hours": hours, "overall": block(rows), "by_client": {k: block(v) for k, v in by.items()},
            "top_unmatched_questions": [{"q": k[0], "lang": k[1], "count": v} for k, v in top],
            "recent_english_fallbacks": [{"q": r.get("q"), "lang": r.get("lang")} for r in rows if r.get("english_fallback")][-10:]}
