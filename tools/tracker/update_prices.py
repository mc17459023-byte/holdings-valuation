#!/usr/bin/env python3
"""Rebuild the tracker's daily closes from Yahoo Finance. Writes nothing to claude.ai itself.

python3 -I tools/tracker/update_prices.py <valuations.json> <prices.json> <out_dir>

Reads the current valuations.json and prices.json (the dashboard's attached files), fetches
each company's daily closes from its base_date to today from the Yahoo chart API, and writes
out_dir/prices.json (all rows rebuilt) and out_dir/valuations.json (only close, close_date and
the 收盤價來源 line change). Prints one line: CHANGED <latest date>, SAME <latest date> or
FAILED <reason>. On FAILED nothing is written.
"""
import json, os, sys, time, urllib.request
from datetime import datetime, timedelta, timezone

VAL, PX, OUT = sys.argv[1:4]
SYM = {"7769": "7769.TW", "3680": "3680.TWO", "6953": "6953.TWO", "6223": "6223.TWO", "4749": "4749.TWO"}
TPE = timezone(timedelta(hours=8))


def fail(msg):
    print("FAILED " + msg)
    sys.exit(1)


def num(x):
    x = round(float(x), 2)
    return int(x) if x == int(x) else x


val = json.load(open(VAL, encoding="utf-8"))
old_px = json.load(open(PX, encoding="utf-8"))
rows_out, latest = [], {}
now = int(time.time()) + 86400
for r in val["rows"]:
    code = str(r["code"])
    if code not in SYM:
        fail(f"no Yahoo symbol for {code}")
    p1 = int(datetime.strptime(r["base_date"], "%Y-%m-%d").replace(tzinfo=TPE).timestamp())
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{SYM[code]}?period1={p1}&period2={now}&interval=1d"
    data = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            data = json.load(urllib.request.urlopen(req, timeout=30))
            break
        except Exception as e:
            err = e
            time.sleep(5 * (attempt + 1))
    if data is None:
        fail(f"{code}: {type(err).__name__} {err}")
    try:
        res = data["chart"]["result"][0]
        ts, cl = res["timestamp"], res["indicators"]["quote"][0]["close"]
    except Exception:
        fail(f"{code}: unexpected answer {str(data)[:200]}")
    seen = {}
    for t, c in zip(ts, cl):
        if c is None:
            continue
        seen[datetime.fromtimestamp(t, TPE).strftime("%Y-%m-%d")] = num(c)
    days = sorted(d for d in seen if d >= r["base_date"])
    if not days or days[0] != r["base_date"]:
        fail(f"{code}: Yahoo has no close on base date {r['base_date']}")
    if abs(seen[days[0]] - float(r["base_price"])) > 0.01 * float(r["base_price"]):
        fail(f"{code}: Yahoo base-date close {seen[days[0]]} differs from report price {r['base_price']}")
    for d in days:
        rows_out.append({"code": code, "date": d, "close": seen[d]})
    latest[code] = days[-1]

# never go backwards: the new series must cover at least what the old one had
old_last = {}
for x in old_px.get("rows", []):
    old_last[str(x["code"])] = max(old_last.get(str(x["code"]), ""), x["date"])
for code, d in old_last.items():
    if latest.get(code, "") < d:
        fail(f"{code}: Yahoo's latest close {latest.get(code)} is older than the file's {d}")

last = max(latest.values())
stamp = last.replace("-", "/")
by = {}
for x in rows_out:
    by[x["code"]] = x
for r in val["rows"]:
    lx = by[str(r["code"])]
    r["close"], r["close_date"] = lx["close"], lx["date"]
for m in val.get("meta", []):
    if m.get("label") == "收盤價來源":
        m["value"] = f"Yahoo chart API 日收盤，{stamp} 自動更新"
new_px = {"rows": rows_out, "meta": [
    {"label": "來源", "value": f"Yahoo Finance 日收盤（query1.finance.yahoo.com/v8/finance/chart，.TW 上市、.TWO 上櫃），{stamp} 收盤後讀取"},
    {"label": "區間", "value": f"各公司基準報告的股價日到 {stamp}"}]}

same = old_px.get("rows") == rows_out
os.makedirs(OUT, exist_ok=True)
if same:  # keep the files byte for byte, so nothing needs uploading
    for src, n in ((PX, "prices.json"), (VAL, "valuations.json")):
        open(os.path.join(OUT, n), "wb").write(open(src, "rb").read())
else:
    with open(os.path.join(OUT, "prices.json"), "w", encoding="utf-8") as f:
        json.dump(new_px, f, ensure_ascii=False)
    with open(os.path.join(OUT, "valuations.json"), "w", encoding="utf-8") as f:
        json.dump(val, f, ensure_ascii=False, indent=1)
print(("SAME " if same else "CHANGED ") + last)
