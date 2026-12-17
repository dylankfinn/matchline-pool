"""Download public HVAC manufacturer literature (catalogs, submittals, IOMs).

Reads seeds.txt (manufacturer|page). For each page: collects PDF links (and
follows same-site links that look like literature listings, one level), then
downloads each PDF once, slowly, into out/<Manufacturer>/<Doc type>/<file>
with out/<Manufacturer>/_manifest.json = [{file, u, text}]. Writes
out/_report.csv with every URL's status. Public pages only, no logins.
"""
import csv, html, json, os, re, sys, threading, time, urllib.parse, urllib.request, urllib.robotparser, zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from private_docs import private_reason, private_content, blocked

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
OUT = "out"
PAUSE = float(os.environ.get("PAUSE", "2"))
LIMIT = int(os.environ.get("LIMIT", "400"))  # per manufacturer
ONLY = os.environ.get("ONLY", "").strip().lower()
# Stop starting new work after this many minutes, then publish what was found.
# A rerun picks up where this one stopped (documents already in the pool are
# skipped), so nothing is lost; it just keeps one run from burning hours of
# GitHub Actions minutes.
TIME_BUDGET_MIN = float(os.environ.get("TIME_BUDGET_MIN", "75"))
STARTED = time.monotonic()
GET_MAX_S = float(os.environ.get("GET_MAX_S", "240"))

def out_of_time():
    return (time.monotonic() - STARTED) / 60 >= TIME_BUDGET_MIN

def pooled_tags():
    """Tags of makers that already have documents in the pool (one cheap API call)."""
    try:
        import subprocess
        r = subprocess.run(["gh", "api", "--paginate", f"repos/{os.environ.get('GITHUB_REPOSITORY', 'dylankfinn/matchline-pool')}/releases?per_page=100",
                            "-q", ".[].tag_name"], capture_output=True, text=True)
        return set(r.stdout.split()) if r.returncode == 0 else set()
    except Exception:
        return set()

def pool_tag(maker):
    return "pool-" + (re.sub(r"[^a-z0-9]+", "-", maker.lower()).strip("-")[:60] or "maker")

TYPES = [
    ("Catalogs", r"technical manual|technical guide|engineering guide|engineering manual|product catalog|sell sheet|product sheet"),
    ("Submittals", r"submittal"),
    ("IOMs", r"\biom\b|install|operat|maint|manual|owner"),
    ("Specs", r"\bspec|guide ?spec|specification"),
    ("Warranty", r"warrant"),
    ("Wiring Diagrams", r"wiring"),
    ("Dimensional Drawings", r"dimension|drawing|\bcad\b|revit"),
    ("Performance Data", r"perform|rating|capacity|selection"),
    ("Catalogs", r"catalog|brochure|product data|literature|bulletin|price"),
]

def get(url, binary=False):
    url = quoted(url)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Referer": url})
    # Read in chunks with a hard limit per request: a site that trickles bytes
    # slowly once kept a run downloading past its job timeout, which kills the
    # job before the publish step and loses everything it downloaded.
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=60) as r:
        chunks = []
        while True:
            b = r.read(65536)
            if not b:
                break
            chunks.append(b)
            if time.monotonic() - t0 > GET_MAX_S:
                raise TimeoutError(f"download took over {GET_MAX_S} s")
        data = b"".join(chunks)
        return data if binary else data.decode("utf-8", "replace"), r.headers.get("Content-Type", "")

# href may be quoted or bare (some Mestek sites write href=https://... ).
LINK = re.compile(r'<a\b([^>]*?)href\s*=\s*(?:"([^"]+)"|\'([^\']+)\'|([^\s>]+))([^>]*)>(.*?)</a>', re.I | re.S)
LITTYPE = re.compile(r'data-mti-lit-type\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))', re.I)
RAW = re.compile(r'["\'](https?://[^"\']+?\.pdf(?:\?[^"\']*)?)["\']|["\'](/[^"\']+?\.pdf(?:\?[^"\']*)?)["\']', re.I)

def text_of(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()

def join(page_url, href):
    """urljoin that skips malformed hrefs (e.g. "Invalid IPv6 URL") instead of crashing the run."""
    try:
        u = urllib.parse.urljoin(page_url, href)
        urllib.parse.urlsplit(u)
        return u
    except ValueError:
        return None

def links(page_url, body):
    out = []
    for pre, h1, h2, h3, post, inner in LINK.findall(body):
        href = h1 or h2 or h3
        lt = LITTYPE.search(pre + " " + post)
        kind = next((g for g in lt.groups() if g), "") if lt else ""
        label = text_of(inner)
        u = join(page_url, html.unescape(href))
        if u:
            out.append((u, f"{label} [{kind}]" if kind else label))
    for a, b in RAW.findall(body):
        u = join(page_url, a or b)
        if u:
            out.append((u, ""))
    return out

def is_pdf(u):
    p = urllib.parse.urlparse(u)
    if p.path.lower().endswith(".pdf"):
        return True
    q = urllib.parse.parse_qs(p.query)
    return any(v.lower().endswith(".pdf") for v in q.get("filename", []) + q.get("file", []))

DOC_EXT = (".pdf", ".docx", ".doc", ".xlsx", ".xlsm")

# Download handlers with a numeric id and no file extension, e.g. Nortek Air's
# public literature links https://www.nortekrep.com/Document/Download/1125 and
# Laars' https://www.laars.com/document-library/file/5094-38 and Marvair's
# https://marvair.com/doc/40/<title>, and Kentico CMS attachments
# (/getattachment/<guid>/attachment.aspx, /getattachment/.../X.pdf.aspx), and Sitecore media
# links (content.chromalox.com/-/media/.../<name>.ashx). Whatever is not
# a PDF is still rejected when downloaded.
ID_DOWNLOAD = re.compile(r"/(documents?/download|document-library/file)/\d+(-\d+)?/?$|^/doc/\d+/[^/]+$|/getattachment/.+\.aspx$|/-/media/.+\.ashx$", re.I)

def is_doc(u):
    p = urllib.parse.urlparse(u)
    if p.path.lower().endswith(DOC_EXT) or ID_DOWNLOAD.search(p.path):
        return True
    # Digital asset centers that serve files by numeric id, e.g. Camfil's
    # product sheets https://damcenter.camfil.com/media/1121?timestamp=...
    if p.netloc.lower().startswith("damcenter.") and re.match(r"^/media/\d+/?$", p.path):
        return True
    # WordPress Download Manager: /download/<slug>/?wpdmdl=<id> serves the file
    # (a /download/<slug>/ page alone is HTML; non-PDFs are rejected on download).
    if "wpdmdl" in urllib.parse.parse_qs(p.query):
        return True
    return is_pdf(u)

def file_name(u):
    p = urllib.parse.urlparse(u)
    q = urllib.parse.parse_qs(p.query)
    for v in q.get("filename", []) + q.get("file", []):
        return os.path.basename(v)
    return urllib.parse.unquote(os.path.basename(p.path))

def quoted(u):
    p = urllib.parse.urlsplit(u)
    query = urllib.parse.quote(urllib.parse.unquote(p.query), safe="=&")
    return urllib.parse.urlunsplit((p.scheme, p.netloc, urllib.parse.quote(urllib.parse.unquote(p.path)), query, ""))

def doc_type(name, text):
    s = f"{name} {text}".lower()
    for folder, pat in TYPES:
        if re.search(pat, s):
            return folder
    return "Other"

def safe(s):
    s = re.sub(r"[^\w.\- ]+", "_", s).strip(" ._")
    return s[:120] or "file"

# Makers are handled one at a time per worker (crawl its pages, then download
# its documents) and WORKERS makers run side by side, so a run finishes whole
# makers steadily instead of crawling every seed first and running out of time
# before any download. Each maker's own site still gets one request every PAUSE
# seconds.
WORKERS = int(os.environ.get("WORKERS", "6"))
DEPTH = int(os.environ.get("DEPTH", "2"))
PAGES = int(os.environ.get("PAGES", "120"))
FOLLOW = re.compile(r"literat|download|resource|document|submittal|catalog|brochure|product|spec|manual|iom|install|technical|library|series|model", re.I)
SKIP = re.compile(r"\.(jpg|jpeg|png|gif|svg|webp|zip|dwg|rvt|rfa|mp4|mov|xml|css|js)(\?|$)|/(cart|login|account|signin|register|search|news|blog|careers|contact|privacy|terms)\b|mailto:|tel:|#", re.I)
_robots = {}
_robots_lock = threading.Lock()

def allowed(u):
    host = urllib.parse.urlparse(u).scheme + "://" + urllib.parse.urlparse(u).netloc
    with _robots_lock:
        rp = _robots.get(host)
    if rp is None:
        rp = urllib.robotparser.RobotFileParser()
        try:
            body, _ = get(host + "/robots.txt")
            rp.parse(body.splitlines())
        except Exception:
            rp.parse([])
        with _robots_lock:
            _robots[host] = rp
    return rp.can_fetch(UA, u)

# Fluid Topics document portals (e.g. docs.johnsoncontrols.com/<portal>/api/khub/documents)
# publish a public JSON list of every document. A seed pointing at that list adds each
# English (or unmarked) PDF's /content link, named after its file name.
KHUB_LIST = re.compile(r"/api/khub/documents/?$")

# A public WordPress media list (e.g. a rep's site:
# https://<site>/wp-json/wp/v2/media?search=<maker>&mime_type=application/pdf&per_page=100)
# is JSON, not HTML: add every PDF in it (source_url) with its title.
WP_MEDIA = re.compile(r"/wp-json/wp/v2/media/?$")

def wp_media(body, found):
    try:
        items = json.loads(body)
    except ValueError:
        return 0
    n = 0
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        u = str(it.get("source_url") or "")
        if not u.startswith("http") or not urllib.parse.urlparse(u).path.lower().endswith(".pdf"):
            continue
        t = it.get("title")
        t = t.get("rendered", "") if isinstance(t, dict) else str(t or "")
        found.setdefault(u, html.unescape(re.sub(r"<[^>]+>", "", t)).strip())
        n += 1
    return n

# Internet Archive search (https://archive.org/services/search/v1/scrape?q=<query>
# &fields=identifier,title&count=1000) is JSON: add each item from the manual-site
# mirrors (manualzilla / manualzz / manualsbase / manualsonline), whose PDF is
# https://archive.org/download/<identifier>/<id part>.pdf, with its title.
IA_SCRAPE = re.compile(r"/services/search/v1/scrape/?$")
IA_ITEM = re.compile(r"^(manualzilla-id-|manualzz-id-|manualsbase-id-|manualsonline-id-)([\w-]+)$")
IA_NOT_HVAC = re.compile(r"\b(dvd|telephone|phone|camera|tv|television|oven|refrigerator|freezer|washer|dryer|dishwasher|microwave|cooktop|range hood|eddy current|bottle opener|audio|speaker)\b", re.I)

def ia_scrape(body, found):
    try:
        data = json.loads(body)
    except ValueError:
        return 0
    n = 0
    for it in (data.get("items") if isinstance(data, dict) else None) or []:
        if not isinstance(it, dict):
            continue
        m = IA_ITEM.match(str(it.get("identifier") or ""))
        t = str(it.get("title") or "").strip()
        if not m or IA_NOT_HVAC.search(t):
            continue
        ident = m.group(0)
        u = f"https://archive.org/download/{ident}/{m.group(2)}.pdf"
        found.setdefault(u, (t + " (archive copy)").strip())
        n += 1
    return n

def khub_documents(list_url, body, found):
    try:
        recs = json.loads(body)
    except ValueError:
        return 0
    if isinstance(recs, dict):
        recs = recs.get("results") or recs.get("documents") or []
    base = list_url.split("/api/khub/")[0]
    n = 0
    for d in recs if isinstance(recs, list) else []:
        if not isinstance(d, dict) or "pdf" not in str(d.get("mimeType", "")).lower():
            continue
        langs = [str(v) for m in d.get("metadata") or [] if isinstance(m, dict)
                 and str(m.get("key", "")).lower() in ("ft:locale", "ft:lang", "language", "lang", "locale")
                 for v in (m.get("values") or [])]
        if langs and not any(v.lower().startswith("en") for v in langs):
            continue
        doc_id = d.get("id")
        if not doc_id:
            continue
        u = f"{base}/api/khub/documents/{doc_id}/content"
        fn = d.get("filename") or ""
        if fn:
            u += "?filename=" + urllib.parse.quote(fn if fn.lower().endswith(".pdf") else fn + ".pdf")
        found.setdefault(u, d.get("title") or fn)
        n += 1
    return n

def crawl(maker, page, found, report):
    """From a seed page, follow same-site links that look like literature /
    product / download pages, breadth first, up to DEPTH levels and PAGES
    pages. Honors robots.txt. Adds document links to found."""
    host = urllib.parse.urlparse(page).netloc.replace("www.", "")
    pages, seen, count = [page], set(), 0
    for depth in range(DEPTH + 1):
        nxt = []
        for p in pages:
            if p in seen or count >= PAGES or out_of_time():
                continue
            seen.add(p)
            if not allowed(p):
                report.append([maker, p, "page", "robots.txt disallows", 0])
                continue
            count += 1
            try:
                body, ctype = get(p)
                if KHUB_LIST.search(urllib.parse.urlparse(p).path):
                    n = khub_documents(p, body, found)
                    report.append([maker, p, "page", f"ok (document list, {n} PDFs)", len(body)])
                    continue
                if IA_SCRAPE.search(urllib.parse.urlparse(p).path):
                    n = ia_scrape(body, found)
                    report.append([maker, p, "page", f"ok (archive search, {n} PDFs)", len(body)])
                    continue
                if WP_MEDIA.search(urllib.parse.urlparse(p).path):
                    n = wp_media(body, found)
                    report.append([maker, p, "page", f"ok (media list, {n} PDFs)", len(body)])
                    continue
                if "html" not in ctype.lower():
                    continue
                report.append([maker, p, "page", "ok", len(body)])
            except Exception as e:
                report.append([maker, p, "page", f"error {e}", 0])
                continue
            os.makedirs(f"{OUT}/_pages", exist_ok=True)
            open(f"{OUT}/_pages/{safe(maker)}_{abs(hash(p)) % 10**8}.html", "w").write(body)
            for u, t in links(p, body):
                try:
                    if is_doc(u):
                        found.setdefault(u.split("#")[0], t)
                    elif depth < DEPTH and urllib.parse.urlparse(u).netloc.replace("www.", "") == host \
                            and not SKIP.search(u) and (FOLLOW.search(u) or FOLLOW.search(t)):
                        nxt.append(u.split("#")[0])
                except ValueError:
                    continue  # one bad link must not stop the whole run
            time.sleep(PAUSE)
        pages = list(dict.fromkeys(nxt))

def download(maker, urls, report):
    manifest, n = [], 0
    # Skip documents already kept in the pool (scripts/pool.py), so a rerun
    # only downloads what is new.
    known = set()
    if os.environ.get("SKIP_KNOWN") == "1":
        try:
            import subprocess
            r = subprocess.run([sys.executable, "scripts/pool.py", "known", safe(maker)], capture_output=True, text=True)
            known = set(r.stdout.split())
        except Exception:
            known = set()
    for u, t in urls.items():
        if n >= LIMIT:
            break
        if out_of_time():
            report.append([maker, u, "pdf", "not downloaded: time budget reached, rerun to continue", 0])
            continue
        if u in known:
            report.append([maker, u, "pdf", "ok (already in pool)", 0])
            continue
        name = safe(file_name(u) or "file.pdf")
        if not name.lower().endswith(DOC_EXT):
            base = name.rsplit(".", 1)[0] if "." in name else name
            # Handlers like files?p_Doc_Ref=X or showpin.do?pinCode=Y give
            # every document the same name; keep them apart with a short tag.
            # khub-style links (docs.johnsoncontrols.com/.../documents/<id>/content) all end in 'content'
            if urllib.parse.urlparse(u).query or base.lower() in ("content", "download", "file", "view", "document"):
                base += "_" + format(zlib.crc32(u.encode()), "08x")
            name = base + ".pdf"
        # Customer paperwork a maker left in its public media (order emails,
        # POs, invoices, quotes, tax or card forms) never goes in the pool.
        why = private_reason(name, t) or private_reason(file_name(u)) or ("flagged by hand" if blocked(url=u) else "")
        if why:
            report.append([maker, u, "pdf", f"skipped: private paperwork ({why})", 0])
            continue
        folder = doc_type(name, t)
        path = f"{OUT}/{safe(maker)}/{folder}/{name}"
        if os.path.exists(path):
            continue
        try:
            data, ctype = get(u, binary=True)
            if name.lower().endswith(".pdf") and not data.startswith(b"%PDF"):
                report.append([maker, u, "pdf", f"not a pdf ({ctype})", len(data)])
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "wb").write(data)
            why = private_content(path)
            if why:
                os.remove(path)
                report.append([maker, u, "pdf", f"skipped: private paperwork ({why})", len(data)])
                continue
            manifest.append({"file": f"{folder}/{name}", "u": u, "text": t})
            report.append([maker, u, "pdf", "ok", len(data)])
            n += 1
        except Exception as e:
            report.append([maker, u, "pdf", f"error {e}", 0])
        time.sleep(PAUSE)
    if manifest:
        json.dump(manifest, open(f"{OUT}/{safe(maker)}/_manifest.json", "w"), indent=1)
    return n

def do_maker(maker, pages, files, report):
    found = dict(files)
    for page in pages:
        if out_of_time():
            report.append([maker, page, "page", "not crawled: time budget reached, rerun to continue", 0])
            continue
        crawl(maker, page, found, report)
    n = download(maker, found, report) if found else 0
    print(f"{maker}: {n} downloaded, {len(found)} links", flush=True)

def main():
    seeds_file = os.environ.get("SEEDS", "seeds.txt")
    rows = [l.rstrip("\n").split("|") for l in open(seeds_file) if l.strip() and not l.startswith("#")]
    report = []
    # maker -> {"pages": [seed pages], "files": {url: title}}, in list order.
    work = {}
    # In a run over a whole list (no "only"), skip crawling makers that already
    # have documents in the pool unless REFRESH=1. Re-crawling them is where most
    # wasted minutes went. Run with only=<maker> (or refresh) to look for new ones.
    skip_pooled = set()
    if os.environ.get("SKIP_KNOWN") == "1" and not ONLY and os.environ.get("REFRESH") != "1":
        skip_pooled = pooled_tags()
    skipped_makers = set()
    for r in rows:
        if len(r) < 2:
            continue
        maker, url, title = r[0].strip(), r[1].strip(), (r[2].strip() if len(r) > 2 else "")
        if ONLY and ONLY not in maker.lower():
            continue
        direct = is_doc(url) or os.environ.get("DIRECT") == "1"
        if not direct and pool_tag(maker) in skip_pooled:
            if maker not in skipped_makers:
                report.append([maker, url, "page", "skipped (already in pool; run with only= or refresh to re-crawl)", 0])
                skipped_makers.add(maker)
            continue
        w = work.setdefault(maker, {"pages": [], "files": {}})
        if direct:
            w["files"].setdefault(url, title)
        else:
            w["pages"].append(url)
    os.makedirs(OUT, exist_ok=True)
    with ThreadPoolExecutor(max_workers=max(1, WORKERS)) as ex:
        futs = {ex.submit(do_maker, m, w["pages"], w["files"], report): m for m, w in work.items()}
        for f in as_completed(futs):
            try:
                f.result()
            except Exception as e:  # one maker's crash must not lose the others
                report.append([futs[f], "", "maker", f"error {type(e).__name__}: {str(e)[:200]}", 0])
                print(f"{futs[f]}: stopped ({type(e).__name__}: {str(e)[:200]})", flush=True)
    with open(f"{OUT}/_report.csv", "w", newline="") as f:
        csv.writer(f).writerows([["manufacturer", "url", "kind", "status", "bytes"]] + report)
    ok = sum(1 for r in report if r[2] == "pdf" and r[3] == "ok")
    print(f"pages {sum(1 for r in report if r[2]=='page')}, pdfs saved {ok}, problems {sum(1 for r in report if r[3]!='ok')}")

if __name__ == "__main__":
    # Never fail the run over one bad page or link: keep whatever was
    # downloaded so the publish step still saves it to the pool.
    try:
        main()
    except Exception as ex:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"::warning::fetch stopped early ({type(ex).__name__}: {str(ex)[:200]}); publishing what was downloaded")
