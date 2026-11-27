"""Free-tier (normal) lab report PDF: plain, deterministic, NO LLM, no signatures/stamps.
Source = the same authenticated-only LIS rows the Smart Report uses (reports.ready_patients._bill_data).

  build_free_report(inst, bill_no) -> PDF bytes
  render_free_report(info, rows, lab_name) -> PDF bytes   (pure; used by tests/preview)
"""
import html
import re
from collections import OrderedDict
from datetime import datetime
from io import BytesIO

from jinja2 import Environment

_NUM = re.compile(r"^\s*[<>]?\s*(-?\d+(?:\.\d+)?)\s*$")

_TPL = Environment(autoescape=True).from_string("""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:Inter,Arial,Helvetica,sans-serif;font-size:9.5px;color:#111;-webkit-print-color-adjust:exact}
.hd{border-bottom:2px solid #0b2a4a;padding-bottom:7px;margin-bottom:9px;display:flex;justify-content:space-between;align-items:flex-end}
.hd h1{font-size:15px;color:#0b2a4a}.hd span{font-size:8.5px;color:#555}
.pt{display:grid;grid-template-columns:1fr 1fr;gap:2px 24px;font-size:9px;margin-bottom:10px}
.pt div{display:flex}.pt b{width:92px;font-weight:600;color:#444}.pt i{font-style:normal;font-weight:600}
h2{font-size:10.5px;text-align:center;letter-spacing:.08em;text-transform:uppercase;border:1px solid #222;background:#f1f5f9;padding:3px;margin:12px 0 0}
table{width:100%;border-collapse:collapse}
th{font-size:8.5px;text-align:left;padding:4px 6px;border:1px solid #222;border-top:0;background:#fff}
td{padding:4px 6px;vertical-align:top;border-bottom:1px solid #eee;font-size:9.2px}
tr{break-inside:avoid}.v{text-align:right;white-space:nowrap}.m{font-size:7.8px;color:#555;margin-top:1px}
.hi,.lo{font-weight:700}.fl{display:inline-block;margin-left:4px;font-size:8px;font-weight:700;color:#b91c1c}
.ref{white-space:pre-line;font-size:8.8px}
.nt{font-size:8px;color:#444;margin-top:2px;white-space:pre-line}.tx{padding:4px 6px 6px;font-size:9px;white-space:pre-line}
.ft{margin-top:14px;font-size:8px;color:#555;text-align:center;border-top:1px solid #ddd;padding-top:6px}
</style></head><body>
<div class="hd"><h1>{{ lab }}</h1><span>Laboratory Report</span></div>
<div class="pt">
 <div><b>Name</b><i>{{ p.name }}</i></div><div><b>Registered On</b>{{ p.date }}</div>
 <div><b>Age / Gender</b>{{ p.age_gender }}</div><div><b>Bill / Req No.</b><i>{{ p.bill }}</i></div>
 {% if p.uhid %}<div><b>UHID</b>{{ p.uhid }}</div>{% endif %}{% if p.doctor %}<div><b>Referred By</b>{{ p.doctor }}</div>{% endif %}
 {% if p.sample %}<div><b>Sample Collected</b>{{ p.sample }}</div>{% endif %}
</div>
{% for g in groups %}
<h2>{{ g.name }}</h2>
<table><tr><th style="width:36%">Test Name</th><th style="width:14%;text-align:right">Observed Value</th><th style="width:12%">Units</th><th>Biological Reference Interval</th></tr>
{% for r in g.rows %}{% if r.sub and (loop.first or loop.previtem.sub != r.sub) %}<tr><td colspan="4" style="background:#eef2f7;font-weight:700;font-size:9px;border-top:1px solid #cbd5e1">{{ r.sub }}</td></tr>{% endif %}<tr><td{% if r.bold %} style="font-weight:700"{% endif %}>{{ r.name }}{% if r.method %}<div class="m">Method: {{ r.method }}</div>{% endif %}{% if r.note %}<div class="nt">{{ r.note }}</div>{% endif %}</td>
<td class="v {{ r.cls }}">{{ r.value }}{% if r.flag %}<span class="fl">{{ r.flag }}</span>{% endif %}</td><td>{{ r.unit }}</td><td class="ref">{{ r.ref }}</td></tr>{% if r.text %}<tr><td colspan="4" class="tx">{{ r.text }}</td></tr>{% endif %}{% endfor %}
</table>{% endfor %}
<div class="ft">End of report · Please correlate with clinical findings. Values marked H / L are outside the reference interval.<br>This is a computer-generated copy of authenticated results.</div>
</body></html>""")


def _s(v):
    return "" if v is None else str(v).strip()


_BLOCK = re.compile(r"(?i)<\s*(?:br\s*/?|/p|/div|/tr|/h[1-6]|/table)\s*>")
_LI = re.compile(r"(?i)<\s*li[^>]*>")
_TD = re.compile(r"(?i)</t[dh]\s*>")
_STYLE = re.compile(r"(?is)<\s*(style|script)[^>]*>.*?<\s*/\s*\1\s*>")
_TAG = re.compile(r"<[^>]{0,500}>")


def _clean(v):
    """LIS text fields hold HTML (<div>, <br />, &nbsp;, &lt; ...). -> plain text with line breaks. Never emits markup."""
    t = _s(v)
    if not t:
        return ""
    t = _STYLE.sub("", t)
    t = _LI.sub("\n\u2022 ", t)
    t = _TD.sub("  ", t)
    t = _BLOCK.sub("\n", t)
    t = _TAG.sub("", t)
    t = html.unescape(t).replace("\xa0", " ")
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r" *\n *", "\n", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def _num(v):
    m = _NUM.match(_s(v))
    return float(m.group(1)) if m else None


def _row(r):
    val, lo, hi = _s(r.get("PVALUE")), _num(r.get("MINVALUE")), _num(r.get("MAXVALUE"))
    desc = _clean(r.get("DESCRIPTION"))
    ref = desc if desc else _clean(r.get("MM")) if _clean(r.get("MM")) else ("%g - %g" % (lo, hi) if (lo is not None and hi is not None and (lo or hi)) else "")
    n, flag = _num(val), ""
    if n is not None and lo is not None and hi is not None and (lo or hi):
        flag = "L" if n < lo else ("H" if n > hi else "")
    return {"name": _clean(r.get("PARAMNAME")) or "-", "method": _clean(r.get("METHOD")), "value": val, "unit": _s(r.get("UNITDESC")),
            "ref": ref, "bold": bool(r.get("ISBOLD")) and str(r.get("ISBOLD")) not in ("0", "False"), "flag": flag,
            "note": "\n".join(x for x in (_clean(r.get("NOTE")), _clean(r.get("ADVISE")), _clean(r.get("REMARKS1"))) if x), "text": _clean(r.get("TEXT")),
            "cls": "hi" if flag == "H" else ("lo" if flag == "L" else "")}


def render_free_report(info, rows, lab_name):
    groups = OrderedDict()
    for r in rows:
        sec = _s(r.get("SECTION")) or _s(r.get("PARAMHEADNAME")) or "Results"
        groups.setdefault(sec, []).append(dict(_row(r), sub=_s(r.get("SUB"))))
    uhid = _s(info.get("uhid"))
    p = {"name": _s(info.get("name")) or "-", "bill": _s(info.get("bill")) or "-", "date": _s(info.get("registration_date")),
         "age_gender": " / ".join(x for x in (_s(info.get("age")), _s(info.get("gender"))) if x and x != "-no_data") or "-",
         "uhid": "" if uhid in ("", "-no_data") else uhid, "doctor": _s(info.get("doctor")), "sample": _s(info.get("sample"))}
    html = _TPL.render(lab=lab_name or "Laboratory", p=p, groups=[{"name": k, "rows": v} for k, v in groups.items()])
    from playwright.sync_api import sync_playwright
    foot = ('<div style="width:100%%;font:7.5px Arial;color:#666;padding:0 12mm;display:flex;justify-content:space-between">'
            '<span>%s · %s</span><span>Page <span class="pageNumber"></span> of <span class="totalPages"></span></span></div>'
            % (re.sub(r"[<>&]", "", p["name"]), re.sub(r"[<>&]", "", p["bill"])))
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        try:
            pg = b.new_page()
            pg.set_content(html, wait_until="load")
            return pg.pdf(format="A4", print_background=True, display_header_footer=True, header_template="<div></div>",
                          footer_template=foot, margin=dict(top="12mm", bottom="14mm", left="11mm", right="11mm"))
        finally:
            b.close()


_KONACC_HEAD = (
    "SELECT TOP 1 F.UHID, (ISNULL(I.SALUTATION,'') + ' ' + F.NAME) AS NAME, F.AGE, F.AGETYPE, F.GENDER, F.BILLDATE, F.LOCATIONID, "
    "H.DOCNAME, Ref.REFCUSTNAME, (SELECT MAX(G.SAMPLECOLLECTEDDATE) FROM trnInvStatus G WHERE G.BILLNO = F.BILLNO) AS SAMPLEDT "
    "FROM trnINVLABPRI F LEFT JOIN mstSalutation I ON F.SALUTATION = I.ID LEFT JOIN mstRefDoctor H ON F.REFDOCTCODE = H.DOCID "
    "LEFT JOIN tblccRefCustomInfo Ref ON Ref.REFCUSTID = F.REFCUSTID WHERE F.BILLNO = ?")
_KONACC_ROWS = (
    "SELECT TOP 600 A.BILLNO, A.INVCODE, A.PARAMID, B.PARAMNAME, B.METHOD, A.PARAMHEADNAME, A.PVALUE, C.UNITDESC, A.MINVALUE, A.MAXVALUE, "
    "A.DESCRIPTION, A.ISBOLD, A.NOTE, A.ADVISE, A.REMARKS1, A.TEXT, IH.INVHEADERNAME AS SUBDEPTNAME, J.INVNAME, N.SPECIALIZATIONNAME AS DEPARTMENTNAME, "
    "(SELECT TOP 1 PR.PARAMMETHOD FROM trnParamRanges PR WHERE PR.PARAMID = A.PARAMID AND PR.METHODID = A.METHODID AND PR.LOCATIONID = ? "
    "AND PR.PARAMMETHOD <> '') AS MM "
    "FROM trnParamResult A INNER JOIN trnParameter B ON A.PARAMID = B.PARAMID LEFT JOIN mstUNITS C ON A.UNITID = C.UNITID "
    "INNER JOIN trnInvStatus G ON A.BILLNO = G.BILLNO AND G.TCODE = A.INVCODE INNER JOIN mstINVESTIGATIONS J ON A.INVCODE = J.INVCODE "
    "LEFT JOIN mstAuthorisations M ON M.AUTHID = A.INCHARGE LEFT JOIN mstSpecialization N ON M.DEPARTMENTID = N.SPECIALIZATIONID "
    "LEFT JOIN mstInvHeaderMapping IHM ON G.TCODE = IHM.INVCODE LEFT JOIN mstInvHeader IH ON IHM.INVHEADERID = IH.INVHEADERID "
    "WHERE G.STATUS = 'Authenticated' AND A.BILLNO = ? AND ((A.PVALUE IS NOT NULL AND A.PVALUE <> '') OR (A.TEXT IS NOT NULL AND A.TEXT <> '')) "
    "ORDER BY A.HEADERID, A.mstPTID")


def _konacc(inst, bill_no, pw):
    """Konacc LIS: richer rows (department, sub-department, notes, descriptive text, per-location ranges). No signatures/images."""
    from database.connection import get_hospital_connection
    conn = get_hospital_connection(inst["db_name"], inst.get("db_server"), inst.get("db_user"), pw)
    if not conn:
        raise ConnectionError("Could not connect to the hospital database.")
    try:
        cur = conn.cursor()
        cur.execute(_KONACC_HEAD, (bill_no,))
        h = cur.fetchone()
        if not h:
            raise ValueError("no bill")
        hc = [d[0] for d in cur.description]
        h = dict(zip(hc, h))
        cur.execute(_KONACC_ROWS, (h.get("LOCATIONID"), bill_no))
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        conn.close()
    for r in rows:
        r["SECTION"] = _s(r.get("SUBDEPTNAME")) or _s(r.get("DEPARTMENTNAME")) or _s(r.get("PARAMHEADNAME"))
        r["SUB"] = _s(r.get("INVNAME")) if _s(r.get("INVNAME")).lower() != _s(r.get("SECTION")).lower() else ""
    info = {"uhid": _s(h.get("UHID")), "name": _s(h.get("NAME")), "age": "%s %s" % (_s(h.get("AGE")), _s(h.get("AGETYPE"))),
            "gender": _s(h.get("GENDER")), "registration_date": str(h.get("BILLDATE") or "")[:10],
            "doctor": _s(h.get("DOCNAME")) or _s(h.get("REFCUSTNAME")), "sample": str(h.get("SAMPLEDT") or "")[:16]}
    return info, rows


def _api_pdf(inst, bill_no):
    """Konacc's own report: GET <API>?billNo=.. -> [{"url": ".../EcomV3/iTextReports/<bill>_xxx.pdf", "Status": "Success"}].
    The working public path has no 'EcomV3'. Host-pinned; the file name must start with this bill number; must be a real PDF."""
    import json
    import os
    from urllib.parse import quote, urlparse
    from urllib.request import Request, urlopen
    api = os.environ.get("KONACC_REPORT_API", "https://app.konacc.com/eCommerceNew/api/User/ReportDownload")
    hosts = {h.strip().lower() for h in os.environ.get("KONACC_REPORT_HOSTS", "app.konacc.com").split(",") if h.strip()}
    hdr = {"Accept": "application/json"}
    if os.environ.get("KONACC_REPORT_TOKEN"):
        hdr["Authorization"] = os.environ["KONACC_REPORT_TOKEN"]
    import time
    item, raw = None, ""
    for attempt in (1, 2):                 # the LIS may still be generating the file: one retry
        with urlopen(Request(api + "?billNo=" + quote(bill_no, safe=""), headers=hdr), timeout=45) as r:
            raw = r.read(65536).decode("utf-8", "replace")
        try:
            d = json.loads(raw)
        except ValueError:
            d = None
        item = d[0] if isinstance(d, list) and d else d
        if isinstance(item, dict) and str(item.get("Status", "")).lower() == "success" and item.get("url"):
            break
        if attempt == 1:
            time.sleep(3)
    else:
        raise ValueError("report api returned no url; response=%s" % raw[:300].replace("\n", " "))
    url = str(item["url"]).replace("/EcomV3/", "/")
    u = urlparse(url)
    if u.scheme != "https" or (u.hostname or "").lower() not in hosts or not u.path.lower().endswith(".pdf"):
        raise ValueError("report url not allowed")
    fname = u.path.rsplit("/", 1)[-1]
    if bill_no.upper() not in fname.upper():
        raise ValueError("report file does not belong to this bill (got %r for %s)" % (fname, bill_no))
    with urlopen(Request(url), timeout=60) as r:
        pdf = r.read(25 * 1024 * 1024 + 1)
    if len(pdf) > 25 * 1024 * 1024 or not pdf.startswith(b"%PDF"):
        raise ValueError("not a pdf")
    return pdf


def build_free_report(inst, bill_no):
    import os
    if str(inst.get("client_prefix") or "").upper() in [x.strip().upper() for x in os.environ.get("FREE_REPORT_API_CLIENTS", "").split(",") if x.strip()]:
        try:
            pdf = _api_pdf(inst, bill_no)
            print("[free_report] source=client-api bill=%s bytes=%d" % (bill_no, len(pdf)), flush=True)
            return pdf
        except Exception as exc:                # never block the patient: fall back to the plain report built from the LIS
            print("[free_report] client report api failed, using plain report:", type(exc).__name__, str(exc)[:200])
    print("[free_report] source=plain bill=%s (FREE_REPORT_API_CLIENTS=%r, client=%r)" % (bill_no, os.environ.get("FREE_REPORT_API_CLIENTS", ""), inst.get("client_prefix")), flush=True)
    return _build_plain(inst, bill_no)


def _build_plain(inst, bill_no):
    from auth.secrets_crypto import decrypt_secret
    from reports.ready_patients import _bill_data
    pw = decrypt_secret(inst["db_password"]) if inst.get("db_password") else None
    import os
    rows, info = [], None
    if str(inst.get("client_prefix") or "").upper() in [x.strip().upper() for x in os.environ.get("FREE_REPORT_RICH_CLIENTS", "KONACC").split(",") if x.strip()]:
        try:
            info, rows = _konacc(inst, bill_no, pw)
        except Exception as exc:              # unverified schema: never block the patient, fall back to the generic query
            print("[free_report] rich query failed, using generic:", type(exc).__name__, str(exc)[:200])
            info, rows = None, []
    if not rows:
        info, raw = _bill_data(bill_no, inst["db_name"], inst.get("db_server"), inst.get("db_user"), pw)
        rows = raw.get("trnparamresult") or []
    if not rows:
        raise ValueError("no authenticated results")      # caller turns this into a clean 'not ready' message
    info["bill"] = bill_no
    return render_free_report(info, rows, inst.get("name") or "Laboratory")
