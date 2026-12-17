"""The document pool: every downloaded document kept permanently as
GitHub release assets in dylankfinn/matchline-pool (public: free Actions + storage), one release per manufacturer
(tag pool-<slug>), each with a _manifest.json asset:
  [{"file": "<Doc type>/<name>", "asset": "<asset name>", "u": "<source URL>",
    "text": "<title>", "bytes": n, "sha256": "...", "added": "YYYY-MM-DD"}]

  python scripts/pool.py publish out/      upload a fetch run's out/ (Actions)
  python scripts/pool.py known "<Maker>"   print source URLs already in the pool
  python scripts/pool.py list              one line per maker: files, doc types
  python scripts/pool.py get "<Maker>" DIR download a maker's documents into
                                           DIR/<Maker>/<Doc type>/<name>
  python scripts/pool.py purge [--dry-run] delete customer paperwork (order
                                           emails, POs, invoices; private_docs.py)
Needs the gh CLI signed in (GH_TOKEN in Actions).

Overflow parts: GitHub caps a release at 1,000 assets, so a maker with more
documents spills into extra releases pool-<slug>--2, pool-<slug>--3, ...
(same release name; each part has its own _manifest.json listing only the
documents stored in that part). publish opens the next part by itself; known,
list and get read every part and treat them as one set. "--" never appears
in a slug, so a part tag can't clash with another maker's tag.
"""
import shutil, datetime, hashlib, json, os, re, subprocess, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from private_docs import private_reason, private_content, blocked

RATE_RE = re.compile(r"rate limit|secondary rate|abuse detection", re.I)
WAITED = [0]  # seconds spent waiting for GitHub's rate limit this run
MAX_WAIT = int(os.environ.get("POOL_MAX_RATE_WAIT", "3900"))

def wait_for_rate_limit():
    """GitHub allows each repo's Actions token about 1,000 API calls an hour.
    When many fetch runs publish at once they hit it: wait for the reset
    (at most ~65 minutes per run in all) instead of losing the downloads."""
    reset = None
    r = subprocess.run(["gh", "api", "rate_limit", "-q", ".resources.core.reset"], capture_output=True, text=True)
    if r.returncode == 0 and r.stdout.strip().isdigit():
        reset = int(r.stdout.strip())
    wait = max(30, (reset - int(time.time()) + 5) if reset else 120)
    wait = min(wait, MAX_WAIT - WAITED[0])
    if wait <= 0:
        return False
    print(f"  GitHub rate limit reached; waiting {wait // 60} min {wait % 60} s", flush=True)
    time.sleep(wait)
    WAITED[0] += wait
    return True

def gh(*args, check=True, capture=True):
    while True:
        r = subprocess.run(["gh", *args], capture_output=capture, text=True)
        if r.returncode != 0 and RATE_RE.search(r.stderr or "") and wait_for_rate_limit():
            continue
        break
    if check and r.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])}: {r.stderr.strip()[:300]}")
    return r

def slug(maker):
    return re.sub(r"[^a-z0-9]+", "-", maker.lower()).strip("-")[:60] or "maker"

def tag_of(maker):
    return f"pool-{slug(maker)}"

def asset_name(file):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", file.replace("/", "__"))[:250]

# GitHub allows 1,000 assets per release; one is the part's _manifest.json.
# Stop a little short so two runs publishing the same maker at once still fit.
PART_MAX_DOCS = int(os.environ.get("POOL_PART_MAX_DOCS", "990"))
RELEASE_ASSET_CAP = 1000
PART_RE = re.compile(r"^(pool-.+?)(?:--(\d+))?$")

def part_tag(tag, n):
    """Tag of part n (1 = the original release)."""
    return tag if n <= 1 else f"{tag}--{n}"

def split_part(tag):
    """'pool-carrier-global--3' -> ('pool-carrier-global', 3)."""
    m = PART_RE.match(tag)
    if not m:
        return tag, 1
    return m.group(1), int(m.group(2) or 1)

def base_tag(tag):
    return split_part(tag)[0]

BATCH = int(os.environ.get("POOL_UPLOAD_BATCH", "25"))
# Reads can merge several repos (POOL_REPOS, comma-separated); writes go to the first.
REPOS = [r for r in os.environ.get("POOL_REPOS", os.environ.get("POOL_REPO", "dylankfinn/matchline-pool")).split(",") if r]
REPO = REPOS[0]
RELEASE_BODY = "Public manufacturer literature for {maker}. Source URLs are in _manifest.json."

def api(path, *extra, check=True):
    return gh("api", f"repos/{REPO}/{path}", *extra, check=check)

def release(tag):
    r = api(f"releases/tags/{tag}", check=False)
    return json.loads(r.stdout) if r.returncode == 0 else None

def download_asset(asset_id, dest):
    while True:
        r = subprocess.run(["gh", "api", f"repos/{REPO}/releases/assets/{asset_id}",
                            "-H", "Accept: application/octet-stream"], capture_output=True)
        if r.returncode != 0 and RATE_RE.search(r.stderr.decode(errors="replace")) and wait_for_rate_limit():
            continue
        break
    if r.returncode != 0:
        raise RuntimeError(f"asset {asset_id}: {r.stderr.decode()[:200]}")
    open(dest, "wb").write(r.stdout)

def read_manifest(tag, rel=None):
    rel = rel or release(tag)
    if not rel:
        return []
    for a in rel.get("assets", []):
        if a["name"] == "_manifest.json":
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "m.json")
                download_asset(a["id"], p)
                return json.load(open(p))
    return []

def parts(tag, first=None):
    """Every part of a maker's pool in REPO, in order: [(part tag, release)].
    Probes pool-<slug>, pool-<slug>--2, ... until one is missing (first: the
    part-1 release if the caller already has it)."""
    out = []
    n = 1
    while True:
        rel = first if (n == 1 and first) else release(part_tag(tag, n))
        if not rel:
            return out
        out.append((part_tag(tag, n), rel))
        n += 1

def ensure_release(tag, maker):
    """Create the release if it doesn't exist; return it."""
    rel = release(tag)
    if rel:
        return rel
    _, n = split_part(tag)
    name = maker if n <= 1 else f"{maker} (part {n})"
    r = api("releases", "-f", f"tag_name={tag}", "-f", f"name={name}", "-f",
            f"body={RELEASE_BODY.format(maker=maker)}",
            check=False)
    if r.returncode != 0 and not release(tag):
        raise RuntimeError(f"create release {tag}: {r.stderr.strip()[:300]}")
    # A new release can take a few seconds before `gh release upload` sees it
    # ("release not found"), which used to abort the whole publish.
    for wait in (2, 4, 8, 15):
        time.sleep(wait)
        if gh("release", "view", tag, "--json", "tagName", check=False).returncode == 0:
            break
    return release(tag) or {"tag_name": tag, "assets": []}

def upload(tag, path, *extra):
    """gh release upload, retrying the new-release race ("release not found")."""
    for wait in (5, 10, 20, 40, 0):
        r = gh("release", "upload", tag, path, *extra, check=False)
        if r.returncode == 0 or "not found" not in (r.stderr or "").lower() or not wait:
            return r
        time.sleep(wait)

def doc_count(rel):
    """Documents in a part (assets other than its manifest)."""
    return sum(1 for a in (rel or {}).get("assets", []) if a["name"] != "_manifest.json")

def write_manifest(tag, entries):
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "_manifest.json")
        json.dump(entries, open(p, "w"), indent=1)
        return upload(tag, p, "--clobber")

def publish(out_dir):
    today = datetime.date.today().isoformat()
    total = 0
    failed = []
    # Breadth first: makers with no documents in the pool yet go first, then
    # smaller batches, so if the hourly API limit runs out the most makers
    # are covered.
    try:
        pooled = {r["tag_name"] for r in all_releases()}
    except Exception:
        pooled = set()
    def order(d):
        mpath = os.path.join(out_dir, d, "_manifest.json")
        n = len(json.load(open(mpath))) if os.path.isfile(mpath) else 0
        return (tag_of(d) in pooled, n, d)
    for maker_dir in sorted(os.listdir(out_dir), key=order):
        mpath = os.path.join(out_dir, maker_dir, "_manifest.json")
        if not os.path.isfile(mpath):
            continue
        run_manifest = json.load(open(mpath))
        maker = maker_dir
        tag = tag_of(maker)
        try:
            first = ensure_release(tag, maker)
        except RuntimeError as ex:
            print(f"  {ex}")
            failed.append(maker)
            continue
        # Every part of this maker: what is already kept, across all parts.
        plist = parts(tag, first)
        manifests = {t: read_manifest(t, rel) for t, rel in plist}
        counts = {t: doc_count(rel) for t, rel in plist}
        have_assets = {a["name"] for _, rel in plist for a in rel.get("assets", [])}
        have_assets |= {e["asset"] for m in manifests.values() for e in m}
        have_urls = {e["u"] for m in manifests.values() for e in m}
        touched = set()
        added = 0
        # Upload this maker's new documents in groups with one `gh release
        # upload` each (one release lookup per group instead of per file: about
        # half the API calls, which the shared hourly limit makes the
        # bottleneck). A group that fails is retried one file at a time.
        todo = []
        for e in run_manifest:
            src = os.path.join(out_dir, maker_dir, e["file"])
            if not os.path.isfile(src) or e["u"] in have_urls:
                continue
            why = (private_reason(e["file"], e.get("text", "")) or ("flagged by hand" if blocked(url=e["u"]) else "")
                   or private_content(src))
            if why:
                print(f"  {maker}: not publishing {e['file']}: private paperwork ({why})")
                continue
            name = asset_name(e["file"])
            if name in have_assets or name in {n for _, n, _ in todo}:
                base, ext = os.path.splitext(name)
                name = f"{base}_{hashlib.sha1(e['u'].encode()).hexdigest()[:6]}{ext}"
            have_urls.add(e["u"])
            todo.append((e, name, src))

        def open_part():
            """The last part, or a new one when the last is full."""
            last = plist[-1][0]
            if counts[last] < PART_MAX_DOCS:
                return last
            _, n = split_part(last)
            nxt = part_tag(tag, n + 1)
            print(f"  {maker}: part {n} is full ({counts[last]} documents); starting {nxt}")
            rel = ensure_release(nxt, maker)
            plist.append((nxt, rel))
            manifests[nxt] = read_manifest(nxt, rel)
            counts[nxt] = doc_count(rel)
            return nxt

        i = 0
        stuck = 0
        while i < len(todo):
            try:
                cur = open_part()
            except RuntimeError as ex:
                print(f"  {ex}")
                break
            room = PART_MAX_DOCS - counts[cur]
            group = todo[i:i + max(1, min(BATCH, room))]
            ok_names = set()
            with tempfile.TemporaryDirectory() as d:
                paths = []
                for e, name, src in group:
                    p = os.path.join(d, name)
                    shutil.copyfile(src, p)
                    paths.append(p)
                r = upload(cur, *paths) if len(paths) > 1 else None
                if r is not None and r.returncode == 0:
                    ok_names = {n for _, n, _ in group}
                else:
                    # Group failed (or single file): see what landed, upload the rest singly.
                    rel = release(cur) if r is not None else None
                    landed = {a["name"] for a in (rel or {}).get("assets", [])} - have_assets
                    for (e, name, src), p in zip(group, paths):
                        if name in landed:
                            ok_names.add(name)
                            continue
                        r1 = upload(cur, p)
                        if r1.returncode == 0:
                            ok_names.add(name)
                        else:
                            print(f"  upload failed {maker}: {e['file']}: {r1.stderr.strip()[:200]}")
            for e, name, src in group:
                if name not in ok_names:
                    continue
                data = open(src, "rb").read()
                manifests[cur].append({**e, "asset": name, "bytes": len(data),
                                       "sha256": hashlib.sha256(data).hexdigest(), "added": today})
                have_assets.add(name)
                counts[cur] += 1
                touched.add(cur)
                added += 1
            if len(ok_names) < len(group):
                # Some files failed. If this part is really full (another run
                # filled it, or old counts were off), move on to a new part
                # and retry them there; otherwise leave them for the next run.
                rel = release(cur) or {}
                if len(rel.get("assets", [])) >= RELEASE_ASSET_CAP - 1 and stuck < 3:
                    counts[cur] = PART_MAX_DOCS
                    todo[i:i + len(group)] = [g for g in group if g[1] not in ok_names]
                    stuck += 1
                    continue
            stuck = 0
            i += len(group)
        bad = []
        for t in plist:
            t = t[0]
            if t not in touched:
                continue
            r = write_manifest(t, manifests[t])
            if r.returncode != 0:
                # Keep going with the other makers; a rerun re-fetches this one.
                print(f"  manifest upload failed {maker} ({t}): {r.stderr.strip()[:200]}")
                bad.append(t)
        if bad:
            failed.append(maker)
            continue
        total += added
        kept = sum(len(m) for m in manifests.values())
        where = f", {len(plist)} parts" if len(plist) > 1 else ""
        print(f"{maker}: +{added} (pool {kept}{where})")
    print(f"published {total} new documents")
    if failed:
        # Not a failed run: what was saved stays saved, and these makers are
        # not in the pool, so the next fetch run downloads them again.
        print(f"::warning::publish skipped {len(failed)} makers (next run retries): {', '.join(failed)}")

def each_repo():
    """Point REPO at each pool repo in turn (reads); restore after."""
    global REPO
    first = REPO
    try:
        for r in REPOS:
            REPO = r
            yield r
    finally:
        REPO = first

def known(maker):
    seen = set()
    for _ in each_repo():
        for t, rel in parts(tag_of(maker)):
            for e in read_manifest(t, rel):
                if e["u"] not in seen:
                    seen.add(e["u"])
                    print(e["u"])

def all_releases():
    r = gh("api", "--paginate", f"repos/{REPO}/releases?per_page=100")
    out = []
    for chunk in re.split(r"(?<=\])\s*(?=\[)", r.stdout.strip()):
        if chunk:
            out.extend(json.loads(chunk))
    return out

def list_pool():
    """One line per maker; overflow parts are folded into the maker's line."""
    makers = {}
    for _ in each_repo():
        for rel in all_releases():
            if not rel["tag_name"].startswith("pool-"):
                continue
            tag, n = split_part(rel["tag_name"])
            cur = makers.setdefault(tag, {"maker": None, "files": {}, "parts": set()})
            if n == 1 or not cur["maker"]:
                cur["maker"] = re.sub(r" \(part \d+\)$", "", rel["name"] or "")
            cur["parts"].add(n)
            for e in read_manifest(rel["tag_name"], rel):
                cur["files"].setdefault(e["file"], e["file"].split("/")[0])
    for tag, cur in sorted(makers.items(), key=lambda kv: kv[1]["maker"] or kv[0], reverse=True):
        types = {}
        for t in cur["files"].values():
            types[t] = types.get(t, 0) + 1
        line = {"maker": cur["maker"], "tag": tag, "files": len(cur["files"]), "doc_types": types}
        if len(cur["parts"]) > 1:
            line["parts"] = len(cur["parts"])
        print(json.dumps(line))

def get(maker, dest):
    tag = tag_of(maker)
    n = 0
    merged = {}
    for _ in each_repo():
        for t, rel in parts(tag):
            m = read_manifest(t, rel)
            ids = {a["name"]: a["id"] for a in rel.get("assets", [])}
            for e in m:
                merged.setdefault(e["file"], e)
                dst = os.path.join(dest, maker, e["file"])
                if os.path.exists(dst) or e["asset"] not in ids:
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                download_asset(ids[e["asset"]], dst)
                n += 1
    m = list(merged.values())
    os.makedirs(os.path.join(dest, maker), exist_ok=True)
    json.dump([{k: e[k] for k in ("file", "u", "text", "bytes") if k in e} for e in m],
              open(os.path.join(dest, maker, "_manifest.json"), "w"), indent=1)
    print(f"{maker}: {n} new of {len(m)} documents in {os.path.join(dest, maker)}")

def purge(dry_run=False):
    """Delete customer paperwork (order emails, POs, invoices, quotes, tax or
    card forms; see private_docs.py) from every pool release, and drop it from
    the release's _manifest.json. Reads file names only, so it is cheap."""
    removed = 0
    for rel in all_releases():
        tag = rel["tag_name"]
        def why(name):
            return private_reason(name.split("__", 1)[-1]) or ("flagged by hand" if blocked(tag, name) else "")
        bad = {a["name"]: a["id"] for a in rel.get("assets", [])
               if a["name"] != "_manifest.json" and why(a["name"])}
        if not bad:
            continue
        for name in sorted(bad):
            print(f"  {tag}: {name} ({why(name)})")
        if dry_run:
            removed += len(bad)
            continue
        # Manifest first, so a reader never lists a file that is gone.
        m = read_manifest(tag, rel)
        keep = [e for e in m if e.get("asset") not in bad]
        if len(keep) != len(m):
            r = write_manifest(tag, keep)
            if r.returncode != 0:
                print(f"  manifest upload failed ({tag}), files left: {r.stderr.strip()[:200]}")
                continue
        for name, aid in bad.items():
            r = api(f"releases/assets/{aid}", "-X", "DELETE", check=False)
            if r.returncode == 0:
                removed += 1
            else:
                print(f"  delete failed {tag}/{name}: {r.stderr.strip()[:200]}")
    print(f"{'would remove' if dry_run else 'removed'} {removed} private documents")

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "publish":
        publish(sys.argv[2])
    elif cmd == "known":
        known(sys.argv[2])
    elif cmd == "list":
        list_pool()
    elif cmd == "purge":
        purge(dry_run="--dry-run" in sys.argv)
    elif cmd == "get":
        get(sys.argv[2], sys.argv[3])
    else:
        print(__doc__)
