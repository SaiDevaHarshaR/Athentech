"""Smart Report PDF for PATIENT lab reports (B2B portal). Read-only. Template: edit smart_report_config.json or add a @section."""
import io, os, json
from datetime import datetime
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import BaseDocTemplate, Frame, PageTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether

ENABLED_CLIENTS = {"CM"}
DEFAULT_CONFIG = {
    "brand_color": "#0F766E",
    "title": "Smart Report",
    "sections": ["patient", "summary", "results", "notes"],      # order = page order; remove/add ids freely
    "titles": {"patient": "Patient details", "summary": "At a glance", "results": "Test results", "notes": "Notes"},
    "show_reference_range": True,
    "flag_abnormal": True,
    "group_by_panel": True,
    "footer_text": "This is a computer-generated summary. Please correlate clinically.",
    "notes_text": "",
}
SECTIONS = {}
def section(sid):
    def deco(fn):
        SECTIONS[sid] = fn
        return fn
    return deco

def load_config(client):
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "smart_report_config.json")
    try:
        allc = json.load(open(p, encoding="utf-8"))
        over = allc.get(str(client).upper()) or allc.get("default") or {}
        for k, v in over.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict): cfg[k].update(v)
            else: cfg[k] = v
    except Exception:
        pass
    return cfg

def _t(s, n=80):
    return str(s if s is not None else "").encode("latin-1", "replace").decode("latin-1")[:n]
def _clean(v):
    v = str(v if v is not None else "").strip()
    return "" if v.lower() in ("none", "null", "nan", "-") else v
def _num(v):
    try: return float(str(v).replace(",", "").strip())
    except Exception: return None

def fetch_report(Q, org_code, bill_no):
    """Q(sql, params) -> rows. SELECT only. Bill must belong to org_code."""
    pri = Q("SELECT TOP 1 BILLNO, BILLDATE, Name, TOTALCHARGES FROM trnINVLABPRI WHERE BILLNO=? AND ORGANISATIONCODE=?", (bill_no, org_code))
    if not pri: return None
    r = pri[0]
    data = {"bill_no": r[0], "date": str(r[1])[:10] if r[1] else "-", "name": r[2], "age": None, "gender": None, "doctor": None, "results": []}
    try:
        cols = {str(c[0]).upper() for c in Q("SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME='trnINVLABPRI'")}
    except Exception:
        cols = {"AGE", "SEX", "GENDER", "REFDOCTORNAME"}
    def pick(*names, like=()):
        for n in names:
            if n in cols: return n
        for c in sorted(cols):
            if any(k in c for k in like) and "CODE" not in c and "ID" not in c: return c
    want = {"age": pick("AGE", like=("AGE",)), "gender": pick("SEX", "GENDER", "PATIENTSEX", like=("SEX", "GENDER")),
            "doctor": pick("REFDOCTORNAME", "REFERREDBY", "DOCTORNAME", "REFDOCTOR", "DRNAME", like=("REFDOC", "REFERRED", "DOCTOR", "DRNAME"))}
    for key, col in want.items():
        if not col: continue
        try:
            x = Q("SELECT TOP 1 [%s] FROM trnINVLABPRI WHERE BILLNO=? AND ORGANISATIONCODE=?" % col, (bill_no, org_code))
            if x and x[0][0] not in (None, ""):
                v = str(x[0][0]).strip()
                data[key] = {"M": "Male", "F": "Female"}.get(v.upper(), v)
        except Exception:
            pass
    if not data["doctor"]:
        for ccol in ("REFDOCTCODE", "RefDocID"):
            if ccol.upper() not in cols: continue
            try:
                cv = Q("SELECT TOP 1 [%s] FROM trnINVLABPRI WHERE BILLNO=? AND ORGANISATIONCODE=?" % ccol, (bill_no, org_code))
                code = str(cv[0][0]).strip() if cv and cv[0][0] not in (None, "") else ""
            except Exception:
                code = ""
            if not code: continue
            for tbl in ("mstRefDoctor", "mstRefDoctorNew", "mstDoctor"):
                try:
                    d = Q("SELECT TOP 1 DOCNAME FROM %s WHERE CAST(DOCID AS VARCHAR(50))=?" % tbl, (code,))
                    if d and str(d[0][0] or "").strip():
                        data["doctor"] = str(d[0][0]).strip(); break
                except Exception:
                    pass
            if data["doctor"]: break
    rows = Q("SELECT A.INVCODE, B.PARAMNAME, A.PARAMHEADNAME, A.PVALUE, C.UNITDESC, A.MINVALUE, A.MAXVALUE, S.STATUS, I.INVNAME "
             "FROM trnParamResult A LEFT JOIN trnParameter B ON A.PARAMID=B.PARAMID LEFT JOIN mstUNITS C ON A.UNITID=C.UNITID "
             "LEFT JOIN trnInvStatus S ON S.BILLNO=A.BILLNO AND S.TCODE=A.INVCODE "
             "LEFT JOIN mstInvestigations I ON I.INVCODE COLLATE DATABASE_DEFAULT = A.INVCODE COLLATE DATABASE_DEFAULT "
             "WHERE A.BILLNO=? AND A.PVALUE IS NOT NULL AND A.PVALUE<>'' ORDER BY A.HEADERID, A.mstPTID", (bill_no,))
    for x in rows:
        if str(x[7] or "").strip().lower() != "authenticated": continue
        lo, hi, v = _num(x[5]), _num(x[6]), _num(x[3])
        flag = ""
        has_rng = v is not None and lo is not None and hi is not None and bool(lo or hi)
        if v is not None and lo is not None and hi is not None and (lo or hi):
            flag = "LOW" if v < lo else ("HIGH" if v > hi else "")
        rng = ("%s - %s" % (x[5], x[6])) if (lo is not None and hi is not None and (lo or hi)) else ""
        data["results"].append({"panel": _clean(x[8]) or _clean(x[2]) or "Other", "test": _clean(x[1]) or x[0], "value": x[3], "unit": _clean(x[4]), "range": rng, "flag": flag, "has_rng": has_rng})
    return data

def demo_data():
    R = lambda p, t, v, u, rg, f="": {"panel": p, "test": t, "value": v, "unit": u, "range": rg, "flag": f}
    return {"bill_no": "DEMO-0001", "date": datetime.now().strftime("%Y-%m-%d"), "name": "Demo Patient", "age": "42", "gender": "Male", "doctor": "Dr. Sample",
            "results": [R("Complete Blood Count", "Haemoglobin", "11.2", "g/dL", "13 - 17", "LOW"), R("Complete Blood Count", "WBC Count", "7800", "/cmm", "4000 - 11000"),
                        R("Complete Blood Count", "Platelets", "2.4", "lakh/cmm", "1.5 - 4.1"), R("Lipid Profile", "Total Cholesterol", "238", "mg/dL", "0 - 200", "HIGH"),
                        R("Lipid Profile", "HDL", "46", "mg/dL", "40 - 60"), R("Thyroid", "TSH", "2.9", "uIU/mL", "0.4 - 4.2")]}

def _styles(brand):
    ink, mute = colors.HexColor("#1F2937"), colors.HexColor("#6B7280")
    return {"h": ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=11, textColor=brand, spaceBefore=8, spaceAfter=4),
            "b": ParagraphStyle("b", fontName="Helvetica", fontSize=9, textColor=ink, leading=12),
            "m": ParagraphStyle("m", fontName="Helvetica", fontSize=8, textColor=mute, leading=10),
            "ink": ink, "mute": mute}

@section("patient")
def _patient(ctx):
    d, st = ctx["data"], ctx["st"]
    items = [("Name", d["name"]), ("Age / Sex", " / ".join(str(x) for x in (d["age"], d["gender"]) if x) or "-"),
             ("Bill no.", d["bill_no"]), ("Date", d["date"]), ("Referred by", d["doctor"] or "-"), ("Organisation", ctx["org_name"] or ctx["org"])]
    cells = [[Paragraph("<font color='#6B7280' size=7>%s</font><br/><b>%s</b>" % (_t(k), _t(v)), st["b"]) for k, v in items[i:i+3]] for i in (0, 3)]
    t = Table(cells, colWidths=[60*mm]*3)
    t.setStyle(TableStyle([("BOX", (0,0), (-1,-1), .5, colors.HexColor("#E5E7EB")), ("INNERGRID", (0,0), (-1,-1), .25, colors.HexColor("#E5E7EB")),
                           ("BACKGROUND", (0,0), (-1,-1), colors.HexColor("#F8FAFC")), ("TOPPADDING", (0,0), (-1,-1), 5), ("BOTTOMPADDING", (0,0), (-1,-1), 5)]))
    return [t]

@section("summary")
def _summary(ctx):
    res, st, brand = ctx["data"]["results"], ctx["st"], ctx["brand"]
    n, lo, hi = len(res), sum(1 for r in res if r["flag"] == "LOW"), sum(1 for r in res if r["flag"] == "HIGH")
    nr = sum(1 for r in res if not r.get("has_rng", bool(r.get("range"))))
    cards = [(str(n), "Parameters"), (str(n - lo - hi - nr), "Within range"), (str(lo), "Low"), (str(hi), "High"), (str(nr), "No range")]
    cols = [brand, colors.HexColor("#15803D"), colors.HexColor("#B45309"), colors.HexColor("#B91C1C"), colors.HexColor("#6B7280")]
    cells = [[Paragraph("<font size=16 color='%s'><b>%s</b></font><br/><font size=7 color='#6B7280'>%s</font>" % (c.hexval().replace("0x", "#"), v, l), st["b"]) for (v, l), c in zip(cards, cols)]]
    t = Table(cells, colWidths=[36*mm]*5)
    t.setStyle(TableStyle([("BOX", (0,0), (-1,-1), .5, colors.HexColor("#E5E7EB")), ("INNERGRID", (0,0), (-1,-1), .25, colors.HexColor("#E5E7EB")), ("TOPPADDING", (0,0), (-1,-1), 7), ("BOTTOMPADDING", (0,0), (-1,-1), 7)]))
    return [t]

@section("results")
def _results(ctx):
    cfg, st, brand, res = ctx["cfg"], ctx["st"], ctx["brand"], ctx["data"]["results"]
    if not res: return [Paragraph("No authenticated results are available for this bill yet.", st["b"])]
    head = ["Test", "Result", "Unit"] + (["Reference"] if cfg["show_reference_range"] else [])
    widths = [70*mm, 30*mm, 28*mm, 42*mm] if cfg["show_reference_range"] else [100*mm, 40*mm, 40*mm]
    out, groups = [], {}
    for r in res: groups.setdefault(r["panel"] if cfg["group_by_panel"] else "", []).append(r)
    for panel, rows in groups.items():
        data, sty = [head], [("BACKGROUND", (0,0), (-1,0), brand), ("TEXTCOLOR", (0,0), (-1,0), colors.white), ("FONT", (0,0), (-1,0), "Helvetica-Bold", 8),
                             ("FONT", (0,1), (-1,-1), "Helvetica", 8.5), ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F8FAFC")]),
                             ("LINEBELOW", (0,0), (-1,-1), .25, colors.HexColor("#E5E7EB")), ("TOPPADDING", (0,0), (-1,-1), 3), ("BOTTOMPADDING", (0,0), (-1,-1), 3)]
        for i, r in enumerate(rows, 1):
            row = [_t(r["test"], 45), _t(r["value"], 20) + ((" " + r["flag"]) if cfg["flag_abnormal"] and r["flag"] else ""), _t(r["unit"], 18)]
            if cfg["show_reference_range"]: row.append(_t(r["range"], 25))
            data.append(row)
            if cfg["flag_abnormal"] and r["flag"]:
                sty += [("TEXTCOLOR", (1,i), (1,i), colors.HexColor("#B91C1C" if r["flag"] == "HIGH" else "#B45309")), ("FONT", (1,i), (1,i), "Helvetica-Bold", 8.5)]
        t = Table(data, colWidths=widths, repeatRows=1); t.setStyle(TableStyle(sty))
        out.append(Paragraph("<b>%s</b>" % _t(panel, 70), st["b"])); out.append(Spacer(1, 2)); out.append(t); out.append(Spacer(1, 6))
    return out

@section("notes")
def _notes(ctx):
    return [Paragraph(_t(ctx["cfg"].get("notes_text"), 600), ctx["st"]["b"])] if ctx["cfg"].get("notes_text") else []

def build_pdf(data, org, org_name, cfg, brand_name="Laboratory"):
    try: brand = colors.HexColor(cfg["brand_color"])
    except Exception: brand = colors.HexColor("#0F766E")
    st = _styles(brand)
    ctx = {"data": data, "cfg": cfg, "st": st, "brand": brand, "org": org, "org_name": org_name}
    story = []
    for sid in cfg["sections"]:
        fn = SECTIONS.get(sid)
        if not fn: continue
        body = fn(ctx)
        if body:
            story += [Paragraph(_t(cfg["titles"].get(sid, sid.title()), 60), st["h"])] + body
    def page(c, doc):
        w, h = A4
        c.saveState(); c.setFillColor(brand); c.rect(0, h - 22*mm, w, 22*mm, stroke=0, fill=1)
        c.setFillColor(colors.white); c.setFont("Helvetica-Bold", 15); c.drawString(15*mm, h - 12*mm, _t(brand_name, 50))
        c.setFont("Helvetica", 9); c.drawString(15*mm, h - 18*mm, _t(cfg["title"], 40))
        c.drawRightString(w - 15*mm, h - 12*mm, datetime.now().strftime("%d %b %Y %H:%M"))
        c.setFillColor(colors.HexColor("#6B7280")); c.setFont("Helvetica", 7)
        c.drawString(15*mm, 9*mm, _t(cfg["footer_text"], 120)); c.drawRightString(w - 15*mm, 9*mm, "Page %d" % doc.page); c.restoreState()
    buf = io.BytesIO()
    doc = BaseDocTemplate(buf, pagesize=A4, leftMargin=15*mm, rightMargin=15*mm, topMargin=28*mm, bottomMargin=16*mm)
    doc.addPageTemplates([PageTemplate(id="p", frames=[Frame(15*mm, 16*mm, A4[0]-30*mm, A4[1]-44*mm, id="f")], onPage=page)])
    doc.build(story)
    return buf.getvalue()
