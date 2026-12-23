#!/usr/bin/env python3
"""Rebuild, check and push the GitHub Pages ledger. Safe to run repeatedly.

python3 -I tools/ledger/publish.py --live <liveVersion> --portfolio F --config F --market F
        --dividends F --history F --brokerTx F [--page NEW_LEDGER_HTML]

F are claude-artifacts exports (one JSON object per line). tools/ledger/ledger.html is the
page as published on claude.ai; --page replaces it when the live page has a new version.
Prints one line: PUBLISHED, UNCHANGED or FAILED with the reason. Nothing is pushed on FAILED.
"""
import argparse, json, os, shutil, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
OUT = os.path.join(REPO, "docs", "ledger")
PAGE = os.path.join(HERE, "ledger.html")
PVER = os.path.join(HERE, "PAGE_VERSION")
COLS = ("portfolio", "config", "market", "dividends", "history", "brokerTx")
OURS = ["docs/ledger/index.html", "docs/ledger/data.js", "docs/ledger/VERSION.json",
        "tools/ledger/ledger.html", "tools/ledger/PAGE_VERSION"]


def fail(msg):
    print("FAILED: " + msg)
    sys.exit(1)


def git(*a):
    return subprocess.run(["git", "-C", REPO, *a], capture_output=True, text=True)


def jl(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


ap = argparse.ArgumentParser()
ap.add_argument("--live", required=True)
ap.add_argument("--page")
for c in COLS:
    ap.add_argument("--" + c, required=True)
a = ap.parse_args()

tmp = tempfile.mkdtemp()
snap, site = os.path.join(tmp, "snap"), os.path.join(tmp, "site")
specs = [f"{c}={getattr(a, c)}" + ("=main" if c in ("portfolio", "config") else "") for c in COLS]
r = subprocess.run([sys.executable, "-I", os.path.join(HERE, "lines_to_snap.py"), snap, *specs], capture_output=True, text=True)
if r.returncode:
    fail("could not read the data export: " + r.stderr.strip()[-300:])

# checks: never replace a good page with an empty or partial one
try:
    pf = jl(os.path.join(snap, "portfolio", "main.json"))
    quotes = jl(os.path.join(snap, "market", "quotes.json"))["quotes"]
    fx = jl(os.path.join(snap, "market", "fx.json"))["rates"]
    voo = jl(os.path.join(snap, "history", "VOO.json"))["closes"]
except Exception as e:
    fail(f"data export incomplete: {type(e).__name__} {e}")
if len(pf.get("tx") or []) < 10 or not quotes or not voo or not fx.get("HKD"):
    fail("data export looks empty (trades, quotes, history or exchange rate missing)")
held = {}
for t in pf["tx"]:
    if t.get("type") in ("buy", "sell") and t.get("ticker") not in ("USDT", "USD", "CASH"):
        held[t["ticker"]] = held.get(t["ticker"], 0) + (1 if t["type"] == "buy" else -1) * float(t.get("shares") or 0)
noprice = [k for k, v in held.items() if v > 1e-6 and not (quotes.get(k) or {}).get("price")]
T = max(voo)

if a.page:
    shutil.copyfile(a.page, PAGE)
    with open(PVER, "w") as f:
        f.write(a.live + "\n")
pagever = open(PVER).read().strip()

r = subprocess.run([sys.executable, "-I", os.path.join(HERE, "build_ledger_site.py"), PAGE, snap, site, T, pagever],
                   capture_output=True, text=True)
if r.returncode:
    fail("build error: " + (r.stderr or r.stdout).strip()[-300:])
if os.path.getsize(os.path.join(site, "data.js")) < 50000:
    fail("built data file is too small")
notes = []
if pagever != a.live:
    notes.append(f"page design is version {pagever}, live is {a.live}")
if noprice:
    notes.append("no price yet for " + ", ".join(sorted(noprice)))
note = ("; note: " + "; ".join(notes)) if notes else ""


def same():
    try:
        return all(open(os.path.join(site, n), encoding="utf-8").read() == open(os.path.join(OUT, n), encoding="utf-8").read()
                   for n in ("index.html", "data.js"))
    except OSError:
        return False


page_bytes, pver_bytes = open(PAGE, "rb").read(), open(PVER, "rb").read()
err = ""
for attempt in range(5):
    # start from the newest remote state every time, so other pushes never block this one
    f = git("fetch", "-q", "origin", "main")
    if f.returncode:
        err = f.stderr; time.sleep(5 * (attempt + 1)); continue
    git("checkout", "-q", "-f", "-B", "main", "origin/main")
    open(PAGE, "wb").write(page_bytes); open(PVER, "wb").write(pver_bytes)
    if same() and not git("status", "--porcelain", "--", *OURS).stdout.strip():
        print(f"UNCHANGED: GitHub already matches the live data, US close {T}{note}")
        sys.exit(0)
    os.makedirs(OUT, exist_ok=True)
    for n in ("index.html", "data.js", "VERSION.json"):
        shutil.copyfile(os.path.join(site, n), os.path.join(OUT, n))
    git("add", "--", *OURS)
    c = git("-c", "user.name=mc17459023-byte", "-c", "user.email=mc17459023-byte@users.noreply.github.com",
            "commit", "-q", "-m", f"Ledger snapshot for US close {T}")
    if c.returncode:
        err = c.stderr or c.stdout; break
    p = git("push", "origin", "main")
    if p.returncode == 0:
        print(f"PUBLISHED: US close {T}, commit {git('rev-parse', '--short', 'HEAD').stdout.strip()}{note}")
        sys.exit(0)
    err = p.stderr
    time.sleep(5 * (attempt + 1))
fail("push did not go through: " + err.strip()[-400:])
