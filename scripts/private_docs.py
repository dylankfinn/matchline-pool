"""Keep private paperwork out of the public pool.

Makers sometimes leave customer paperwork in their public media folders
(FAMCO had a customer's "your order has been received" email and two
purchase orders at cdn.famcomfg.com). The pool is public and only holds
product literature, so fetch.py skips these before downloading and again
after reading the first pages, and pool.py refuses to publish them.

private_reason(name, text) checks a file name and its link text.
private_content(path) checks the first pages of a downloaded PDF (needs
pdftotext; without it only names are checked).
Both return a short reason, or "" when the document looks fine.

Self-check: python3 scripts/private_docs.py
"""
import os, re, shutil, subprocess

# File names and link texts. Kept narrow so product literature is not lost:
# "Order Cancellation and Return Policy", "PO_2022_X_GRILLE" (TROX product
# overview), "160.69-PW9" (YORK wiring) and "Packing List" (install parts
# lists) all pass.
NAME_RULES = [
    ("email printout", r"\b(gmail|yahoo\s*mail|hotmail)\b|\boutlook\s*(mail|message)\b|^(re|fw|fwd)\s*[:_-]\s"),
    ("order confirmation", r"\byour\s+(\w+\s+){0,3}order\s+(has|was|is)\b|\border\s*(confirmation|acknowledge?ment|received)\b"),
    ("purchase order", r"(?:^|[^a-z])po\s*#?\s*(?!(?:19|20)\d\d\b)\d{4,}|purchase\s*order\s*(no\.?|number|#)?\s*\d"),
    ("sales order", r"\bsales\s*order\s*(no\.?|number|#)?\s*\d"),
    ("invoice", r"\binvoice\b"),
    ("quote", r"\bquot(e|ation)\s*(no\.?|number|#)\s*\d|\bquot(e|ation)\s*#?\s*\d{4,}"),
    ("receipt", r"\breceipt\b|\bremittance\b|\bstatement\s+of\s+account\b"),
    ("payment form", r"\bcredit\s*card\b|\bach\s+(form|authori[sz]ation)\b"),
    ("tax form", r"(?<![\d.]\s)(?<![\w.])w\s?9\b|\btaxpayer\s+identification\b"),
]
_NAME = [(why, re.compile(p, re.I)) for why, p in NAME_RULES]

# First-page text of a downloaded PDF.
CONTENT_RULES = [
    ("email printout", r"^\s*gmail\s*[-\u2013]|^\s*from:.*\n\s*(sent|date):.*\n\s*to:"),
    ("tax form", r"request\s+for\s+taxpayer\s+identification"),
    ("payment form", r"credit\s+card\s+(number|authori[sz]ation)"),
    # A filled-in submittal transmittal (dated, for a named project or job):
    # one contractor's job paperwork, e.g. archive.org copies of old submittals.
    ("job transmittal", r"\btransmittal\b[\s\S]{0,3000}\bdate\s*:\s*\d{1,2}/\d{1,2}/\d{2,4}[\s\S]{0,3000}\b(project|job)\s*:\s*\S"),
    ("job transmittal", r"\btransmittal\b[\s\S]{0,3000}\b(project|job)\s*:\s*\S[\s\S]{0,3000}\bdate\s*:\s*\d{1,2}/\d{1,2}/\d{2,4}"),
    ("order paperwork", r"\b(purchase\s+order|sales\s+order|invoice|order\s+acknowledge?ment|packing\s+slip)\b[\s\S]{0,4000}\bship\s*to\b"),
    ("order paperwork", r"\bship\s*to\b[\s\S]{0,4000}\b(purchase\s+order|sales\s+order|invoice|order\s+acknowledge?ment|packing\s+slip)\b"),
]
_CONTENT = [(why, re.compile(p, re.I | re.M)) for why, p in CONTENT_RULES]


# Files found by hand whose names give nothing away: (release tag, asset name)
# and their source URLs, so fetch.py never downloads them again and purge
# deletes them.
BLOCKED = {
    # Compu-Aire: a 2012 contractor submittal transmittal for a named job.
    ("pool-compu-aire", "Specs__749691.pdf"),
    ("pool-compu-aire", "Specs__7444532.pdf"),
}
BLOCKED_URLS = {
    "https://archive.org/download/manualzz-id-749691/749691.pdf",
    "https://archive.org/download/manualzilla-id-7444532/7444532.pdf",
}


def blocked(tag="", asset="", url=""):
    base = re.sub(r"--\d+$", "", tag or "")
    return (base, asset) in BLOCKED or (url or "") in BLOCKED_URLS


def private_reason(name, text=""):
    s = re.sub(r"[_+-]+|%20", " ", f"{os.path.basename(name or '')} | {text or ''}")
    s = re.sub(r"\.(pdf|docx?|xlsx?|xlsm)\b", " ", s, flags=re.I)
    for why, rx in _NAME:
        if rx.search(s):
            return why
    return ""


def private_content(path, pages=2):
    if not path.lower().endswith(".pdf") or not shutil.which("pdftotext"):
        return ""
    try:
        r = subprocess.run(["pdftotext", "-l", str(pages), path, "-"],
                           capture_output=True, text=True, timeout=30)
    except Exception:
        return ""
    t = r.stdout or ""
    if not t.strip():
        return ""
    for why, rx in _CONTENT:
        if rx.search(t):
            return why
    return ""


if __name__ == "__main__":
    bad = [
        "Gmail-Your-FAMCO-order-has-been-received.pdf",
        "Famco-po154036-1.pdf",
        "Famco-po154036.pdf",
        "W-9.pdf",
        "Pate-Credit-Card-Form.pdf",
        "Invoice_88321.pdf",
        "Quote #12345 for job.pdf",
        "Purchase Order 4471.pdf",
        # A manual printed for one order may carry that job's details.
        "VACUUM-IOM-Manual_PO29904.pdf",
        "Order Confirmation 2231.pdf",
    ]
    good = [
        "Order-Cancellation-and-Return-Policy-v2.docx.pdf",
        "PO_2022_02_X_GRILLE_modular_DE_en_web.pdf",
        "160.69-PW9.pdf",
        "201.18-W9.pdf",
        "727-AirBrace_PackingList_10-15__1_.pdf",
        "TERMS-AND-CONDITIONS-subcontract-May-15-2018-FW-reviewed.pdf",
        "Bacharach_MGS-250_Datasheet.pdf",
        "CBAS-Email-Alarm-Editor.pdf",
        "Request a Quote.pdf",
        "How to order.pdf",
    ]
    fails = [n for n in bad if not private_reason(n)] + [n for n in good if private_reason(n)]
    for n in fails:
        print("WRONG:", n, repr(private_reason(n)))
    print("ok" if not fails else f"{len(fails)} wrong")
    raise SystemExit(1 if fails else 0)
