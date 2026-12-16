"""Offline check of scripts/pool.py overflow parts (no network, no gh):
  python3 scripts/test_pool.py
A fake GitHub keeps releases in memory with the real 1,000-asset cap."""
import importlib.util, json, os, re, shutil, subprocess, sys, tempfile, types

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("pool", os.path.join(HERE, "pool.py"))
pool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pool)
pool.time.sleep = lambda s: None


class FakeGitHub:
    CAP = 1000

    def __init__(self):
        self.repos = {}  # repo -> {tag: {"name":..., "assets": {name: bytes}}}
        self.ids = {}
        self.before_upload = None  # one-shot hook: another run uploading at the same time

    def rels(self):
        return self.repos.setdefault(pool.REPO, {})

    def rel_json(self, tag):
        r = self.rels()[tag]
        assets = []
        for name, data in r["assets"].items():
            aid = self.ids.setdefault((pool.REPO, tag, name), len(self.ids) + 1)
            assets.append({"name": name, "id": aid})
        return {"tag_name": tag, "name": r["name"], "assets": assets}

    def ok(self, out=""):
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

    def err(self, msg):
        return types.SimpleNamespace(returncode=1, stdout="", stderr=msg)

    def __call__(self, *args, check=True, capture=True):
        a = list(args)
        if a[:2] == ["release", "view"]:
            return self.ok() if a[2] in self.rels() else self.err("release not found")
        if a[:2] == ["release", "upload"]:
            tag, rest = a[2], a[3:]
            clobber = "--clobber" in rest
            files = [x for x in rest if x != "--clobber"]
            if tag not in self.rels():
                return self.err("release not found")
            assets = self.rels()[tag]["assets"]
            if self.before_upload and not clobber:
                hook, self.before_upload = self.before_upload, None
                hook(assets)
            for f in files:  # gh uploads one by one; stops at the first error
                name = os.path.basename(f)
                if name in assets and not clobber:
                    return self.err(f"asset under the same name already exists: [{name}]")
                if name not in assets and len(assets) >= self.CAP:
                    return self.err("HTTP 422: Validation Failed")
                assets[name] = open(f, "rb").read()
            return self.ok()
        if a[0] == "api":
            path = [x for x in a[1:] if x.startswith("repos/")][0]
            m = re.match(r"repos/([^/]+/[^/]+)/releases/tags/(.+)$", path)
            if m:
                return self.ok(json.dumps(self.rel_json(m.group(2)))) if m.group(2) in self.rels() else self.err("HTTP 404: Not Found")
            if re.match(r"repos/[^/]+/[^/]+/releases\?", path):
                return self.ok(json.dumps([self.rel_json(t) for t in self.rels()]))
            if path.endswith("/releases"):
                f = dict(x.split("=", 1) for x in a if "=" in x and not x.startswith("repos/"))
                if f["tag_name"] in self.rels():
                    return self.err("already_exists")
                self.rels()[f["tag_name"]] = {"name": f["name"], "assets": {}}
                return self.ok()
        raise AssertionError(f"unexpected gh call {a}")

    def download(self, asset_id, dest):
        for (repo, tag, name), aid in self.ids.items():
            if aid == asset_id:
                open(dest, "wb").write(self.repos[repo][tag]["assets"][name])
                return
        raise RuntimeError("no asset")


def fake_out(root, maker, n, start=0):
    d = os.path.join(root, maker)
    os.makedirs(os.path.join(d, "Catalogs"), exist_ok=True)
    m = []
    for i in range(start, start + n):
        f = f"Catalogs/doc{i}.pdf"
        open(os.path.join(d, f), "wb").write(b"%PDF " + str(i).encode())
        m.append({"file": f, "u": f"https://example.com/{pool.slug(maker)}/{i}.pdf", "text": f"doc {i}"})
    json.dump(m, open(os.path.join(d, "_manifest.json"), "w"))


def run(cmd, *args):
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        getattr(pool, cmd)(*args)
    return buf.getvalue()


def main():
    gh = FakeGitHub()
    pool.gh = gh
    pool.download_asset = gh.download
    pool.REPOS = ["owner/pool"]
    pool.REPO = "owner/pool"
    pool.PART_MAX_DOCS = 990
    tmp = tempfile.mkdtemp()
    try:
        # 1. A maker grows past one release: 2,500 documents -> 3 parts.
        out = os.path.join(tmp, "a")
        fake_out(out, "Big Maker", 2500)
        log = run("publish", out)
        assert "+2500" in log, log
        rels = gh.repos["owner/pool"]
        assert set(rels) == {"pool-big-maker", "pool-big-maker--2", "pool-big-maker--3"}, set(rels)
        assert all(len(r["assets"]) <= 1000 for r in rels.values())
        assert rels["pool-big-maker--2"]["name"] == "Big Maker (part 2)"
        per_part = [len(json.loads(rels[t]["assets"]["_manifest.json"])) for t in sorted(rels)]
        assert sum(per_part) == 2500, per_part

        # 2. A full legacy release (999 docs + manifest, made before parts existed)
        # spills into part 2, and a rerun adds nothing twice.
        out = os.path.join(tmp, "b")
        fake_out(out, "Full Maker", 999)
        pool.PART_MAX_DOCS = 999
        run("publish", out)
        pool.PART_MAX_DOCS = 990
        assert len(rels["pool-full-maker"]["assets"]) == 1000
        out = os.path.join(tmp, "c")
        fake_out(out, "Full Maker", 1300)  # 999 old + 301 new
        log = run("publish", out)
        assert "+301" in log and "pool 1300, 2 parts" in log, log
        log = run("publish", out)
        assert "+0" in log, log

        # 3. Readers see one set.
        urls = run("known", "Full Maker").split()
        assert len(urls) == 1300 and len(set(urls)) == 1300, (len(urls), urls[:3])
        lines = [json.loads(l) for l in run("list_pool").splitlines()]
        full = [l for l in lines if l["tag"] == "pool-full-maker"][0]
        assert full["maker"] == "Full Maker" and full["files"] == 1300 and full["parts"] == 2, full
        assert not [l for l in lines if "--" in l["tag"]]
        dest = os.path.join(tmp, "get")
        log = run("get", "Full Maker", dest)
        assert "1300 new of 1300" in log, log
        assert len(json.load(open(os.path.join(dest, "Full Maker", "_manifest.json")))) == 1300
        log = run("get", "Full Maker", dest)
        assert "0 new of 1300" in log, log

        # 4. Another run fills the part behind our back: the upload that hits
        # GitHub's cap moves to a new part instead of being lost.
        out = os.path.join(tmp, "d")
        fake_out(out, "Race Maker", 980)
        run("publish", out)
        def other_run(assets):  # someone else's uploads land mid-publish
            for i in range(19):
                assets[f"Other__x{i}.pdf"] = b"x"
        gh.before_upload = other_run
        out = os.path.join(tmp, "e")
        fake_out(out, "Race Maker", 30, start=980)
        log = run("publish", out)
        assert "+30" in log, log
        assert len(rels["pool-race-maker"]["assets"]) == 1000, len(rels["pool-race-maker"]["assets"])
        assert "pool-race-maker--2" in rels

        # 5. Part tags never clash with a maker whose name ends in a number.
        assert pool.tag_of("Series 2") == "pool-series-2"
        assert pool.split_part("pool-series-2") == ("pool-series-2", 1)
        assert pool.split_part("pool-series-2--3") == ("pool-series-2", 3)
        print("pool overflow parts: all checks passed")
    finally:
        shutil.rmtree(tmp)


if __name__ == "__main__":
    main()
