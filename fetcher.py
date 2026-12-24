import os
import re
import statistics
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests
import yfinance as yf

import db

_BROWSER_HDRS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}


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


def _ntm_weight_for_fy1(next_fy_end_ts: Optional[Any], fy1_date_str: Optional[str] = None) -> float:
    """Return fraction m in [0.0, 1.0] of the current fiscal year (0y / FY1) remaining in the next 12 months.
    NTM EPS = m * FY1_EPS + (1 - m) * FY2_EPS.
    Ensures every stock (whether Oct FY-end like AVGO, Jun like MSFT, Jan like NVDA, or Dec like GOOG)
    uses the exact same 12-month forward window.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    fy1_end = None
    if fy1_date_str:
        try:
            fy1_end = datetime.strptime(fy1_date_str[:10], "%Y-%m-%d")
        except ValueError:
            fy1_end = None
    if fy1_end is None and next_fy_end_ts is not None:
        try:
            fy1_end = datetime.fromtimestamp(float(next_fy_end_ts), tz=timezone.utc).replace(tzinfo=None)
        except (TypeError, ValueError, OSError):
            fy1_end = None
    if fy1_end is None:
        return 0.0  # Fallback to FY2 (+1y) if fiscal year end is unknown

    days_left = (fy1_end - now).days
    # If fy1_end is > 365 days out, roll back 1 year; if already passed, clamp to 0
    while days_left > 370:
        days_left -= 365
    if days_left <= 0:
        return 0.0
    return max(0.0, min(1.0, days_left / 365.0))


def _fetch_stockanalysis_eps(ticker: str) -> Dict[str, Any]:
    """Fetch FY1 (avg/low/high + fiscal end date) and FY2 (avg) EPS consensus from StockAnalysis.com (S&P Global)."""
    out: Dict[str, Any] = {}
    try:
        resp = requests.get(
            f"https://stockanalysis.com/stocks/{ticker.lower()}/forecast/",
            headers=_BROWSER_HDRS,
            timeout=10,
        )
        if resp.status_code != 200:
            return out
        html = resp.text
        m_fy1 = re.search(
            r'eps:\{"(\d{4}-\d{2}-\d{2})":\{[^}]*?avg:(-?[\d.]+),low:(-?[\d.]+),high:(-?[\d.]+)\}',
            html,
        )
        if m_fy1:
            out["fy1_date"] = m_fy1.group(1)
            out["fy1_avg"] = _safe_float(m_fy1.group(2))
            out["fy1_low"] = _safe_float(m_fy1.group(3))
            out["fy1_high"] = _safe_float(m_fy1.group(4))
        m_next = re.search(r'epsNext:\{last:(-?[\d.]+),this:(-?[\d.]+),growth:(-?[\d.]+)\}', html)
        if m_next:
            out["fy2_avg"] = _safe_float(m_next.group(2))
    except Exception:
        pass
    return out


def _fetch_zacks_fy1_eps(ticker: str) -> Optional[float]:
    """Fetch FY1 consensus Mean EPS from Zacks quote feed (last price / pe_f1)."""
    try:
        resp = requests.get(
            f"https://quote-feed.zacks.com/index?t={ticker.upper()}",
            headers=_BROWSER_HDRS,
            timeout=10,
        )
        if resp.status_code != 200:
            return None
        d = resp.json().get(ticker.upper()) or {}
        pe_f1 = _safe_float(d.get("pe_f1"))
        last_px = _safe_float(d.get("last"))
        if pe_f1 and pe_f1 > 0 and last_px and last_px > 0:
            return last_px / pe_f1
    except Exception:
        pass
    return None


def _compute_multi_platform_ntm_eps(
    ticker: str,
    t: yf.Ticker,
    info: Dict[str, Any],
) -> Dict[str, Any]:
    """Compute true rolling NTM (Next 12 Months) Forward EPS across multiple independent platforms:
      1. Yahoo Finance (LSEG / Refinitiv I/B/E/S)
      2. StockAnalysis.com (S&P Global / Finnhub)
      3. Zacks Consensus (quote-feed.zacks.com)
    Returns cross-platform Median of Mean, Median of Low, Median of High, and source list.
    """
    sa = _fetch_stockanalysis_eps(ticker)
    zacks_fy1 = _fetch_zacks_fy1_eps(ticker)

    m = _ntm_weight_for_fy1(info.get("nextFiscalYearEnd"), fy1_date_str=sa.get("fy1_date"))

    yh_0y_avg = yh_0y_low = yh_0y_high = None
    yh_1y_avg = yh_1y_low = yh_1y_high = None
    try:
        ee = t.earnings_estimate
        if ee is not None and not ee.empty:
            if "0y" in ee.index:
                yh_0y_avg = _safe_float(ee.loc["0y", "avg"])
                yh_0y_low = _safe_float(ee.loc["0y", "low"])
                yh_0y_high = _safe_float(ee.loc["0y", "high"])
                # Guard against stale Yahoo low/high (e.g. AVGO 0y low/high from prior fiscal year)
                if yh_0y_avg and yh_0y_low and yh_0y_low > yh_0y_avg:
                    yh_0y_low = None
                if yh_0y_avg and yh_0y_high and yh_0y_high < yh_0y_avg:
                    yh_0y_high = None
                if yh_0y_avg and yh_0y_low and yh_0y_high and (yh_0y_high < yh_0y_avg or yh_0y_low < yh_0y_avg * 0.4):
                    yh_0y_low = yh_0y_high = None
            if "+1y" in ee.index:
                yh_1y_avg = _safe_float(ee.loc["+1y", "avg"])
                yh_1y_low = _safe_float(ee.loc["+1y", "low"])
                yh_1y_high = _safe_float(ee.loc["+1y", "high"])
                if yh_1y_avg and yh_1y_low and yh_1y_low > yh_1y_avg:
                    yh_1y_low = None
                if yh_1y_avg and yh_1y_high and yh_1y_high < yh_1y_avg:
                    yh_1y_high = None
    except Exception:
        pass

    means: List[float] = []
    lows: List[float] = []
    highs: List[float] = []
    sources: List[str] = []

    # 1. Yahoo Finance (LSEG) NTM
    if yh_0y_avg is not None and yh_1y_avg is not None:
        means.append(m * yh_0y_avg + (1.0 - m) * yh_1y_avg)
        sources.append("Yahoo/LSEG")
    elif yh_1y_avg is not None:
        means.append(yh_1y_avg)
        sources.append("Yahoo/LSEG")

    if yh_0y_low is not None and yh_1y_low is not None:
        lows.append(m * yh_0y_low + (1.0 - m) * yh_1y_low)
    elif yh_1y_low is not None and m < 0.25:
        lows.append(yh_1y_low)

    if yh_0y_high is not None and yh_1y_high is not None:
        highs.append(m * yh_0y_high + (1.0 - m) * yh_1y_high)
    elif yh_1y_high is not None and m < 0.25:
        highs.append(yh_1y_high)

    # Reference USD trading-currency anchor from Yahoo Finance (prevents foreign-currency ADR
    # contamination like TWD EPS on StockAnalysis for TSM or EUR EPS for ASML)
    usd_anchor = yh_1y_avg or yh_0y_avg or _safe_float(info.get("forwardEps"))

    def _plausible_usd(val: Optional[float]) -> bool:
        if val is None or val <= 0:
            return False
        if usd_anchor and usd_anchor > 0:
            return (usd_anchor * 0.35) <= val <= (usd_anchor * 2.5)
        return True

    # 2. StockAnalysis (S&P Global) NTM
    sa_fy1 = sa.get("fy1_avg")
    sa_fy2 = sa.get("fy2_avg") or yh_1y_avg
    if _plausible_usd(sa_fy1) and _plausible_usd(sa_fy2):
        means.append(m * sa_fy1 + (1.0 - m) * sa_fy2)
        sources.append("StockAnalysis/S&P")
        sa_fy1_low = sa.get("fy1_low")
        sa_fy1_high = sa.get("fy1_high")
        if _plausible_usd(sa_fy1_low) and sa_fy1 > 0:
            fy2_low = yh_1y_low if yh_1y_low is not None else (sa_fy2 * (sa_fy1_low / sa_fy1))
            lows.append(m * sa_fy1_low + (1.0 - m) * fy2_low)
        if _plausible_usd(sa_fy1_high) and sa_fy1 > 0:
            fy2_high = yh_1y_high if yh_1y_high is not None else (sa_fy2 * (sa_fy1_high / sa_fy1))
            highs.append(m * sa_fy1_high + (1.0 - m) * fy2_high)

    # 3. Zacks Consensus NTM (blend Zacks FY1 with consensus FY2)
    ref_fy2 = (sa_fy2 if _plausible_usd(sa_fy2) else None) or yh_1y_avg
    if _plausible_usd(zacks_fy1) and ref_fy2 is not None and m > 0.05:
        means.append(m * zacks_fy1 + (1.0 - m) * ref_fy2)
        sources.append("Zacks")
    elif _plausible_usd(zacks_fy1) and ref_fy2 is None:
        means.append(zacks_fy1)
        sources.append("Zacks")

    med_mean = round(statistics.median(means), 4) if means else _safe_float(info.get("forwardEps"))
    med_low = round(statistics.median(lows), 4) if lows else None
    med_high = round(statistics.median(highs), 4) if highs else None

    return {
        "ntm_mean": med_mean,
        "ntm_low": med_low,
        "ntm_high": med_high,
        "fy1_weight": round(m, 4),
        "sources": ", ".join(sources) if sources else "Yahoo/LSEG",
    }


def fetch_eps_revisions(
    ticker: str,
    t: Optional[yf.Ticker] = None,
    info: Optional[Dict[str, Any]] = None,
    fy1_weight: Optional[float] = None,
    as_of_date: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch 7d / 30d / 60d / 90d consensus NTM EPS revisions from Yahoo Finance eps_trend.
    Holds the current FY1/FY2 weight `m` constant across all 5 horizons so revision % measures
    pure analyst estimate changes without calendar roll-forward distortion.
    """
    ticker = ticker.strip().upper()
    t = t or yf.Ticker(ticker)
    info = info if info is not None else (t.info or {})
    m = fy1_weight if fy1_weight is not None else _ntm_weight_for_fy1(info.get("nextFiscalYearEnd"))

    try:
        et = t.eps_trend
    except Exception:
        et = None
    if et is None or et.empty:
        return None

    def _ntm_at(col: str) -> Optional[float]:
        if col not in et.columns:
            return None
        v0 = _safe_float(et.loc["0y", col]) if "0y" in et.index else None
        v1 = _safe_float(et.loc["+1y", col]) if "+1y" in et.index else None
        if v0 is not None and v1 is not None:
            return round(m * v0 + (1.0 - m) * v1, 4)
        if v1 is not None:
            return round(v1, 4)
        return round(v0, 4) if v0 is not None else None

    ntm_cur = _ntm_at("current")
    ntm_7d = _ntm_at("7daysAgo")
    ntm_30d = _ntm_at("30daysAgo")
    ntm_60d = _ntm_at("60daysAgo")
    ntm_90d = _ntm_at("90daysAgo")

    def _pct(base: Optional[float]) -> Optional[float]:
        if ntm_cur is not None and base is not None and base > 0:
            return round(((ntm_cur / base) - 1.0) * 100.0, 2)
        return None

    row = {
        "ticker": ticker,
        "as_of_date": as_of_date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "ntm_cur": ntm_cur,
        "ntm_7d": ntm_7d,
        "ntm_30d": ntm_30d,
        "ntm_60d": ntm_60d,
        "ntm_90d": ntm_90d,
        "rev_7d_pct": _pct(ntm_7d),
        "rev_30d_pct": _pct(ntm_30d),
        "rev_60d_pct": _pct(ntm_60d),
        "rev_90d_pct": _pct(ntm_90d),
    }
    db.upsert_eps_revision(row)
    return row


def fetch_snapshot(ticker: str) -> Dict[str, Any]:
    """Fetch current valuation snapshot (price, Non-GAAP Trailing P/E, Multi-Platform NTM Forward P/E, PEG)."""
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
    q_eps = _extract_quarterly_eps_series(t, ticker=ticker)
    if len(q_eps) >= 4:
        trailing_eps = _safe_float(q_eps.tail(4).sum())
    else:
        trailing_eps = _safe_float(info.get("trailingEps"))

    # True rolling NTM (Next 12 Months) Multi-Platform Median EPS (Mean, Low, High)
    mp = _compute_multi_platform_ntm_eps(ticker, t, info)
    forward_eps = mp["ntm_mean"]
    forward_eps_low = mp["ntm_low"]
    forward_eps_high = mp["ntm_high"]
    consensus_sources = mp["sources"]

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
        "forward_eps_low": round(forward_eps_low, 4) if forward_eps_low is not None else None,
        "forward_eps_high": round(forward_eps_high, 4) if forward_eps_high is not None else None,
        "consensus_sources": consensus_sources,
        "trailing_pe": round(trailing_pe, 2) if trailing_pe is not None and 0 < trailing_pe < 2000 else None,
        "forward_pe": round(forward_pe, 2) if forward_pe is not None and 0 < forward_pe < 2000 else None,
        "peg_ratio": peg_ratio,
        "peg_source": peg_source,
        "eps_growth_pct": eps_growth_pct,
        "market_cap": market_cap,
        "data_source": "multi_platform_ntm",
    }

    db.upsert_daily_valuation(row, preserve_existing_forward=False)
    fetch_eps_revisions(ticker, t=t, info=info, fy1_weight=mp.get("fy1_weight"), as_of_date=latest_date)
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


def _first_present(df: pd.DataFrame, col: Any, keys: List[str]) -> Optional[float]:
    for k in keys:
        if k in df.index:
            v = _safe_float(df.loc[k, col])
            if v is not None:
                return v
    return None


def fetch_quarterly_financials(ticker: str, use_alphavantage: bool = False) -> int:
    """Fetch quarterly Revenue, Revenue YoY (%), Gross/Operating/Net Margins (%),
    plus rolling TTM ROIC (%), TTM ROE (%), and ROE/ROIC multiple (x).
    - When use_alphavantage=True (and ALPHA_VANTAGE_API_KEY is set), fetches Alpha Vantage
      INCOME_STATEMENT and BALANCE_SHEET for 5+ years of quarterly depth.
    - Always merges Yahoo Finance quarterly_income_stmt + quarterly_balance_sheet (and annual
      fallback for older ROIC/ROE if Alpha Vantage quota is unavailable) so daily cloud runs
      automatically stay fresh with zero API quota usage.
    """
    ticker = ticker.strip().upper()
    records: Dict[str, Dict[str, Any]] = {}
    bs_by_date: Dict[str, Dict[str, Optional[float]]] = {}

    # Seed from existing DB rows first so historical YoY, ROIC/ROE & FCF/CapEx are preserved
    for existing in db.get_quarterly_financials(ticker, limit=40):
        records[existing["fiscal_date"]] = {
            "fiscal_date": existing["fiscal_date"],
            "revenue": existing.get("revenue"),
            "operating_income": None,
            "net_income": None,
            "pretax_income": None,
            "tax_expense": None,
            "gross_margin_pct": existing.get("gross_margin_pct"),
            "operating_margin_pct": existing.get("operating_margin_pct"),
            "net_margin_pct": existing.get("net_margin_pct"),
            "roic_pct": existing.get("roic_pct"),
            "roe_pct": existing.get("roe_pct"),
            "roe_roic_multiple": existing.get("roe_roic_multiple"),
            "operating_cash_flow": existing.get("operating_cash_flow"),
            "capex": existing.get("capex"),
            "free_cash_flow": existing.get("free_cash_flow"),
            "fcf_margin_pct": existing.get("fcf_margin_pct"),
            "currency": existing.get("currency") or "USD",
            "data_source": existing.get("data_source") or "alphavantage",
        }
    cf_by_date: Dict[str, Dict[str, Optional[float]]] = {}

    # 1. Alpha Vantage INCOME_STATEMENT + BALANCE_SHEET (when requested)
    api_key = os.environ.get("ALPHA_VANTAGE_API_KEY", "").strip()
    if use_alphavantage and api_key:
        try:
            resp = requests.get(
                "https://www.alphavantage.co/query",
                params={"function": "INCOME_STATEMENT", "symbol": ticker, "apikey": api_key},
                timeout=20,
            ).json()
            for q in (resp.get("quarterlyReports") or [])[:28]:
                fdate = (q.get("fiscalDateEnding") or "").strip()[:10]
                if not fdate:
                    continue
                rev = _safe_float(q.get("totalRevenue"))
                gp = _safe_float(q.get("grossProfit"))
                oi = _safe_float(q.get("operatingIncome"))
                ni = _safe_float(q.get("netIncome"))
                pt = _safe_float(q.get("incomeBeforeTax"))
                tx = _safe_float(q.get("incomeTaxExpense"))
                ccy = q.get("reportedCurrency") or "USD"
                if rev is None or rev <= 0:
                    continue
                prev_r = records.get(fdate, {})
                records[fdate] = {
                    "fiscal_date": fdate,
                    "revenue": rev,
                    "operating_income": oi,
                    "net_income": ni,
                    "pretax_income": pt,
                    "tax_expense": tx,
                    "gross_margin_pct": round((gp / rev) * 100.0, 1) if gp is not None else prev_r.get("gross_margin_pct"),
                    "operating_margin_pct": round((oi / rev) * 100.0, 1) if oi is not None else prev_r.get("operating_margin_pct"),
                    "net_margin_pct": round((ni / rev) * 100.0, 1) if ni is not None else prev_r.get("net_margin_pct"),
                    "roic_pct": prev_r.get("roic_pct"),
                    "roe_pct": prev_r.get("roe_pct"),
                    "roe_roic_multiple": prev_r.get("roe_roic_multiple"),
                    "operating_cash_flow": prev_r.get("operating_cash_flow"),
                    "capex": prev_r.get("capex"),
                    "free_cash_flow": prev_r.get("free_cash_flow"),
                    "fcf_margin_pct": prev_r.get("fcf_margin_pct"),
                    "currency": ccy,
                    "data_source": "alphavantage",
                }
            time.sleep(1.2)
        except Exception:
            pass

        try:
            bresp = requests.get(
                "https://www.alphavantage.co/query",
                params={"function": "BALANCE_SHEET", "symbol": ticker, "apikey": api_key},
                timeout=20,
            ).json()
            for b in (bresp.get("quarterlyReports") or [])[:28]:
                fdate = (b.get("fiscalDateEnding") or "").strip()[:10]
                if not fdate:
                    continue
                eq = _safe_float(b.get("totalShareholderEquity"))
                st_debt = _safe_float(b.get("shortTermDebt")) or 0.0
                lt_debt = _safe_float(b.get("longTermDebtNoncurrent")) or _safe_float(b.get("longTermDebt")) or 0.0
                s_lt = _safe_float(b.get("shortLongTermDebtTotal"))
                total_debt = s_lt if s_lt is not None else (st_debt + lt_debt)
                cash = (
                    _safe_float(b.get("cashAndShortTermInvestments"))
                    or _safe_float(b.get("cashAndCashEquivalentsAtCarryingValue"))
                    or 0.0
                )
                bs_by_date[fdate] = {"equity": eq, "debt": total_debt, "cash": cash}
            time.sleep(1.2)
        except Exception:
            pass

        try:
            cfresp = requests.get(
                "https://www.alphavantage.co/query",
                params={"function": "CASH_FLOW", "symbol": ticker, "apikey": api_key},
                timeout=20,
            ).json()
            for c in (cfresp.get("quarterlyReports") or [])[:28]:
                fdate = (c.get("fiscalDateEnding") or "").strip()[:10]
                if not fdate:
                    continue
                ocf = _safe_float(c.get("operatingCashflow"))
                raw_capex = _safe_float(c.get("capitalExpenditures"))
                capex = abs(raw_capex) if raw_capex is not None else None
                fcf = (ocf - capex) if (ocf is not None and capex is not None) else None
                cf_by_date[fdate] = {"ocf": ocf, "capex": capex, "fcf": fcf}
            time.sleep(1.2)
        except Exception:
            pass

    # 2. Merge Yahoo Finance quarterly income statement + quarterly balance sheet (unlimited free)
    try:
        t = yf.Ticker(ticker)
        qi = t.quarterly_income_stmt
        qbs = t.quarterly_balance_sheet
        ccy = (t.info or {}).get("financialCurrency") or "USD"

        if qi is not None and not qi.empty:
            for col in qi.columns:
                fdate = pd.to_datetime(col).strftime("%Y-%m-%d")
                rev = _first_present(qi, col, ["Total Revenue"])
                gp = _first_present(qi, col, ["Gross Profit"])
                oi = _first_present(qi, col, ["Operating Income", "EBIT"])
                ni = _first_present(qi, col, ["Net Income", "Net Income Common Stockholders"])
                pt = _first_present(qi, col, ["Pretax Income"])
                tx = _first_present(qi, col, ["Tax Provision"])
                if rev is None or rev <= 0:
                    continue
                if fdate in records and records[fdate].get("data_source") == "alphavantage":
                    # Fill missing operating_income / net_income / tax for ROIC/ROE if needed
                    if records[fdate].get("operating_income") is None:
                        records[fdate]["operating_income"] = oi
                    if records[fdate].get("net_income") is None:
                        records[fdate]["net_income"] = ni
                    if records[fdate].get("pretax_income") is None:
                        records[fdate]["pretax_income"] = pt
                    if records[fdate].get("tax_expense") is None:
                        records[fdate]["tax_expense"] = tx
                    continue
                prev_r = records.get(fdate, {})
                records[fdate] = {
                    "fiscal_date": fdate,
                    "revenue": rev,
                    "operating_income": oi,
                    "net_income": ni,
                    "pretax_income": pt,
                    "tax_expense": tx,
                    "gross_margin_pct": round((gp / rev) * 100.0, 1) if gp is not None else prev_r.get("gross_margin_pct"),
                    "operating_margin_pct": round((oi / rev) * 100.0, 1) if oi is not None else prev_r.get("operating_margin_pct"),
                    "net_margin_pct": round((ni / rev) * 100.0, 1) if ni is not None else prev_r.get("net_margin_pct"),
                    "roic_pct": prev_r.get("roic_pct"),
                    "roe_pct": prev_r.get("roe_pct"),
                    "roe_roic_multiple": prev_r.get("roe_roic_multiple"),
                    "operating_cash_flow": prev_r.get("operating_cash_flow"),
                    "capex": prev_r.get("capex"),
                    "free_cash_flow": prev_r.get("free_cash_flow"),
                    "fcf_margin_pct": prev_r.get("fcf_margin_pct"),
                    "currency": ccy,
                    "data_source": "yfinance",
                }

        if qbs is not None and not qbs.empty:
            for col in qbs.columns:
                fdate = pd.to_datetime(col).strftime("%Y-%m-%d")
                if fdate in bs_by_date:
                    continue
                eq = _first_present(qbs, col, ["Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest"])
                debt = _first_present(qbs, col, ["Total Debt", "Long Term Debt"]) or 0.0
                cash = _first_present(qbs, col, ["Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents"]) or 0.0
                ic_direct = _first_present(qbs, col, ["Invested Capital"])
                bs_by_date[fdate] = {"equity": eq, "debt": debt, "cash": cash, "invested_capital": ic_direct}

        # Also merge Yahoo quarterly cash flow (unlimited free)
        qcf = t.quarterly_cashflow
        if qcf is not None and not qcf.empty:
            for col in qcf.columns:
                fdate = pd.to_datetime(col).strftime("%Y-%m-%d")
                if fdate in cf_by_date:
                    continue
                ocf = _first_present(qcf, col, ["Operating Cash Flow", "Cash Flow From Continuing Operating Activities"])
                raw_capex = _first_present(qcf, col, ["Capital Expenditure", "Purchase Of PPE"])
                capex = abs(raw_capex) if raw_capex is not None else None
                fcf = _first_present(qcf, col, ["Free Cash Flow"])
                if fcf is None and ocf is not None and capex is not None:
                    fcf = ocf - capex
                cf_by_date[fdate] = {"ocf": ocf, "capex": capex, "fcf": fcf}

        # Also merge Yahoo annual balance sheet dates (helps backfill 4-5Y ROIC/ROE if AV quota is exhausted)
        abs_df = t.balance_sheet
        if abs_df is not None and not abs_df.empty:
            for col in abs_df.columns:
                fdate = pd.to_datetime(col).strftime("%Y-%m-%d")
                if fdate in bs_by_date:
                    continue
                eq = _first_present(abs_df, col, ["Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest"])
                debt = _first_present(abs_df, col, ["Total Debt", "Long Term Debt"]) or 0.0
                cash = _first_present(abs_df, col, ["Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents"]) or 0.0
                ic_direct = _first_present(abs_df, col, ["Invested Capital"])
                bs_by_date[fdate] = {"equity": eq, "debt": debt, "cash": cash, "invested_capital": ic_direct}
    except Exception:
        pass

    # Reconstruct quarterly operating_income / net_income from stored margins if raw values are missing
    sorted_dates = sorted(records.keys())
    for fdate in sorted_dates:
        rec = records[fdate]
        rev = rec.get("revenue")
        if rev and rev > 0:
            if rec.get("operating_income") is None and rec.get("operating_margin_pct") is not None:
                rec["operating_income"] = rev * (rec["operating_margin_pct"] / 100.0)
            if rec.get("net_income") is None and rec.get("net_margin_pct") is not None:
                rec["net_income"] = rev * (rec["net_margin_pct"] / 100.0)

    def _invested_capital(bs_entry: Optional[Dict[str, Optional[float]]]) -> Optional[float]:
        if not bs_entry:
            return None
        eq = bs_entry.get("equity")
        debt = bs_entry.get("debt") or 0.0
        cash = bs_entry.get("cash") or 0.0
        if eq is not None:
            ic = eq + debt - cash
            if ic > 0:
                return ic
            # Fallback for net-cash extremes: Equity + Debt
            if (eq + debt) > 0:
                return eq + debt
        return bs_entry.get("invested_capital")

    # Compute Revenue YoY (%) + rolling TTM ROIC (%), TTM ROE (%), and ROE / ROIC multiple
    rows_to_save: List[Dict[str, Any]] = []
    for idx, fdate in enumerate(sorted_dates):
        rec = records[fdate]
        rev = rec.get("revenue")
        yoy: Optional[float] = None
        if rev and rev > 0 and idx >= 4:
            prev_date = sorted_dates[idx - 4]
            days_diff = (pd.to_datetime(fdate) - pd.to_datetime(prev_date)).days
            prev_rec = records[prev_date]
            prev_rev = prev_rec.get("revenue")
            if 320 <= days_diff <= 410 and prev_rev and prev_rev > 0 and prev_rec.get("currency") == rec.get("currency"):
                yoy = round(((rev / prev_rev) - 1.0) * 100.0, 1)

        roic_pct = rec.get("roic_pct")
        roe_pct = rec.get("roe_pct")
        roe_roic_mult = rec.get("roe_roic_multiple")

        if idx >= 3 and fdate in bs_by_date:
            window = [records[sorted_dates[j]] for j in range(idx - 3, idx + 1)]
            # Ensure all 4 quarters share the same reporting currency
            ccys = {w.get("currency") for w in window}
            if len(ccys) == 1:
                ois = [w.get("operating_income") for w in window]
                nis = [w.get("net_income") for w in window]
                if all(v is not None for v in ois):
                    ttm_oi = sum(ois)
                    # Effective tax rate from TTM tax / pretax, clamped to [0%, 35%], default 21%
                    pts = [w.get("pretax_income") for w in window]
                    txs = [w.get("tax_expense") for w in window]
                    tax_rate = 0.21
                    if all(v is not None for v in pts) and all(v is not None for v in txs):
                        ttm_pt = sum(pts)
                        ttm_tx = sum(txs)
                        if ttm_pt > 0:
                            tax_rate = max(0.0, min(0.35, ttm_tx / ttm_pt))
                    nopat = ttm_oi * (1.0 - tax_rate)
                    ic_now = _invested_capital(bs_by_date.get(fdate))
                    ic_prev = _invested_capital(bs_by_date.get(sorted_dates[idx - 4])) if idx >= 4 else None
                    avg_ic = ((ic_now + ic_prev) / 2.0) if (ic_now and ic_prev and ic_prev > 0) else ic_now
                    if avg_ic and avg_ic > 0:
                        roic_pct = round((nopat / avg_ic) * 100.0, 1)

                if all(v is not None for v in nis):
                    ttm_ni = sum(nis)
                    eq_now = bs_by_date.get(fdate, {}).get("equity")
                    eq_prev = bs_by_date.get(sorted_dates[idx - 4], {}).get("equity") if idx >= 4 else None
                    avg_eq = ((eq_now + eq_prev) / 2.0) if (eq_now and eq_prev and eq_prev > 0) else eq_now
                    if avg_eq and avg_eq > 0:
                        roe_pct = round((ttm_ni / avg_eq) * 100.0, 1)

                if roic_pct is not None and roe_pct is not None and roic_pct > 0 and roe_pct > 0:
                    roe_roic_mult = round(roe_pct / roic_pct, 2)
                else:
                    roe_roic_mult = None

        cf = cf_by_date.get(fdate, {})
        ocf_val = cf.get("ocf") if cf.get("ocf") is not None else rec.get("operating_cash_flow")
        capex_val = cf.get("capex") if cf.get("capex") is not None else rec.get("capex")
        fcf_val = cf.get("fcf") if cf.get("fcf") is not None else rec.get("free_cash_flow")
        if fcf_val is None and ocf_val is not None and capex_val is not None:
            fcf_val = ocf_val - capex_val
        fcf_margin = round((fcf_val / rev) * 100.0, 1) if (fcf_val is not None and rev and rev > 0) else rec.get("fcf_margin_pct")

        rows_to_save.append(
            {
                "ticker": ticker,
                "fiscal_date": fdate,
                "revenue": rev,
                "revenue_yoy_pct": yoy,
                "gross_margin_pct": rec.get("gross_margin_pct"),
                "operating_margin_pct": rec.get("operating_margin_pct"),
                "net_margin_pct": rec.get("net_margin_pct"),
                "roic_pct": roic_pct,
                "roe_pct": roe_pct,
                "roe_roic_multiple": roe_roic_mult,
                "operating_cash_flow": ocf_val,
                "capex": capex_val,
                "free_cash_flow": fcf_val,
                "fcf_margin_pct": fcf_margin,
                "currency": rec.get("currency") or "USD",
                "data_source": rec.get("data_source") or "alphavantage",
            }
        )

    return db.bulk_upsert_quarterly_financials(rows_to_save)


def fetch_all_for_ticker(
    ticker: str,
    weight: float = 0.0,
    shares: float = 0.0,
    pinned: int = 1,
    years: int = 10,
    use_alphavantage: bool = True,
) -> Dict[str, Any]:
    """One-stop onboarding for a new holding: adds ticker to DB and fetches ALL site data:
    - Company name & current Non-GAAP valuation snapshot
    - Up to 10Y Non-GAAP Trailing P/E history
    - Up to 5Y+ quarterly Revenue YoY, Margins, ROIC, ROE, ROE/ROIC, Operating Cash Flow, CapEx & FCF
    """
    db.init_db()
    sym = ticker.strip().upper()
    t = yf.Ticker(sym)
    info = t.info or {}
    name = info.get("shortName") or info.get("longName") or sym
    db.upsert_holding(sym, name, shares=shares, weight=weight, pinned=pinned)

    backfilled = backfill_trailing_pe(sym, years=years)
    q_count = fetch_quarterly_financials(sym, use_alphavantage=use_alphavantage)
    snap = fetch_snapshot(sym)

    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M")
    db.set_meta("last_refreshed", now_iso)
    return {
        "ticker": sym,
        "name": name,
        "backfilled_days": backfilled,
        "quarterly_rows": q_count,
        "snapshot": snap["row"],
    }


def refresh_all(backfill: bool = False, years: int = 5, backfill_fundamentals: bool = False) -> Dict[str, Any]:
    """Refresh all active holdings. If backfill=True, also backfill Trailing P/E."""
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
            q_count = fetch_quarterly_financials(sym, use_alphavantage=backfill_fundamentals)
            snap = fetch_snapshot(sym)
            results.append(
                {
                    "ticker": sym,
                    "backfilled_days": backfilled,
                    "quarterly_rows": q_count,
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
    parser.add_argument("--backfill", action="store_true", help="Backfill historical Trailing P/E")
    parser.add_argument("--years", type=int, default=10, help="Years of history to backfill (default: 10)")
    parser.add_argument("--fundamentals", action="store_true", help="Backfill 5Y quarterly Revenue YoY, Margins, ROIC/ROE & FCF/CapEx via Alpha Vantage")
    parser.add_argument("--add", help="Add a new ticker and automatically fetch all 10Y P/E + 5Y fundamentals/FCF data")
    parser.add_argument("--weight", type=float, default=0.0, help="Portfolio weight (%) when using --add")
    parser.add_argument("--remove", help="Remove a ticker from active holdings")
    args = parser.parse_args()

    if args.add:
        out = fetch_all_for_ticker(args.add, weight=args.weight, pinned=1, years=args.years, use_alphavantage=True)
    elif args.remove:
        db.init_db()
        db.remove_holding(args.remove)
        out = {"status": "removed", "ticker": args.remove.strip().upper()}
    else:
        out = refresh_all(backfill=args.backfill, years=args.years, backfill_fundamentals=args.fundamentals)
    print(json.dumps(out, indent=2))
