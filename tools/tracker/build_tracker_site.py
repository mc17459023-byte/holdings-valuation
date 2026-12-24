#!/usr/bin/env python3
"""Build the GitHub Pages copy of 研究回顧追蹤 (the research review tracker).

Usage: python3 -I build_tracker_site.py <page_fragment.html> <data_dir> <out_dir>

<page_fragment.html> is the dashboard page exactly as stored on claude.ai (files/index.html
of the Claude Data artifact). <data_dir> holds valuations.json, assumptions.json and
prices.json, the dashboard's three attached files ({rows, meta}). The fragment is copied
unchanged into a plain HTML document, after a small stand-in for the dashboard runtime
(dash.data, dash.calc, dash.draw) that hands the page the same rows claude.ai hands it, so
the page's own drawing code draws the same tracker. Nothing is ever written back.
"""
import hashlib, json, os, sys
from datetime import datetime, timezone

FRAG, DATA, OUT = sys.argv[1:4]
NAMES = ("valuations", "assumptions", "prices")


def jl(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


rows = {n: jl(os.path.join(DATA, n + ".json")) for n in NAMES}
with open(FRAG, encoding="utf-8") as f:
    frag = f.read()
if 'data-draw="cochart"' not in frag or "dash.calc('perf'" not in frag:
    sys.exit("page fragment does not look like the tracker")


def js(o):
    return json.dumps(o, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


closes = [r.get("close_date") for r in rows["valuations"]["rows"] if r.get("close_date")]
asof = max(closes) if closes else ""

RUNTIME = """<script>
/* Read-only stand-in for the Claude Data dashboard runtime. Data snapshot: closes of %s. */
(() => {
  const SETS = %s;
  const calcs = {}, draws = [];
  const copy = (o) => JSON.parse(JSON.stringify(o));
  const data = (id) => {
    if (SETS[id]) return { status: 'ok', data: copy(SETS[id].rows || []), meta: SETS[id].meta || [], refreshing: false, truncated: false };
    if (calcs[id]) {
      try { return { status: 'ok', data: calcs[id].fn(...calcs[id].inputs.map((i) => data(i).data)), refreshing: false, truncated: false }; }
      catch (e) { return { status: 'error', data: null, message: String(e) }; }
    }
    return { status: 'missing', data: [] };
  };
  const runAll = () => draws.forEach(([name, fn]) => document.querySelectorAll('[data-draw="' + name + '"]').forEach((el) => { try { fn(el); } catch (e) { console.error(name, e); } }));
  window.dash = {
    data,
    calc: (id, spec) => { calcs[id] = { inputs: spec.inputs || [], fn: spec.fn }; },
    loader: () => {},
    params: () => ({}),
    setLink: () => {},
    draw: (name, fn) => { draws.push([name, fn]); }
  };
  let t = 0, w = 0;
  const start = () => { w = innerWidth; runAll(); };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else setTimeout(start, 0);
  addEventListener('resize', () => { if (innerWidth === w) return; clearTimeout(t); t = setTimeout(start, 150); });
})();
</script>""" % (asof, js(rows))

HEAD = """<!doctype html>
<html lang="zh-Hant-TW"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>研究回顧追蹤</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600;700&family=Geist+Mono:wght@400;500;600&display=swap">
<script src="https://cdnjs.cloudflare.com/ajax/libs/d3/7.9.0/d3.min.js"></script>
<style>html,body{margin:0;background:#eef1f6}@media (prefers-color-scheme: dark){html,body{background:#0a0e16}}#dash-root{max-width:1200px;margin:0 auto;padding:12px}</style>
</head><body>
"""
html = HEAD + RUNTIME + '\n<div id="dash-root">\n' + frag + "\n</div>\n</body></html>\n"

os.makedirs(OUT, exist_ok=True)
with open(os.path.join(OUT, "index.html"), "w", encoding="utf-8") as f:
    f.write(html)
meta = {"closesOf": asof, "pageSha256": hashlib.sha256(frag.encode()).hexdigest(),
        "dataSha256": {n: hashlib.sha256(open(os.path.join(DATA, n + ".json"), "rb").read()).hexdigest() for n in NAMES},
        "builtAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
with open(os.path.join(OUT, "VERSION.json"), "w", encoding="utf-8") as f:
    json.dump(meta, f, indent=2)
print(json.dumps(meta))
