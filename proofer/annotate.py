"""Annotated PDF: the sample file itself, with every finding drawn on it as a real PDF comment.

Opens in Acrobat / Preview / any PDF viewer: a numbered box per finding in its severity colour, the message and
the reason in the comment pop-up, and a summary page at the front (verdict, counts, coverage, reviewer decisions,
file hashes). The original page content is untouched; only annotations and the summary page are added.
"""
from __future__ import annotations

import io
from datetime import datetime

import numpy as np
import pikepdf
from pikepdf import Array, Dictionary, Name, String

from .pdf import Document

COL = {"critical": (0.9, 0.16, 0.11), "major": (0.88, 0.48, 0.0), "minor": (0.72, 0.53, 0.04), "info": (0.48, 0.48, 0.53), "mark": (0.48, 0.36, 0.96)}


def _inv_map(H, r):
    if H is None or not r:
        return r
    Hi = np.linalg.inv(np.array(H, dtype=float))
    xs, ys = [], []
    for x, y in ((r[0], r[1]), (r[2], r[1]), (r[2], r[3]), (r[0], r[3])):
        v = Hi @ np.array([x, y, 1.0])
        xs.append(v[0] / v[2]); ys.append(v[1] / v[2])
    return [min(xs), min(ys), max(xs), max(ys)]


def _c(rgb) -> str:
    return " ".join(f"{v:.3f}" for v in rgb)


def _user_rect(page, r) -> list[float]:
    """A box in the displayed page frame as a PDF /Rect in user space."""
    pts = [page.to_user(x, y) for x, y in ((r[0], r[1]), (r[2], r[1]), (r[2], r[3]), (r[0], r[3]))]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return [min(xs), min(ys), max(xs), max(ys)]


def _appearance(pdf, rect, ops: str, resources=None):
    w, h = rect[2] - rect[0], rect[3] - rect[1]
    ap = pikepdf.Stream(pdf, ops.encode("latin-1"))
    ap.Type, ap.Subtype = Name("/XObject"), Name("/Form")
    ap.BBox = Array([0, 0, w, h])
    if resources is not None:
        ap.Resources = resources
    return pdf.make_indirect(ap)


def _box_annot(pdf, rect, title, content):
    w, h, bw = rect[2] - rect[0], rect[3] - rect[1], 1.4
    gs = Dictionary(GS0=Dictionary(Type=Name("/ExtGState"), CA=0.9, ca=0.9))
    ap = _appearance(pdf, rect, f"/GS0 gs {bw} w {_c(COL['mark'])} RG {bw / 2:.2f} {bw / 2:.2f} {w - bw:.2f} {h - bw:.2f} re S",
                     Dictionary(ExtGState=gs))
    return pdf.make_indirect(Dictionary(
        Type=Name("/Annot"), Subtype=Name("/Square"), Rect=Array(rect), C=Array(list(COL["mark"])), CA=0.9,
        BS=Dictionary(W=bw), F=4, T=String(title), Contents=String(content), M=String(_pdf_date()),
        AP=Dictionary(N=ap)))


def _label_annot(pdf, rect, text, content):
    w, h = rect[2] - rect[0], rect[3] - rect[1]
    size = 6.5
    tw = 0.556 * size * len(text)  # Helvetica digits are 0.556 em wide
    font = Dictionary(Helv=Dictionary(Type=Name("/Font"), Subtype=Name("/Type1"), BaseFont=Name("/Helvetica"),
                                      Encoding=Name("/WinAnsiEncoding")))
    ops = (f"{_c(COL['mark'])} rg 0 0 {w:.2f} {h:.2f} re f BT /Helv {size} Tf 1 1 1 rg "
           f"{max(0.5, (w - tw) / 2):.2f} {max(0.5, (h - size * 0.72) / 2):.2f} Td ({text}) Tj ET")
    ap = _appearance(pdf, rect, ops, Dictionary(Font=font))
    return pdf.make_indirect(Dictionary(
        Type=Name("/Annot"), Subtype=Name("/FreeText"), Rect=Array(rect), F=4, Contents=String(content[1]),
        T=String(content[0]), DA=String(f"/Helv {size} Tf 1 1 1 rg"), Q=1,
        C=Array(list(COL["mark"])), BS=Dictionary(W=0), M=String(_pdf_date()), AP=Dictionary(N=ap)))


def _pdf_date() -> str:
    return datetime.now().strftime("D:%Y%m%d%H%M%S")


def _summary_page(payload: dict, reviews: dict) -> bytes:
    """The summary page (A4) as a one-page PDF, drawn with ReportLab."""
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    cv = canvas.Canvas(buf, pagesize=(595, 842))
    c, y = payload["counts"], 60
    so = payload.get("signoff")
    fonts = {"helv": "Helvetica", "hebo": "Helvetica-Bold"}

    def line(txt, size=10, font="helv", color=(0, 0, 0), gap=6):
        nonlocal y
        txt = txt.replace("→", "->").replace("²", "2").replace("≥", ">=").replace("≤", "<=")  # base-14 fonts lack these
        fn = fonts[font]
        rows = [r for para in txt.split("\n") for r in (simpleSplit(para, fn, size, 495) or [""])]
        lh = size * 1.16
        rows = rows[:max(1, int(400 // lh))]
        cv.setFont(fn, size)
        cv.setFillColorRGB(*color)
        for i, row in enumerate(rows):
            cv.drawString(50, 842 - (y + size * 0.93 + i * lh), row)
        y += min(len(rows) * lh, 400) + gap

    def clip(txt, n):
        # cut long messages at a word boundary and say so, never mid-word ("by eye o")
        return txt if len(txt) <= n else txt[:n].rsplit(" ", 1)[0].rstrip(" ,;:-") + " ..."

    line("Proof report", 20, "hebo", gap=2)
    line(f"Sample: {payload['names']['sample']}    Reference: {payload['names']['ref']}"
         + (f"    Approved text: {payload['names'].get('deck')}" if payload["names"].get("deck") else ""), 8.5, color=(0.35, 0.35, 0.4))
    line(f"Verdict: {payload['verdict']}    {c['critical'] + c['major'] + c['minor']} findings", 12, "hebo",
         COL["critical"] if payload["verdict"] == "FAIL" else COL["major"] if payload["verdict"] == "REVIEW" else (0.05, 0.55, 0.35))
    if so:
        line(f"Sign-off: {so['outcome'].upper()} by {so['reviewer']} on {so['ts']}" + (f" - {so['note']}" if so.get("note") else ""), 10, "hebo")
    line("Findings (boxes on the following pages; open a box to read the full comment):", 9, "hebo")
    for f in payload["findings"]:
        if f["severity"] == "info" and f["kind"] != "variable_data":
            continue
        rv = reviews.get(str(f["id"]), {}).get("decision", "")
        line(f"#{f['id']}  {f['severity'].upper():8}  p{f['page'] + 1}  {clip(f['message'], 170)}" + (f"  [{rv}]" if rv and rv != "pending" else ""), 7.5, gap=2)
        if y > 780:
            break
    for a in payload.get("attention", [])[:6]:
        line("Worth a look: " + clip(a["message"], 200), 7.5, color=(0.5, 0.35, 0.0), gap=2)
    sh = (payload.get("meta") or {}).get("sha256", {})
    line("", 4)
    line(f"Engine v{payload['engine']['version']} · {payload['engine'].get('profile', 'Standard')} profile · {payload['engine']['dpi']} dpi · "
         f"generated {datetime.now().strftime('%Y-%m-%d %H:%M')}\nSHA-256 reference {sh.get('ref', 'n/a')}\nSHA-256 sample {sh.get('sample', 'n/a')}",
         6.5, color=(0.45, 0.45, 0.5))
    cv.showPage()
    cv.save()
    return buf.getvalue()


def build(sample_pdf: str, payload: dict) -> bytes:
    doc = Document.open(sample_pdf)
    pdf = pikepdf.open(io.BytesIO(doc.data))
    pages = {pg["index"]: pg for pg in payload["pages"]}
    reviews = payload.get("reviews") or {}
    for f in payload["findings"]:
        if f["severity"] == "info" and f["kind"] != "variable_data":
            continue
        pg = pages.get(f["page"])
        if pg is None:
            continue
        spage = pg.get("sample_page", f["page"])
        if spage >= len(doc):
            continue
        box = f.get("bbox_b") or f.get("bbox_a")
        if not box:
            continue
        page = doc[spage]
        pw, ph = page.rect.width, page.rect.height
        rv = reviews.get(str(f["id"]), {})
        annots = pdf.pages[spage].obj.get("/Annots")
        if annots is None:
            pdf.pages[spage].obj.Annots = annots = Array()
        # the same edit repeated on the page is one finding with a box on every spot
        for box in [box] + list((f.get("detail") or {}).get("also_at") or []):
            # findings are reported in the reference's frame; a registered page is mapped back onto the sample's own
            b = _inv_map(pg.get("H"), box)
            r = [max(0.0, b[0] - 2), max(0.0, b[1] - 2), min(pw, b[2] + 2), min(ph, b[3] + 2)]
            if r[2] <= r[0] or r[3] <= r[1]:
                continue
            status = f" [{rv['decision']}{' by ' + rv['reviewer'] if rv.get('reviewer') else ''}]" if rv.get("decision", "pending") != "pending" else ""
            annots.append(_box_annot(pdf, _user_rect(page, r), f"#{f['id']} {f['severity'].upper()} {f['category']}/{f['kind']}{status}",
                                     f"{f['message']}\n\nWhy: {f.get('why', '')}" + (f"\n\nReviewer note: {rv['note']}" if rv.get("note") else "")))
            lab = [r[0], max(0.0, r[1] - 9), r[0] + 6 + 5 * len(str(f["id"])), max(9.0, r[1])]
            annots.append(_label_annot(pdf, _user_rect(page, lab), str(f["id"]), (f"#{f['id']}", f["message"])))
    summary = pikepdf.open(io.BytesIO(_summary_page(payload, reviews)))
    pdf.pages.insert(0, summary.pages[0])
    out = io.BytesIO()
    pdf.remove_unreferenced_resources()
    pdf.save(out, compress_streams=True)
    doc.close()
    return out.getvalue()
