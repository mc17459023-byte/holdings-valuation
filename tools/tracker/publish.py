#!/usr/bin/env python3
"""Rebuild, check and push the GitHub Pages copy of 研究回顧追蹤. Safe to run repeatedly.

Step 1, which files are needed:
  python3 -I tools/tracker/publish.py --need --sha valuations=<hex> --sha assumptions=<hex> --sha prices=<hex>
  Prints "NEED: <names>" (or "NEED: none"): the attached files whose live copy differs from the
  copy kept in tools/tracker/data/. <hex> is the sha256 that list_assets / read_asset gives for
  the asset each dataset in datasets/<name> points to.

Step 2, publish:
  python3 -I tools/tracker/publish.py --page-export F --sha ... (all three) [--file <name>=<path> ...]
  F is the db_list export (as_file) of the artifact's "files" collection. Give --file for every
  name step 1 listed; each file must have exactly the sha256 given, or nothing is published.
  Prints one line: PUBLISHED, UNCHANGED or FAILED with the reason. Nothing is pushed on FAILED.
"""
import argparse, hashlib, json, os, shutil, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
OUT = os.path.join(REPO, "docs", "tracker")
STORE = os.path.join(HERE, "data")
NAMES = ("valuations", "assumptions", "prices")
OURS = ["docs/tracker/index.html", "docs/tracker/VERSION.json", "tools/tracker/data"]


def fail(msg):
    print("FAILED: " + msg)
    sys.exit(1)


def git(*a):
    return subprocess.run(["git", "-C", REPO, *a], capture_output=True, text=True)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def stored(n):
    p = os.path.join(STORE, n + ".json")
    return open(p, "rb").read() if os.path.exists(p) else None


ap = argparse.ArgumentParser()
ap.add_argument("--need", action="store_true")
ap.add_argument("--page-export")
ap.add_argument("--sha", action="append", default=[])
ap.add_argument("--file", action="append", default=[])
a = ap.parse_args()

want = dict(s.split("=", 1) for s in a.sha)
if set(want) != set(NAMES) or not all(len(v) == 64 for v in want.values()):
    fail("give --sha for valuations, assumptions and prices (64 hex digits each)")
want = {k: v.lower() for k, v in want.items()}

if a.need:
    need = [n for n in NAMES if (stored(n) is None or sha(stored(n)) != want[n])]
    print("NEED: " + (" ".join(need) if need else "none"))
    sys.exit(0)

if not a.page_export:
    fail("--page-export is missing")
given = dict(s.split("=", 1) for s in a.file)
blobs = {}
for n in NAMES:
    if n in given:
        try:
            b = open(given[n], "rb").read()
        except OSError as e:
            fail(f"cannot read {n} file: {e}")
        if sha(b) != want[n]:
            # a copy that only differs in a final newline is still the same file
            if sha(b.rstrip(b"\n")) == want[n]:
                b = b.rstrip(b"\n")
            else:
                fail(f"{n}: file sha256 {sha(b)[:12]} does not match the live asset {want[n][:12]}; copy it again exactly")
        blobs[n] = b
    else:
        b = stored(n)
        if b is None or sha(b) != want[n]:
            fail(f"{n}: the live file changed but no --file was given for it")
        blobs[n] = b

# checks: never replace a good page with an empty or partial one
try:
    d = {n: json.loads(blobs[n].decode("utf-8")) for n in NAMES}
except Exception as e:
    fail(f"a data file is not valid JSON: {e}")
val, asm, px = d["valuations"].get("rows") or [], d["assumptions"].get("rows") or [], d["prices"].get("rows") or []
if len(val) < 5 or any(not r.get("target") or not r.get("close") for r in val):
    fail("valuations look incomplete")
if len(asm) < 5 or len(px) < 100:
    fail("assumptions or prices look incomplete")
codes = {str(r["code"]) for r in val}
if not codes <= {str(r["code"]) for r in px}:
    fail("prices are missing a company")
frag = None
try:
    for line in open(a.page_export, encoding="utf-8"):
        line = line.strip()
        if line:
            o = json.loads(line)
            if o.get("id") == "index.html":
                frag = o["data"]["text"]
except Exception as e:
    fail(f"could not read the page export: {e}")
if not frag or 'data-draw="cochart"' not in frag:
    fail("page export has no tracker page")
asof = max(r.get("close_date") or "" for r in val)

tmp = tempfile.mkdtemp()
ddir, site = os.path.join(tmp, "data"), os.path.join(tmp, "site")
os.makedirs(ddir)
for n in NAMES:
    open(os.path.join(ddir, n + ".json"), "wb").write(blobs[n])
fp = os.path.join(tmp, "page.html")
open(fp, "w", encoding="utf-8").write(frag)
r = subprocess.run([sys.executable, "-I", os.path.join(HERE, "build_tracker_site.py"), fp, ddir, site], capture_output=True, text=True)
if r.returncode:
    fail("build error: " + (r.stderr or r.stdout).strip()[-300:])


def same():
    try:
        return open(os.path.join(site, "index.html"), encoding="utf-8").read() == open(os.path.join(OUT, "index.html"), encoding="utf-8").read()
    except OSError:
        return False


err = ""
for attempt in range(5):
    # start from the newest remote state every time, so other pushes never block this one
    f = git("fetch", "-q", "origin", "main")
    if f.returncode:
        err = f.stderr; time.sleep(5 * (attempt + 1)); continue
    git("checkout", "-q", "-f", "-B", "main", "origin/main")
    os.makedirs(STORE, exist_ok=True)
    for n in NAMES:
        open(os.path.join(STORE, n + ".json"), "wb").write(blobs[n])
    if same() and not git("status", "--porcelain", "--", *OURS).stdout.strip():
        print(f"UNCHANGED: GitHub already matches the live tracker, closes of {asof}")
        sys.exit(0)
    os.makedirs(OUT, exist_ok=True)
    for n in ("index.html", "VERSION.json"):
        shutil.copyfile(os.path.join(site, n), os.path.join(OUT, n))
    git("add", "--", *OURS)
    c = git("-c", "user.name=mc17459023-byte", "-c", "user.email=mc17459023-byte@users.noreply.github.com",
            "commit", "-q", "-m", f"Research tracker snapshot, closes of {asof}")
    if c.returncode:
        err = c.stderr or c.stdout; break
    p = git("push", "origin", "main")
    if p.returncode == 0:
        print(f"PUBLISHED: closes of {asof}, commit {git('rev-parse', '--short', 'HEAD').stdout.strip()}")
        sys.exit(0)
    err = p.stderr
    time.sleep(5 * (attempt + 1))
fail("push did not go through: " + err.strip()[-400:])
