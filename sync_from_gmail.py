"""Sync active holdings and portfolio weights from the latest 持股日報 email PDF in Gmail.

Reads GMAIL_USER and GMAIL_APP_PASSWORD from environment variables (GitHub Secrets).
If credentials are not configured, exits cleanly without modifying the database.
"""
import email
import imaplib
import io
import os
import re
from email.header import decode_header
from typing import Dict, List, Optional, Tuple

import requests
import yfinance as yf
from pypdf import PdfReader

import db
import fetcher

DEFAULT_LEDGER_FEED_URL = (
    "https://script.google.com/macros/s/"
    "AKfycbywsesoP6PaoZoYN0V0_VU41FqOM9bRb2sJvBl4dN52-AlNDWeL9iG9vyBg_3Gt4b57/exec"
)

# Non-equity / cash / crypto / leveraged ETFs excluded from P/E valuation tracker
EXCLUDED_TICKERS = {
    "USDT",
    "USDC",
    "USD",
    "HKD",
    "TWD",
    "CASH",
    "IBIT",
    "FBTC",
    "GBTC",
    "NVDL",
    "TSMX",
    "TSLL",
    "HIMZ",
    "TQQQ",
    "SOXL",
    "IONQ",
    "ONDS",
    "OKLO",
}


def _decode_mime_str(val: Optional[str]) -> str:
    if not val:
        return ""
    parts = decode_header(val)
    out = []
    for chunk, enc in parts:
        if isinstance(chunk, bytes):
            out.append(chunk.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(str(chunk))
    return "".join(out)


def parse_portfolio_pdf(pdf_bytes: bytes) -> List[Tuple[str, float]]:
    """Parse (ticker, weight_pct) pairs from the Diversification section of Portfolio-Ledger-*.pdf."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    holdings: List[Tuple[str, float]] = []

    for page in reader.pages:
        text = page.extract_text() or ""
        if "Diversification" not in text:
            continue
        start = text.find("Diversification")
        end = text.find("CONCENTRATION", start)
        block = text[start:end] if end != -1 else text[start:]
        for line in block.splitlines():
            m = re.match(r"^\s*([A-Z]{1,5})\s+(\d+(?:\.\d+)?)%\s*$", line.strip())
            if m:
                sym = m.group(1).upper()
                weight = float(m.group(2))
                if sym not in {"BY", "TOP"}:
                    holdings.append((sym, weight))
        if holdings:
            break

    return holdings


def fetch_latest_ledger_pdf(gmail_user: str, app_password: str) -> Tuple[Optional[str], Optional[bytes]]:
    """Connect to Gmail via IMAP and return (filename, pdf_bytes) for the latest 持股日報 PDF."""
    mail = imaplib.IMAP4_SSL("imap.gmail.com", 993)
    try:
        mail.login(gmail_user, app_password)
        mail.select("INBOX", readonly=True)

        # Search recent messages (last 40) to avoid UTF-8 IMAP search quirks across servers
        status, data = mail.search(None, "ALL")
        if status != "OK" or not data or not data[0]:
            return None, None

        msg_ids = data[0].split()
        # Inspect newest first (up to 60 most recent emails)
        for mid in reversed(msg_ids[-60:]):
            status, msg_data = mail.fetch(mid, "(RFC822)")
            if status != "OK" or not msg_data or not msg_data[0]:
                continue
            raw_email = msg_data[0][1]
            if not isinstance(raw_email, bytes):
                continue
            msg = email.message_from_bytes(raw_email)
            subject = _decode_mime_str(msg.get("Subject"))
            if "持股日報" not in subject and "Portfolio" not in subject:
                continue

            for part in msg.walk():
                filename = _decode_mime_str(part.get_filename())
                if filename and filename.lower().endswith(".pdf") and "portfolio" in filename.lower():
                    payload = part.get_payload(decode=True)
                    if payload:
                        return filename, payload
        return None, None
    finally:
        try:
            mail.logout()
        except Exception:
            pass


def _is_profitable_equity(ticker: str) -> Tuple[bool, str]:
    """Check via yfinance whether a new ticker is an equity with positive earnings/forward EPS."""
    try:
        t = yf.Ticker(ticker)
        info = t.info or {}
        qtype = (info.get("quoteType") or "").upper()
        name = info.get("shortName") or info.get("longName") or ticker
        if qtype and qtype != "EQUITY":
            return False, name
        fwd_pe = info.get("forwardPE")
        fwd_eps = info.get("forwardEps")
        trl_eps = info.get("trailingEps")
        # Require positive forward EPS/P/E AND positive trailing EPS so pre-earnings stocks stay excluded
        if (fwd_pe and fwd_pe > 0) and (fwd_eps and fwd_eps > 0) and (trl_eps and trl_eps > 0):
            return True, name
        return False, name
    except Exception:
        return False, ticker


def sync_holdings_from_pairs(parsed: List[Tuple[str, float]], source_label: str = "Sync") -> Dict[str, object]:
    """Update SQLite holdings table (weights, additions, removals) from (ticker, weight_pct) pairs."""
    db.init_db()
    if not parsed:
        raise ValueError("No holdings pairs provided.")

    existing_active = {h["ticker"]: h for h in db.get_holdings(active_only=True)}
    seen_profitable: Dict[str, float] = {}
    added: List[str] = []
    skipped: List[str] = []

    for sym, weight in parsed:
        sym = sym.strip().upper()
        if sym in EXCLUDED_TICKERS:
            skipped.append(f"{sym} (excluded)")
            continue

        if sym in existing_active:
            seen_profitable[sym] = weight
            db.upsert_holding(sym, existing_active[sym]["name"], shares=0.0, weight=weight)
        else:
            ok, name = _is_profitable_equity(sym)
            if ok:
                seen_profitable[sym] = weight
                print(f"New profitable holding detected: {sym} ({weight}%) — fetching full 10Y P/E + 5Y fundamentals/ROIC/FCF...")
                fetcher.fetch_all_for_ticker(sym, weight=weight, shares=0.0, pinned=0, years=10, use_alphavantage=True)
                added.append(sym)
            else:
                skipped.append(f"{sym} (unprofitable/non-equity)")

    removed: List[str] = []
    for sym, h_info in existing_active.items():
        if sym not in seen_profitable and not h_info.get("pinned"):
            db.remove_holding(sym)
            removed.append(sym)

    db.set_meta("last_ledger_sync", source_label)
    return {
        "source": source_label,
        "synced_count": len(seen_profitable),
        "weights": seen_profitable,
        "added": added,
        "removed": removed,
        "skipped": skipped,
    }


def sync_holdings_from_pdf_bytes(pdf_bytes: bytes, source_label: str = "PDF") -> Dict[str, object]:
    """Update SQLite holdings table (weights, additions, removals) from a Portfolio Ledger PDF."""
    parsed = parse_portfolio_pdf(pdf_bytes)
    if not parsed:
        raise ValueError("Could not parse any holdings from Portfolio Ledger PDF.")
    return sync_holdings_from_pairs(parsed, source_label=source_label)


def main() -> None:
    import json as _json

    # 1. Preferred cloud path: pull privacy-safe ticker+weight JSON from Google Apps Script Web App
    feed_url = os.environ.get("LEDGER_FEED_URL", DEFAULT_LEDGER_FEED_URL).strip()
    if feed_url:
        try:
            resp = requests.get(feed_url, timeout=45)
            resp.raise_for_status()
            data = resp.json()
            items = data.get("holdings") or []
            if items:
                pairs = [
                    (str(x["ticker"]).upper(), float(x["weight"]))
                    for x in items
                    if x.get("ticker") and x.get("weight") is not None
                ]
                source = data.get("source") or "持股日報 Web App"
                res = sync_holdings_from_pairs(pairs, source_label=source)
                print(
                    f"Synced holdings from {res['source']}: {res['synced_count']} active | "
                    f"added={res['added']} | removed={res['removed']} | skipped={res['skipped']}"
                )
                return
            print("Ledger feed returned empty holdings — keeping existing list.")
        except Exception as exc:
            print(f"Warning: Ledger feed fetch failed ({exc}) — keeping existing list.")
            return

    # 2. Optional webhook payload path
    payload_json = os.environ.get("LEDGER_HOLDINGS_JSON", "").strip()
    if payload_json and payload_json not in ("null", "[]"):
        items = _json.loads(payload_json)
        pairs = [(str(x["ticker"]).upper(), float(x["weight"])) for x in items if x.get("ticker") and x.get("weight") is not None]
        source = os.environ.get("LEDGER_SOURCE", "Google Apps Script")
        res = sync_holdings_from_pairs(pairs, source_label=source)
        print(f"Synced holdings via webhook ({res['source']}): {res['synced_count']} active | added={res['added']} | removed={res['removed']} | skipped={res['skipped']}")
        return

    # 3. Optional IMAP path (if GMAIL_USER + GMAIL_APP_PASSWORD are set)
    gmail_user = os.environ.get("GMAIL_USER", "").strip()
    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not gmail_user or not app_password:
        print("No ledger feed or Gmail IMAP credentials set — keeping existing holdings list.")
        return

    filename, pdf_bytes = fetch_latest_ledger_pdf(gmail_user, app_password)
    if not pdf_bytes:
        print("No recent 持股日報 Portfolio-Ledger PDF found in INBOX.")
        return

    res = sync_holdings_from_pdf_bytes(pdf_bytes, source_label=filename or "持股日報 PDF")
    print(f"Synced holdings from {res['source']}: {res['synced_count']} active | added={res['added']} | removed={res['removed']} | skipped={res['skipped']}")


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Sync holdings from 持股日報 Gmail PDF.")
    parser.add_argument("--pdf", help="Test syncing from a local Portfolio-Ledger PDF file")
    args = parser.parse_args()

    if args.pdf:
        with open(args.pdf, "rb") as f:
            result = sync_holdings_from_pdf_bytes(f.read(), source_label=os.path.basename(args.pdf))
        print(json.dumps(result, indent=2))
    else:
        main()
