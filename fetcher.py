import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests
import yfinance as yf

import db


def _safe_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
        if pd.isna(f) or f in (float("inf"), float("-inf")):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _get_consensus_growth_pct(t: yf.Ticker) -> Optional[float]:
    """Return apples-to-apples Non-GAAP consensus EPS growth (+1y vs 0y) in percent."""
    try:
        ee = t.earnings_estimate
        if ee is not None and not ee.empty and "+1y" in ee.index:
            g = _safe_float(ee.loc["+1y", "growth"])
            if g is not None:
                return round(g * 100.0, 1)
            avg_1y = _safe_float(ee.loc["+1y", "avg"])
            avg_0y = _safe_float(ee.loc["0y", "avg"]) if "0y" in ee.index else None
            if avg_1y and avg_0y and avg_0y > 0:
                return round(((avg_1y / avg_0y) - 1.0) * 100.0, 1)
    except Exception:
        pass
    return None


def _compute_peg(
    t: yf.Ticker,
    info: Dict[str, Any],
    forward_pe: Optional[float],
    trailing_eps: Optional[float],
    forward_eps: Optional[float],
) -> Tuple[Optional[float], Optional[str], Optional[float]]:
    """Return (peg_ratio, peg_source, consensus_eps_growth_pct).
    Uses apples-to-apples Non-GAAP consensus: Forward P/E (+1y) divided by Consensus EPS Growth (+1y vs 0y).
    """
    cons_growth_pct = _get_consensus_growth_pct(t)
    if cons_growth_pct is not None:
        if forward_pe and forward_pe > 0 and cons_growth_pct >= 1.0:
            calc_peg = forward_pe / cons_growth_pct
            if 0 < calc_peg < 200:
                return round(calc_peg, 2), "Cons. 1Y (+1y vs 0y)", cons_growth_pct
        return None, None, cons_growth_pct

    # Fallback only when Yahoo earnings_estimate table is unavailable
    eps_growth_pct: Optional[float] = None
    if trailing_eps and forward_eps and trailing_eps > 0 and forward_eps > 0:
        eps_growth_pct = round(((forward_eps / trailing_eps) - 1.0) * 100.0, 1)
    else:
        eg = _safe_float(info.get("earningsGrowth"))
        if eg is not None:
            eps_growth_pct = round(eg * 100.0, 1)

    if forward_pe and forward_pe > 0 and eps_growth_pct and eps_growth_pct >= 1.0:
        calc_peg = forward_pe / eps_growth_pct
        if 0 < calc_peg < 200:
            return round(calc_peg, 2), "Calc (Fwd P/E ÷ EPS Gr)", eps_growth_pct

    return None, None, eps_growth_pct


def fetch_snapshot(ticker: str) -> Dict[str, Any]:
    """Fetch current valuation snapshot (price, Trailing P/E, Forward P/E, PEG) from Yahoo Finance."""
    ticker = ticker.strip().upper()
    t = yf.Ticker(ticker)
    info = t.info or {}

    # Determine latest US market trading date
    recent = t.history(period="5d", auto_adjust=False)
    if recent is not None and not recent.empty:
        latest_date = recent.index[-1].strftime("%Y-%m-%d")
        hist_close = _safe_float(recent["Close"].iloc[-1])
    else:
        latest_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        hist_close = None

    price = (
        _safe_float(info.get("currentPrice"))
        or _safe_float(info.get("regularMarketPrice"))
        or hist_close
        or _safe_float(info.get("previousClose"))
    )

    # Non-GAAP TTM EPS = sum of latest 4 quarterly Reported EPS (Street / Non-GAAP operating basis)
    # Matches both Forward Consensus EPS (Non-GAAP) and the 5-year historical backfill series.
    q_eps = _extract_quarterly_eps_series(t, ticker=ticker)
    if len(q_eps) >= 4:
        trailing_eps = _safe_float(q_eps.tail(4).sum())
    else:
        trailing_eps = _safe_float(info.get("trailingEps"))

    forward_eps = _safe_float(info.get("forwardEps"))

    trailing_pe = None
    if price and trailing_eps and trailing_eps > 0:
        trailing_pe = price / trailing_eps
    elif _safe_float(info.get("trailingPE")):
        trailing_pe = _safe_float(info.get("trailingPE"))

    forward_pe = None
    if price and forward_eps and forward_eps > 0:
        forward_pe = price / forward_eps
    elif _safe_float(info.get("forwardPE")):
        forward_pe = _safe_float(info.get("forwardPE"))

    peg_ratio, peg_source, eps_growth_pct = _compute_peg(t, info, forward_pe, trailing_eps, forward_eps)
    market_cap = _safe_float(info.get("marketCap"))

    # Update company name if we got a better one
    long_name = info.get("shortName") or info.get("longName")

    row = {
        "ticker": ticker,
        "date": latest_date,
        "price": round(price, 2) if price is not None else None,
        "trailing_eps": round(trailing_eps, 4) if trailing_eps is not None else None,
        "forward_eps": round(forward_eps, 4) if forward_eps is not None else None,
        "trailing_pe": round(trailing_pe, 2) if trailing_pe is not None and 0 < trailing_pe < 2000 else None,
        "forward_pe": round(forward_pe, 2) if forward_pe is not None and 0 < forward_pe < 2000 else None,
        "peg_ratio": peg_ratio,
        "peg_source": peg_source,
        "eps_growth_pct": eps_growth_pct,
        "market_cap": market_cap,
        "data_source": "yfinance",
    }

    db.upsert_daily_valuation(row, preserve_existing_forward=False)
    return {"row": row, "name": long_name}


def _extract_quarterly_eps_alphavantage(ticker: str) -> pd.Series:
    """Fallback: fetch historical Non-GAAP quarterly reportedEPS from Alpha Vantage (free EARNINGS endpoint).
    Requires ALPHA_VANTAGE_API_KEY env var.
    """
    api_key = os.environ.get("ALPHA_VANTAGE_API_KEY", "").strip()
    if not api_key:
        return pd.Series(dtype=float)
    try:
        resp = requests.get(
            "https://www.alphavantage.co/query",
            params={"function": "EARNINGS", "symbol": ticker, "apikey": api_key},
            timeout=15,
        )
        data = resp.json()
        quarters = data.get("quarterlyEarnings") or []
        dates, vals = [], []
        for q in quarters:
            dt_str = q.get("reportedDate") or q.get("fiscalDateEnding")
            val = _safe_float(q.get("reportedEPS"))
            if dt_str and val is not None:
                dates.append(pd.to_datetime(dt_str))
                vals.append(val)
        if len(vals) >= 4:
            s = pd.Series(vals, index=pd.DatetimeIndex(dates), name="eps").sort_index()
            return s[~s.index.duplicated(keep="last")]
    except Exception:
        pass
    return pd.Series(dtype=float)


def _extract_quarterly_eps_series(t: yf.Ticker, ticker: str = "", prefer_long_history: bool = False) -> pd.Series:
    """Extract historical quarterly Non-GAAP Reported EPS (in trading currency USD) indexed by report date.
    When prefer_long_history=True and ALPHA_VANTAGE_API_KEY is set, uses Alpha Vantage EARNINGS (10-25Y)
    merged with Yahoo Finance's latest quarters for maximum depth and freshness.
    """
    av_series = pd.Series(dtype=float)
    if prefer_long_history and ticker and os.environ.get("ALPHA_VANTAGE_API_KEY", "").strip():
        av_series = _extract_quarterly_eps_alphavantage(ticker)
        time.sleep(1.2)  # Respect Alpha Vantage free-tier per-second rate limit

    yh_series = pd.Series(dtype=float)
    try:
        ed = t.get_earnings_dates(limit=32)
    except Exception:
        ed = None

    if ed is not None and not ed.empty and "Reported EPS" in ed.columns:
        df = ed[["Reported EPS"]].dropna().copy()
        if not df.empty:
            idx = pd.to_datetime(df.index).tz_localize(None).normalize()
            df.index = idx
            df = df.sort_index()
            df = df[~df.index.duplicated(keep="last")]
            cleaned_dates = []
            cleaned_vals = []
            for dt, val in df["Reported EPS"].items():
                fval = _safe_float(val)
                if fval is None:
                    continue
                if cleaned_dates and (dt - cleaned_dates[-1]).days < 45:
                    cleaned_dates[-1] = dt
                    cleaned_vals[-1] = fval
                else:
                    cleaned_dates.append(dt)
                    cleaned_vals.append(fval)
            if len(cleaned_vals) >= 4:
                yh_series = pd.Series(cleaned_vals, index=pd.DatetimeIndex(cleaned_dates), name="eps")

    if not av_series.empty and not yh_series.empty:
        # Use Alpha Vantage for older history before Yahoo's earliest quarter, Yahoo for recent quarters
        cutoff = yh_series.index.min() - pd.Timedelta(days=45)
        older = av_series[av_series.index < cutoff]
        combined = pd.concat([older, yh_series]).sort_index()
        return combined[~combined.index.duplicated(keep="last")]
    if not av_series.empty:
        return av_series
    if not yh_series.empty:
        return yh_series
    if ticker:
        return _extract_quarterly_eps_alphavantage(ticker)
    return pd.Series(dtype=float)


def backfill_trailing_pe(ticker: str, years: int = 10) -> int:
    """Backfill daily historical Trailing P/E over the past `years` years.
    Uses split-adjusted daily close prices divided by rolling 4-quarter Reported EPS (in USD).
    Preserves any existing forward_pe / peg_ratio values already in SQLite.
    """
    ticker = ticker.strip().upper()
    t = yf.Ticker(ticker)

    # 1. Daily close prices (split-adjusted, not dividend-adjusted)
    hist = t.history(period=f"{years}y", auto_adjust=False)
    if hist is None or hist.empty:
        return 0

    prices = hist["Close"].dropna().copy()
    prices.index = pd.to_datetime(prices.index).tz_localize(None).normalize()
    prices = prices[~prices.index.duplicated(keep="last")].sort_index()

    # 2. Quarterly EPS -> rolling 4-quarter TTM EPS
    q_eps = _extract_quarterly_eps_series(t, ticker=ticker, prefer_long_history=(years > 5))
    ttm_eps_series = q_eps.rolling(4).sum().dropna() if len(q_eps) >= 4 else pd.Series(dtype=float)

    rows: List[Dict[str, Any]] = []
    if not ttm_eps_series.empty:
        # Align TTM EPS forward onto every trading day (as-of join: no look-ahead bias)
        aligned_eps = ttm_eps_series.reindex(prices.index.union(ttm_eps_series.index)).ffill().reindex(prices.index)
    else:
        aligned_eps = pd.Series(index=prices.index, dtype=float)

    for dt, close_px in prices.items():
        px = _safe_float(close_px)
        eps = _safe_float(aligned_eps.loc[dt]) if dt in aligned_eps.index else None
        pe: Optional[float] = None
        if px is not None and eps is not None and eps > 0:
            raw_pe = px / eps
            if 0 < raw_pe <= 800:
                pe = round(raw_pe, 2)

        rows.append(
            {
                "ticker": ticker,
                "date": dt.strftime("%Y-%m-%d"),
                "price": round(px, 2) if px is not None else None,
                "trailing_eps": round(eps, 4) if eps is not None else None,
                "forward_eps": None,
                "trailing_pe": pe,
                "forward_pe": None,
                "peg_ratio": None,
                "peg_source": None,
                "eps_growth_pct": None,
                "market_cap": None,
                "data_source": "yfinance_backfill",
            }
        )

    return db.bulk_upsert_valuations(rows)


def refresh_all(backfill: bool = False, years: int = 5) -> Dict[str, Any]:
    """Refresh all active holdings. If backfill=True, also backfill 3-5Y Trailing P/E."""
    db.init_db()
    holdings = db.get_holdings(active_only=True)
    results = []
    errors = []

    for h in holdings:
        sym = h["ticker"]
        try:
            backfilled = 0
            if backfill:
                backfilled = backfill_trailing_pe(sym, years=years)
            snap = fetch_snapshot(sym)
            results.append(
                {
                    "ticker": sym,
                    "backfilled_days": backfilled,
                    "snapshot": snap["row"],
                }
            )
        except Exception as exc:
            errors.append({"ticker": sym, "error": str(exc)})

    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M")
    db.set_meta("last_refreshed", now_iso)
    return {
        "refreshed_at": now_iso,
        "count": len(results),
        "results": results,
        "errors": errors,
    }


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Fetch valuation data for holdings.")
    parser.add_argument("--backfill", action="store_true", help="Backfill 5Y historical Trailing P/E")
    parser.add_argument("--years", type=int, default=10, help="Years of history to backfill (default: 10)")
    args = parser.parse_args()

    out = refresh_all(backfill=args.backfill, years=args.years)
    print(json.dumps(out, indent=2))
