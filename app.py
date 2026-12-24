import csv
import io
import math
import statistics
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from flask import Flask, jsonify, render_template, request

import db
import fetcher

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True
db.init_db()


def _start_date_for_range(rng: str) -> Optional[str]:
    today = datetime.now()
    rng = (rng or "1Y").upper()
    if rng == "1W":
        return (today - timedelta(days=8)).strftime("%Y-%m-%d")
    if rng == "1M":
        return (today - timedelta(days=31)).strftime("%Y-%m-%d")
    if rng == "3M":
        return (today - timedelta(days=92)).strftime("%Y-%m-%d")
    if rng == "6M":
        return (today - timedelta(days=183)).strftime("%Y-%m-%d")
    if rng == "YTD":
        return f"{today.year}-01-01"
    if rng == "1Y":
        return (today - timedelta(days=366)).strftime("%Y-%m-%d")
    if rng == "3Y":
        return (today - timedelta(days=365 * 3 + 1)).strftime("%Y-%m-%d")
    if rng == "5Y":
        return (today - timedelta(days=365 * 5 + 2)).strftime("%Y-%m-%d")
    if rng == "10Y":
        return (today - timedelta(days=365 * 10 + 3)).strftime("%Y-%m-%d")
    return None  # All


def _harmonic_weighted_pe(items: List[Dict[str, Any]], key: str) -> Optional[float]:
    """Finance-standard harmonic mean for portfolio P/E: sum(w_i) / sum(w_i / PE_i)."""
    w_sum = 0.0
    inv_sum = 0.0
    for it in items:
        pe = it.get(key)
        w = it.get("weight") or 0.0
        if pe and pe > 0 and w > 0:
            w_sum += w
            inv_sum += w / pe
    if w_sum > 0 and inv_sum > 0:
        return round(w_sum / inv_sum, 2)
    return None


def _weighted_avg(items: List[Dict[str, Any]], key: str) -> Optional[float]:
    w_sum = 0.0
    val_sum = 0.0
    for it in items:
        v = it.get(key)
        w = it.get("weight") or 0.0
        if v is not None and v > 0 and w > 0:
            w_sum += w
            val_sum += w * v
    if w_sum > 0:
        return round(val_sum / w_sum, 2)
    return None


def _compute_pe_stats(values: List[float], current: Optional[float]) -> Dict[str, Any]:
    clean = [v for v in values if v is not None and v > 0]
    if not clean:
        return {
            "median": None,
            "mean": None,
            "std": None,
            "min": None,
            "max": None,
            "percentile": None,
            "vs_median_pct": None,
        }
    med = statistics.median(clean)
    mean = statistics.mean(clean)
    std = statistics.stdev(clean) if len(clean) >= 2 else 0.0
    pct = None
    vs_med = None
    if current is not None and current > 0:
        below = sum(1 for v in clean if v <= current)
        pct = round((below / len(clean)) * 100)
        if med > 0:
            vs_med = round(((current / med) - 1.0) * 100.0, 1)
    return {
        "median": round(med, 2),
        "mean": round(mean, 2),
        "std": round(std, 2),
        "min": round(min(clean), 2),
        "max": round(max(clean), 2),
        "percentile": pct,
        "vs_median_pct": vs_med,
    }


@app.route("/")
def index():
    resp = app.make_response(render_template("index.html"))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@app.route("/api/overview")
def api_overview():
    holdings = db.get_holdings(active_only=True)
    three_yr_start = _start_date_for_range("3Y")
    revisions_map = db.get_all_eps_revisions()
    enriched = []

    for h in holdings:
        sym = h["ticker"]
        snap = db.get_latest_snapshot(sym) or {}
        hist_3y = db.get_history(sym, start_date=three_yr_start)
        tpe_vals = [r["trailing_pe"] for r in hist_3y if r.get("trailing_pe") is not None]
        fpe_count = sum(1 for r in hist_3y if r.get("forward_pe") is not None)
        stats_3y = _compute_pe_stats(tpe_vals, snap.get("trailing_pe"))

        custom_cagr = h.get("custom_cagr_3y")
        fwd_pe = snap.get("forward_pe")
        if custom_cagr is not None and custom_cagr > 0 and fwd_pe and fwd_pe > 0:
            eff_peg = round(fwd_pe / custom_cagr, 2)
            eff_peg_source = f"Your 3Y CAGR ({custom_cagr:.1f}%)"
        else:
            eff_peg = snap.get("peg_ratio")
            eff_peg_source = snap.get("peg_source")

        q_rows = db.get_quarterly_financials(sym, limit=8)
        latest_roic = next((r["roic_pct"] for r in reversed(q_rows) if r.get("roic_pct") is not None), None)
        latest_roe = next((r["roe_pct"] for r in reversed(q_rows) if r.get("roe_pct") is not None), None)
        latest_mult = next((r["roe_roic_multiple"] for r in reversed(q_rows) if r.get("roe_roic_multiple") is not None), None)

        # Compute TTM Free Cash Flow & TTM CapEx (converted to USD billions for cross-stock comparison)
        last4 = q_rows[-4:] if len(q_rows) >= 4 else q_rows
        ccy = (last4[-1].get("currency") if last4 else "USD") or "USD"
        fx_to_usd = 32.0 if ccy == "TWD" else 1.0
        fcf_vals = [r["free_cash_flow"] for r in last4 if r.get("free_cash_flow") is not None]
        capex_vals = [r["capex"] for r in last4 if r.get("capex") is not None]
        rev_vals = [r["revenue"] for r in last4 if r.get("revenue") is not None]
        ttm_fcf_usd_b = round((sum(fcf_vals) / fx_to_usd) / 1e9, 2) if len(fcf_vals) == 4 else None
        ttm_capex_usd_b = round((sum(capex_vals) / fx_to_usd) / 1e9, 2) if len(capex_vals) == 4 else None
        ttm_fcf_margin = (
            round((sum(fcf_vals) / sum(rev_vals)) * 100.0, 1)
            if len(fcf_vals) == 4 and len(rev_vals) == 4 and sum(rev_vals) > 0
            else None
        )
        mcap = snap.get("market_cap")
        fcf_yield_pct = (
            round(((sum(fcf_vals) / fx_to_usd) / mcap) * 100.0, 2)
            if len(fcf_vals) == 4 and mcap and mcap > 0
            else None
        )

        px = snap.get("price")
        fe_low = snap.get("forward_eps_low")
        fe_high = snap.get("forward_eps_high")
        fpe_conservative = round(px / fe_low, 2) if (px and fe_low and fe_low > 0) else None
        fpe_bull = round(px / fe_high, 2) if (px and fe_high and fe_high > 0) else None

        rev_info = revisions_map.get(sym) or {}

        enriched.append(
            {
                "ticker": sym,
                "name": h["name"],
                "shares": h["shares"],
                "weight": h["weight"],
                "pinned": h.get("pinned", 0),
                "custom_cagr_3y": custom_cagr,
                "date": snap.get("date"),
                "price": px,
                "trailing_pe": snap.get("trailing_pe"),
                "forward_pe": fwd_pe,
                "forward_pe_conservative": fpe_conservative,
                "forward_pe_bull": fpe_bull,
                "peg_ratio": eff_peg,
                "peg_source": eff_peg_source,
                "trailing_eps": snap.get("trailing_eps"),
                "forward_eps": snap.get("forward_eps"),
                "forward_eps_low": fe_low,
                "forward_eps_high": fe_high,
                "consensus_sources": snap.get("consensus_sources"),
                "eps_growth_pct": snap.get("eps_growth_pct"),
                "eps_rev_7d_pct": rev_info.get("rev_7d_pct"),
                "eps_rev_30d_pct": rev_info.get("rev_30d_pct"),
                "eps_rev_60d_pct": rev_info.get("rev_60d_pct"),
                "eps_rev_90d_pct": rev_info.get("rev_90d_pct"),
                "eps_revision": rev_info if rev_info else None,
                "roic_pct": latest_roic,
                "roe_pct": latest_roe,
                "roe_roic_multiple": latest_mult,
                "ttm_fcf_usd_b": ttm_fcf_usd_b,
                "ttm_capex_usd_b": ttm_capex_usd_b,
                "ttm_fcf_margin_pct": ttm_fcf_margin,
                "fcf_yield_pct": fcf_yield_pct,
                "median_3y": stats_3y["median"],
                "percentile_3y": stats_3y["percentile"],
                "vs_median_pct": stats_3y["vs_median_pct"],
                "history_points": len(tpe_vals),
                "forward_pe_points": fpe_count,
            }
        )

    w_fwd_pe = _harmonic_weighted_pe(enriched, "forward_pe")
    w_trl_pe = _harmonic_weighted_pe(enriched, "trailing_pe")
    w_peg = _weighted_avg(enriched, "peg_ratio")
    w_roic = _weighted_avg(enriched, "roic_pct")
    w_roe = _weighted_avg(enriched, "roe_pct")
    fwd_ey = round(100.0 / w_fwd_pe, 2) if w_fwd_pe and w_fwd_pe > 0 else None
    total_w = round(sum((h.get("weight") or 0.0) for h in enriched), 1)

    # Compute Portfolio Blended 5-Year Historical P/E Percentile & Median
    five_yr_start = _start_date_for_range("5Y")
    p_by_date: Dict[str, Dict[str, float]] = {}
    for h in holdings:
        w = h.get("weight") or 0.0
        if w <= 0:
            continue
        for r in db.get_history(h["ticker"], start_date=five_yr_start):
            tpe = r.get("trailing_pe")
            if tpe and tpe > 0:
                b = p_by_date.setdefault(r["date"], {"w": 0.0, "inv": 0.0})
                b["w"] += w
                b["inv"] += w / tpe
    min_cov = total_w * 0.5
    p_5y_vals = [
        round(b["w"] / b["inv"], 2)
        for d, b in sorted(p_by_date.items())
        if b["w"] >= min_cov and b["inv"] > 0
    ]
    p_5y_stats = _compute_pe_stats(p_5y_vals, w_trl_pe)

    return jsonify(
        {
            "last_refreshed": db.get_meta("last_refreshed"),
            "forward_pe_days_logged": db.get_forward_pe_days_count(),
            "portfolio_summary": {
                "weighted_forward_pe": w_fwd_pe,
                "weighted_trailing_pe": w_trl_pe,
                "weighted_peg": w_peg,
                "weighted_roic_pct": w_roic,
                "weighted_roe_pct": w_roe,
                "forward_earnings_yield_pct": fwd_ey,
                "portfolio_5y_median": p_5y_stats["median"],
                "portfolio_5y_percentile": p_5y_stats["percentile"],
                "portfolio_5y_vs_median_pct": p_5y_stats["vs_median_pct"],
                "total_weight_covered": total_w,
                "holdings_count": len(enriched),
            },
            "holdings": enriched,
        }
    )


@app.route("/api/history/<ticker>")
def api_history(ticker: str):
    sym = ticker.strip().upper()
    rng = request.args.get("range", "3Y").upper()
    custom_start = (request.args.get("start") or "").strip()
    custom_end = (request.args.get("end") or "").strip()
    start_date = custom_start if custom_start else _start_date_for_range(rng)

    if sym == "PORTFOLIO":
        holdings = db.get_holdings(active_only=True)
        # Aggregate daily harmonic-weighted Trailing P/E and Forward P/E across holdings
        by_date: Dict[str, Dict[str, Any]] = {}
        for h in holdings:
            w = h.get("weight") or 0.0
            if w <= 0:
                continue
            rows = db.get_history(h["ticker"], start_date=start_date)
            for r in rows:
                d = r["date"]
                if custom_end and d > custom_end:
                    continue
                bucket = by_date.setdefault(
                    d,
                    {"t_w": 0.0, "t_inv": 0.0, "f_w": 0.0, "f_inv": 0.0},
                )
                if r.get("trailing_pe") and r["trailing_pe"] > 0:
                    bucket["t_w"] += w
                    bucket["t_inv"] += w / r["trailing_pe"]
                if r.get("forward_pe") and r["forward_pe"] > 0:
                    bucket["f_w"] += w
                    bucket["f_inv"] += w / r["forward_pe"]

        sorted_dates = sorted(by_date.keys())
        total_w = sum((h.get("weight") or 0.0) for h in holdings)
        min_coverage = total_w * 0.5  # Require at least 50% of portfolio weight

        dates, t_pes, f_pes = [], [], []
        for d in sorted_dates:
            b = by_date[d]
            t_val = round(b["t_w"] / b["t_inv"], 2) if b["t_w"] >= min_coverage and b["t_inv"] > 0 else None
            f_val = round(b["f_w"] / b["f_inv"], 2) if b["f_w"] >= min_coverage and b["f_inv"] > 0 else None
            if t_val is not None or f_val is not None:
                dates.append(d)
                t_pes.append(t_val)
                f_pes.append(f_val)

        cur_t = next((v for v in reversed(t_pes) if v is not None), None)
        stats = _compute_pe_stats([v for v in t_pes if v is not None], cur_t)
        return jsonify(
            {
                "ticker": "PORTFOLIO",
                "name": "Core 8 Portfolio (Harmonic Weighted)",
                "range": rng,
                "dates": dates,
                "trailing_pe": t_pes,
                "forward_pe": f_pes,
                "prices": [],
                "stats": stats,
            }
        )

    rows = db.get_history(sym, start_date=start_date)
    if custom_end:
        rows = [r for r in rows if r["date"] <= custom_end]
    dates = [r["date"] for r in rows]
    t_pes = [r["trailing_pe"] for r in rows]
    f_pes = [r["forward_pe"] for r in rows]
    prices = [r["price"] for r in rows]
    t_eps = [r["trailing_eps"] for r in rows]
    f_eps = [r["forward_eps"] for r in rows]

    cur_t = next((v for v in reversed(t_pes) if v is not None), None)
    stats = _compute_pe_stats([v for v in t_pes if v is not None], cur_t)

    holding = next((h for h in db.get_holdings(active_only=False) if h["ticker"] == sym), None)
    return jsonify(
        {
            "ticker": sym,
            "name": holding["name"] if holding else sym,
            "range": rng,
            "dates": dates,
            "trailing_pe": t_pes,
            "forward_pe": f_pes,
            "prices": prices,
            "trailing_eps": t_eps,
            "forward_eps": f_eps,
            "stats": stats,
        }
    )


@app.route("/api/fundamentals/<ticker>")
def api_fundamentals(ticker: str):
    sym = ticker.strip().upper()
    rows = db.get_quarterly_financials(sym, limit=28)
    holding = next((h for h in db.get_holdings(active_only=False) if h["ticker"] == sym), None)
    return jsonify(
        {
            "ticker": sym,
            "name": holding["name"] if holding else sym,
            "quarters": rows,
        }
    )


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    payload = request.get_json(silent=True) or {}
    backfill = bool(payload.get("backfill", False))
    years = int(payload.get("years", 5))
    res = fetcher.refresh_all(backfill=backfill, years=years)
    return jsonify(res)


@app.route("/api/holdings", methods=["POST"])
def api_add_holding():
    payload = request.get_json(force=True)
    ticker = (payload.get("ticker") or "").strip().upper()
    if not ticker:
        return jsonify({"error": "Ticker is required"}), 400
    shares = float(payload.get("shares") or 0)
    weight = float(payload.get("weight") or 0)

    try:
        res = fetcher.fetch_all_for_ticker(ticker, weight=weight, shares=shares, pinned=1, years=10, use_alphavantage=True)
        return jsonify({"status": "ok", **res})
    except Exception as exc:
        return jsonify({"status": "added_with_warning", "ticker": ticker, "warning": str(exc)})


@app.route("/api/holdings/<ticker>", methods=["DELETE"])
def api_delete_holding(ticker: str):
    db.remove_holding(ticker)
    return jsonify({"status": "ok", "ticker": ticker.upper()})


@app.route("/api/holdings/<ticker>/cagr", methods=["POST"])
def api_set_cagr(ticker: str):
    payload = request.get_json(force=True)
    raw = payload.get("custom_cagr_3y")
    if raw is None or str(raw).strip() == "":
        db.set_custom_cagr(ticker, None)
        return jsonify({"status": "ok", "ticker": ticker.upper(), "custom_cagr_3y": None})
    try:
        val = float(raw)
        if val <= 0 or val > 500:
            return jsonify({"error": "CAGR must be between 0.1 and 500"}), 400
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid number"}), 400
    db.set_custom_cagr(ticker, round(val, 1))
    return jsonify({"status": "ok", "ticker": ticker.upper(), "custom_cagr_3y": round(val, 1)})


@app.route("/api/import-csv", methods=["POST"])
def api_import_csv():
    """Import historical Forward P/E (and optional Trailing P/E, PEG) from CSV.
    Accepts columns: date, [ticker], forward_pe, [trailing_pe], [peg_ratio].
    """
    payload = request.get_json(force=True)
    csv_text = (payload.get("csv") or "").strip()
    default_ticker = (payload.get("ticker") or "").strip().upper()

    if not csv_text:
        return jsonify({"error": "CSV content is empty"}), 400

    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        return jsonify({"error": "Invalid CSV header"}), 400

    # Normalize header keys
    rows_to_upsert = []
    for raw in reader:
        norm = {k.strip().lower(): (v.strip() if isinstance(v, str) else v) for k, v in raw.items() if k}
        dt = norm.get("date")
        sym = (norm.get("ticker") or norm.get("symbol") or default_ticker).upper()
        if not dt or not sym:
            continue

        def _num(key: str) -> Optional[float]:
            v = norm.get(key)
            if not v:
                return None
            try:
                f = float(v)
                return None if math.isnan(f) else round(f, 2)
            except ValueError:
                return None

        fpe = _num("forward_pe") or _num("fwd_pe") or _num("forward p/e")
        tpe = _num("trailing_pe") or _num("pe") or _num("trailing p/e")
        peg = _num("peg_ratio") or _num("peg")

        if fpe is None and tpe is None and peg is None:
            continue

        rows_to_upsert.append(
            {
                "ticker": sym,
                "date": dt[:10],
                "price": None,
                "trailing_eps": None,
                "forward_eps": None,
                "trailing_pe": tpe,
                "forward_pe": fpe,
                "peg_ratio": peg,
                "peg_source": "CSV import" if peg is not None else None,
                "eps_growth_pct": None,
                "market_cap": None,
                "data_source": "csv_import",
            }
        )

    count = db.bulk_upsert_valuations(rows_to_upsert)
    return jsonify({"status": "ok", "imported_rows": count})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5055, debug=False)
