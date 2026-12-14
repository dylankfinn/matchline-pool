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
Needs the gh CLI signed in (GH_TOKEN in Actions).
"""
import shutil, datetime, hashlib, json, os, re, subprocess, sys, tempfile, time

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

BATCH = int(os.environ.get("POOL_UPLOAD_BATCH", "25"))
REPO = os.environ.get("POOL_REPO", "dylankfinn/matchline-pool")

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

def ensure_release(tag, maker):
    if release(tag):
        return
    r = api("releases", "-f", f"tag_name={tag}", "-f", f"name={maker}", "-f",
            f"body=Public manufacturer literature for {maker}. Source URLs are in _manifest.json.",
            check=False)
    if r.returncode != 0 and not release(tag):
        raise RuntimeError(f"create release {tag}: {r.stderr.strip()[:300]}")
    # A new release can take a few seconds before `gh release upload` sees it
    # ("release not found"), which used to abort the whole publish.
    for wait in (2, 4, 8, 15):
        time.sleep(wait)
        if gh("release", "view", tag, "--json", "tagName", check=False).returncode == 0:
            return

def upload(tag, path, *extra):
    """gh release upload, retrying the new-release race ("release not found")."""
    for wait in (5, 10, 20, 40, 0):
        r = gh("release", "upload", tag, path, *extra, check=False)
        if r.returncode == 0 or "not found" not in (r.stderr or "").lower() or not wait:
            return r
        time.sleep(wait)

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
            ensure_release(tag, maker)
        except RuntimeError as ex:
            print(f"  {ex}")
            failed.append(maker)
            continue
        pool = read_manifest(tag)
        have_assets = {e["asset"] for e in pool}
        have_urls = {e["u"] for e in pool}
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
            name = asset_name(e["file"])
            if name in have_assets or name in {n for _, n, _ in todo}:
                base, ext = os.path.splitext(name)
                name = f"{base}_{hashlib.sha1(e['u'].encode()).hexdigest()[:6]}{ext}"
            have_urls.add(e["u"])
            todo.append((e, name, src))
        for i in range(0, len(todo), BATCH):
            group = todo[i:i + BATCH]
            with tempfile.TemporaryDirectory() as d:
                paths = []
                for e, name, src in group:
                    p = os.path.join(d, name)
                    shutil.copyfile(src, p)
                    paths.append(p)
                ok_names = set()
                r = upload(tag, *paths) if len(paths) > 1 else None
                if r is not None and r.returncode == 0:
                    ok_names = {n for _, n, _ in group}
                else:
                    # Group failed (or single file): see what landed, upload the rest singly.
                    rel = release(tag) if r is not None else None
                    landed = {a["name"] for a in (rel or {}).get("assets", [])} - have_assets
                    for (e, name, src), p in zip(group, paths):
                        if name in landed:
                            ok_names.add(name)
                            continue
                        r1 = upload(tag, p)
                        if r1.returncode == 0:
                            ok_names.add(name)
                        else:
                            print(f"  upload failed {maker}: {e['file']}: {r1.stderr.strip()[:200]}")
            for e, name, src in group:
                if name not in ok_names:
                    continue
                data = open(src, "rb").read()
                pool.append({**e, "asset": name, "bytes": len(data),
                             "sha256": hashlib.sha256(data).hexdigest(), "added": today})
                have_assets.add(name)
                added += 1
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "_manifest.json")
            json.dump(pool, open(p, "w"), indent=1)
            r = upload(tag, p, "--clobber")
        if r.returncode != 0:
            # Keep going with the other makers; a rerun re-fetches this one.
            print(f"  manifest upload failed {maker}: {r.stderr.strip()[:200]}")
            failed.append(maker)
            continue
        total += added
        print(f"{maker}: +{added} (pool {len(pool)})")
    print(f"published {total} new documents")
    if failed:
        # Not a failed run: what was saved stays saved, and these makers are
        # not in the pool, so the next fetch run downloads them again.
        print(f"::warning::publish skipped {len(failed)} makers (next run retries): {', '.join(failed)}")

def known(maker):
    for e in read_manifest(tag_of(maker)):
        print(e["u"])

def all_releases():
    r = gh("api", "--paginate", f"repos/{REPO}/releases?per_page=100")
    out = []
    for chunk in re.split(r"(?<=\])\s*(?=\[)", r.stdout.strip()):
        if chunk:
            out.extend(json.loads(chunk))
    return out

def list_pool():
    for rel in all_releases():
        if not rel["tag_name"].startswith("pool-"):
            continue
        m = read_manifest(rel["tag_name"], rel)
        types = {}
        for e in m:
            t = e["file"].split("/")[0]
            types[t] = types.get(t, 0) + 1
        print(json.dumps({"maker": rel["name"], "tag": rel["tag_name"], "files": len(m), "doc_types": types}))

def get(maker, dest):
    tag = tag_of(maker)
    rel = release(tag)
    m = read_manifest(tag, rel)
    ids = {a["name"]: a["id"] for a in (rel or {}).get("assets", [])}
    n = 0
    for e in m:
        dst = os.path.join(dest, maker, e["file"])
        if os.path.exists(dst) or e["asset"] not in ids:
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        download_asset(ids[e["asset"]], dst)
        n += 1
    os.makedirs(os.path.join(dest, maker), exist_ok=True)
    json.dump([{k: e[k] for k in ("file", "u", "text", "bytes") if k in e} for e in m],
              open(os.path.join(dest, maker, "_manifest.json"), "w"), indent=1)
    print(f"{maker}: {n} new of {len(m)} documents in {os.path.join(dest, maker)}")

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "publish":
        publish(sys.argv[2])
    elif cmd == "known":
        known(sys.argv[2])
    elif cmd == "list":
        list_pool()
    elif cmd == "get":
        get(sys.argv[2], sys.argv[3])
    else:
        print(__doc__)
