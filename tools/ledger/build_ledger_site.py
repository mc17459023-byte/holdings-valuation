#!/usr/bin/env python3
"""Build the GitHub Pages copy of the Portfolio Ledger.

Usage: python3 -I build_ledger_site.py <ledger.html> <snap_dir> <out_dir> <T> <pageVersion>

<ledger.html> is the ledger page exactly as published on claude.ai. <snap_dir> holds the
database snapshot (portfolio/main.json, config/main.json, market/*.json, dividends/*.json,
history/*.json, brokerTx/*.json). The page file is copied unchanged except for one
<script src="data.js"> line, which hands it the snapshot the same way claude.ai hands it
the live database, so it draws exactly the same ledger. Nothing is ever written back.
"""
import glob, hashlib, json, os, sys
from datetime import datetime, timezone

PAGE, SNAP, OUT, T, PAGEVER = sys.argv[1:6]


def jl(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


docs = {}
for col in ("portfolio", "market", "config"):
    for f in glob.glob(os.path.join(SNAP, col, "*.json")):
        docs[f"{col}/{os.path.splitext(os.path.basename(f))[0]}"] = jl(f)
cols = {}
for col in ("dividends", "history", "brokerTx"):
    cols[col] = [{"id": os.path.splitext(os.path.basename(f))[0], "data": jl(f)}
                 for f in sorted(glob.glob(os.path.join(SNAP, col, "*.json")))]
if "portfolio/main" not in docs or "market/quotes" not in docs:
    sys.exit("snapshot incomplete: portfolio/main or market/quotes missing")

data_js = """/* Portfolio Ledger data snapshot, US close %s. Read only: the page cannot change it. */
(() => {
  const DOCS = %s;
  const COLS = %s;
  const snap = d => ({ exists: d !== undefined, data: () => JSON.parse(JSON.stringify(d || {})) });
  const db = {
    doc: path => ({
      onSnapshot(cb) { setTimeout(() => cb(snap(DOCS[path])), 0); return () => {}; },
      get: async () => snap(DOCS[path]),
      set: async () => {}, update: async () => {}
    }),
    collection: name => ({
      onSnapshot(cb) {
        const docs = (COLS[name] || []).map(x => ({ id: x.id, exists: true, data: () => JSON.parse(JSON.stringify(x.data)) }));
        setTimeout(() => cb({ docs, size: docs.length, empty: !docs.length }), 0); return () => {};
      }
    })
  };
  window.claude = { use: async n => (n === "db" ? db : null) };
})();
""" % (T, json.dumps(docs, ensure_ascii=False, separators=(",", ":")),
       json.dumps(cols, ensure_ascii=False, separators=(",", ":")))

with open(PAGE, encoding="utf-8") as f:
    html = f.read()
i = html.lower().find("<head>")
if i < 0 or 'id="holdTable"' not in html:
    sys.exit("page does not look like the Portfolio Ledger")
i += len("<head>")
html = html[:i] + '<script src="data.js"></script>' + html[i:]

os.makedirs(OUT, exist_ok=True)
with open(os.path.join(OUT, "index.html"), "w", encoding="utf-8") as f:
    f.write(html)
with open(os.path.join(OUT, "data.js"), "w", encoding="utf-8") as f:
    f.write(data_js)
src_sha = hashlib.sha256(open(PAGE, "rb").read()).hexdigest()
meta = {"usClose": T, "pageVersion": PAGEVER, "pageSha256": src_sha,
        "portfolioUpdatedAt": docs["portfolio/main"].get("updatedAt"),
        "builtAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
with open(os.path.join(OUT, "VERSION.json"), "w", encoding="utf-8") as f:
    json.dump(meta, f, indent=2)
print(json.dumps(meta))
