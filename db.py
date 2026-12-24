import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

DB_PATH = Path(__file__).parent / "data" / "valuation.db"

DEFAULT_HOLDINGS = [
    {"ticker": "NVDA", "name": "NVIDIA Corporation", "shares": 96.8093, "weight": 17.9},
    {"ticker": "TSM", "name": "Taiwan Semiconductor Manufacturing", "shares": 36.0, "weight": 16.7},
    {"ticker": "AVGO", "name": "Broadcom Inc.", "shares": 27.7786, "weight": 14.2},
    {"ticker": "MSFT", "name": "Microsoft Corporation", "shares": 18.0, "weight": 10.6},
    {"ticker": "GOOG", "name": "Alphabet Inc.", "shares": 27.0, "weight": 9.8},
    {"ticker": "SOFI", "name": "SoFi Technologies, Inc.", "shares": 482.0, "weight": 8.3},
    {"ticker": "GRAB", "name": "Grab Holdings Limited", "shares": 2051.2324, "weight": 7.3},
    {"ticker": "TSLA", "name": "Tesla, Inc.", "shares": 10.0, "weight": 5.1},
]


def get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS holdings (
                ticker TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                shares REAL DEFAULT 0,
                weight REAL DEFAULT 0,
                custom_cagr_3y REAL,
                pinned INTEGER DEFAULT 0,
                active INTEGER DEFAULT 1,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS daily_valuations (
                ticker TEXT NOT NULL,
                date TEXT NOT NULL,
                price REAL,
                trailing_eps REAL,
                forward_eps REAL,
                forward_eps_low REAL,
                forward_eps_high REAL,
                consensus_sources TEXT,
                trailing_pe REAL,
                forward_pe REAL,
                peg_ratio REAL,
                peg_source TEXT,
                eps_growth_pct REAL,
                market_cap REAL,
                data_source TEXT DEFAULT 'yfinance',
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (ticker, date)
            );

            CREATE INDEX IF NOT EXISTS idx_daily_val_ticker_date
                ON daily_valuations (ticker, date);

            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );

            CREATE TABLE IF NOT EXISTS quarterly_financials (
                ticker TEXT NOT NULL,
                fiscal_date TEXT NOT NULL,
                revenue REAL,
                revenue_yoy_pct REAL,
                gross_margin_pct REAL,
                operating_margin_pct REAL,
                net_margin_pct REAL,
                roic_pct REAL,
                roe_pct REAL,
                roe_roic_multiple REAL,
                operating_cash_flow REAL,
                capex REAL,
                free_cash_flow REAL,
                fcf_margin_pct REAL,
                currency TEXT DEFAULT 'USD',
                data_source TEXT DEFAULT 'alphavantage',
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (ticker, fiscal_date)
            );

            CREATE INDEX IF NOT EXISTS idx_qfin_ticker_date
                ON quarterly_financials (ticker, fiscal_date);

            CREATE TABLE IF NOT EXISTS eps_revisions (
                ticker TEXT PRIMARY KEY,
                as_of_date TEXT,
                ntm_cur REAL,
                ntm_7d REAL,
                ntm_30d REAL,
                ntm_60d REAL,
                ntm_90d REAL,
                rev_7d_pct REAL,
                rev_30d_pct REAL,
                rev_60d_pct REAL,
                rev_90d_pct REAL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            """
        )

        # Migrate existing DBs to add custom_cagr_3y, pinned, ROIC/ROE, and FCF/CapEx columns if missing
        cols = [r[1] for r in conn.execute("PRAGMA table_info(holdings)").fetchall()]
        if "custom_cagr_3y" not in cols:
            conn.execute("ALTER TABLE holdings ADD COLUMN custom_cagr_3y REAL")
        if "pinned" not in cols:
            conn.execute("ALTER TABLE holdings ADD COLUMN pinned INTEGER DEFAULT 0")

        qcols = [r[1] for r in conn.execute("PRAGMA table_info(quarterly_financials)").fetchall()]
        for cname in (
            "roic_pct",
            "roe_pct",
            "roe_roic_multiple",
            "operating_cash_flow",
            "capex",
            "free_cash_flow",
            "fcf_margin_pct",
        ):
            if cname not in qcols:
                conn.execute(f"ALTER TABLE quarterly_financials ADD COLUMN {cname} REAL")

        dcols = [r[1] for r in conn.execute("PRAGMA table_info(daily_valuations)").fetchall()]
        for cname, ctype in (
            ("forward_eps_low", "REAL"),
            ("forward_eps_high", "REAL"),
            ("consensus_sources", "TEXT"),
        ):
            if cname not in dcols:
                conn.execute(f"ALTER TABLE daily_valuations ADD COLUMN {cname} {ctype}")

        # Seed default holdings if table is empty
        count = conn.execute("SELECT COUNT(*) FROM holdings").fetchone()[0]
        if count == 0:
            conn.executemany(
                "INSERT INTO holdings (ticker, name, shares, weight, active) VALUES (:ticker, :name, :shares, :weight, 1)",
                DEFAULT_HOLDINGS,
            )


def get_holdings(active_only: bool = True) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        q = "SELECT ticker, name, shares, weight, custom_cagr_3y, pinned, active FROM holdings"
        if active_only:
            q += " WHERE active = 1"
        q += " ORDER BY weight DESC, ticker ASC"
        return [dict(r) for r in conn.execute(q).fetchall()]


def set_custom_cagr(ticker: str, cagr: Optional[float]) -> None:
    ticker = ticker.strip().upper()
    with get_conn() as conn:
        conn.execute(
            "UPDATE holdings SET custom_cagr_3y = ? WHERE ticker = ?",
            (cagr, ticker),
        )


def upsert_holding(
    ticker: str,
    name: str,
    shares: float = 0.0,
    weight: float = 0.0,
    pinned: Optional[int] = None,
) -> None:
    ticker = ticker.strip().upper()
    with get_conn() as conn:
        if pinned is None:
            conn.execute(
                """
                INSERT INTO holdings (ticker, name, shares, weight, pinned, active)
                VALUES (?, ?, ?, ?, 0, 1)
                ON CONFLICT(ticker) DO UPDATE SET
                    name = COALESCE(NULLIF(excluded.name, ''), holdings.name),
                    shares = excluded.shares,
                    weight = excluded.weight,
                    active = 1
                """,
                (ticker, name or ticker, shares, weight),
            )
        else:
            conn.execute(
                """
                INSERT INTO holdings (ticker, name, shares, weight, pinned, active)
                VALUES (?, ?, ?, ?, ?, 1)
                ON CONFLICT(ticker) DO UPDATE SET
                    name = COALESCE(NULLIF(excluded.name, ''), holdings.name),
                    shares = excluded.shares,
                    weight = excluded.weight,
                    pinned = excluded.pinned,
                    active = 1
                """,
                (ticker, name or ticker, shares, weight, int(pinned)),
            )


def remove_holding(ticker: str) -> None:
    ticker = ticker.strip().upper()
    with get_conn() as conn:
        conn.execute("UPDATE holdings SET active = 0, pinned = 0 WHERE ticker = ?", (ticker,))


def upsert_daily_valuation(row: Dict[str, Any], preserve_existing_forward: bool = True) -> None:
    """Insert or update a valuation row.
    When backfilling trailing P/E, preserve_existing_forward=True prevents overwriting
    logged or CSV-imported forward_pe / peg_ratio with NULL.
    """
    row = dict(row)
    row.setdefault("forward_eps_low", None)
    row.setdefault("forward_eps_high", None)
    row.setdefault("consensus_sources", None)
    with get_conn() as conn:
        if preserve_existing_forward:
            conn.execute(
                """
                INSERT INTO daily_valuations (
                    ticker, date, price, trailing_eps, forward_eps,
                    forward_eps_low, forward_eps_high, consensus_sources,
                    trailing_pe, forward_pe, peg_ratio, peg_source,
                    eps_growth_pct, market_cap, data_source, updated_at
                ) VALUES (
                    :ticker, :date, :price, :trailing_eps, :forward_eps,
                    :forward_eps_low, :forward_eps_high, :consensus_sources,
                    :trailing_pe, :forward_pe, :peg_ratio, :peg_source,
                    :eps_growth_pct, :market_cap, :data_source, CURRENT_TIMESTAMP
                )
                ON CONFLICT(ticker, date) DO UPDATE SET
                    price = COALESCE(excluded.price, daily_valuations.price),
                    trailing_eps = COALESCE(excluded.trailing_eps, daily_valuations.trailing_eps),
                    forward_eps = COALESCE(excluded.forward_eps, daily_valuations.forward_eps),
                    forward_eps_low = COALESCE(excluded.forward_eps_low, daily_valuations.forward_eps_low),
                    forward_eps_high = COALESCE(excluded.forward_eps_high, daily_valuations.forward_eps_high),
                    consensus_sources = COALESCE(excluded.consensus_sources, daily_valuations.consensus_sources),
                    trailing_pe = COALESCE(excluded.trailing_pe, daily_valuations.trailing_pe),
                    forward_pe = COALESCE(excluded.forward_pe, daily_valuations.forward_pe),
                    peg_ratio = COALESCE(excluded.peg_ratio, daily_valuations.peg_ratio),
                    peg_source = COALESCE(excluded.peg_source, daily_valuations.peg_source),
                    eps_growth_pct = COALESCE(excluded.eps_growth_pct, daily_valuations.eps_growth_pct),
                    market_cap = COALESCE(excluded.market_cap, daily_valuations.market_cap),
                    data_source = CASE
                        WHEN excluded.forward_pe IS NOT NULL THEN excluded.data_source
                        ELSE daily_valuations.data_source
                    END,
                    updated_at = CURRENT_TIMESTAMP
                """,
                row,
            )
        else:
            conn.execute(
                """
                INSERT OR REPLACE INTO daily_valuations (
                    ticker, date, price, trailing_eps, forward_eps,
                    forward_eps_low, forward_eps_high, consensus_sources,
                    trailing_pe, forward_pe, peg_ratio, peg_source,
                    eps_growth_pct, market_cap, data_source, updated_at
                ) VALUES (
                    :ticker, :date, :price, :trailing_eps, :forward_eps,
                    :forward_eps_low, :forward_eps_high, :consensus_sources,
                    :trailing_pe, :forward_pe, :peg_ratio, :peg_source,
                    :eps_growth_pct, :market_cap, :data_source, CURRENT_TIMESTAMP
                )
                """,
                row,
            )


def bulk_upsert_valuations(rows: List[Dict[str, Any]]) -> int:
    if not rows:
        return 0
    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO daily_valuations (
                ticker, date, price, trailing_eps, forward_eps,
                trailing_pe, forward_pe, peg_ratio, peg_source,
                eps_growth_pct, market_cap, data_source, updated_at
            ) VALUES (
                :ticker, :date, :price, :trailing_eps, :forward_eps,
                :trailing_pe, :forward_pe, :peg_ratio, :peg_source,
                :eps_growth_pct, :market_cap, :data_source, CURRENT_TIMESTAMP
            )
            ON CONFLICT(ticker, date) DO UPDATE SET
                price = COALESCE(excluded.price, daily_valuations.price),
                trailing_eps = COALESCE(excluded.trailing_eps, daily_valuations.trailing_eps),
                forward_eps = COALESCE(excluded.forward_eps, daily_valuations.forward_eps),
                trailing_pe = COALESCE(excluded.trailing_pe, daily_valuations.trailing_pe),
                forward_pe = COALESCE(excluded.forward_pe, daily_valuations.forward_pe),
                peg_ratio = COALESCE(excluded.peg_ratio, daily_valuations.peg_ratio),
                peg_source = COALESCE(excluded.peg_source, daily_valuations.peg_source),
                eps_growth_pct = COALESCE(excluded.eps_growth_pct, daily_valuations.eps_growth_pct),
                market_cap = COALESCE(excluded.market_cap, daily_valuations.market_cap),
                updated_at = CURRENT_TIMESTAMP
            """,
            rows,
        )
    return len(rows)


def get_history(ticker: str, start_date: Optional[str] = None) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        if start_date:
            rows = conn.execute(
                """
                SELECT date, price, trailing_eps, forward_eps, trailing_pe,
                       forward_pe, peg_ratio, peg_source, eps_growth_pct, data_source
                FROM daily_valuations
                WHERE ticker = ? AND date >= ?
                ORDER BY date ASC
                """,
                (ticker.upper(), start_date),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT date, price, trailing_eps, forward_eps, trailing_pe,
                       forward_pe, peg_ratio, peg_source, eps_growth_pct, data_source
                FROM daily_valuations
                WHERE ticker = ?
                ORDER BY date ASC
                """,
                (ticker.upper(),),
            ).fetchall()
        return [dict(r) for r in rows]


def get_latest_snapshot(ticker: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT * FROM daily_valuations
            WHERE ticker = ?
            ORDER BY date DESC
            LIMIT 1
            """,
            (ticker.upper(),),
        ).fetchone()
        return dict(row) if row else None


def get_forward_pe_days_count() -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(DISTINCT date) FROM daily_valuations WHERE forward_pe IS NOT NULL"
        ).fetchone()
        return int(row[0]) if row else 0


def set_meta(key: str, value: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (key, value),
        )


def get_meta(key: str) -> Optional[str]:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None


def bulk_upsert_quarterly_financials(rows: List[Dict[str, Any]]) -> int:
    if not rows:
        return 0
    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO quarterly_financials (
                ticker, fiscal_date, revenue, revenue_yoy_pct,
                gross_margin_pct, operating_margin_pct, net_margin_pct,
                roic_pct, roe_pct, roe_roic_multiple,
                operating_cash_flow, capex, free_cash_flow, fcf_margin_pct,
                currency, data_source, updated_at
            ) VALUES (
                :ticker, :fiscal_date, :revenue, :revenue_yoy_pct,
                :gross_margin_pct, :operating_margin_pct, :net_margin_pct,
                :roic_pct, :roe_pct, :roe_roic_multiple,
                :operating_cash_flow, :capex, :free_cash_flow, :fcf_margin_pct,
                :currency, :data_source, CURRENT_TIMESTAMP
            )
            ON CONFLICT(ticker, fiscal_date) DO UPDATE SET
                revenue = COALESCE(excluded.revenue, quarterly_financials.revenue),
                revenue_yoy_pct = COALESCE(excluded.revenue_yoy_pct, quarterly_financials.revenue_yoy_pct),
                gross_margin_pct = COALESCE(excluded.gross_margin_pct, quarterly_financials.gross_margin_pct),
                operating_margin_pct = COALESCE(excluded.operating_margin_pct, quarterly_financials.operating_margin_pct),
                net_margin_pct = COALESCE(excluded.net_margin_pct, quarterly_financials.net_margin_pct),
                roic_pct = COALESCE(excluded.roic_pct, quarterly_financials.roic_pct),
                roe_pct = COALESCE(excluded.roe_pct, quarterly_financials.roe_pct),
                roe_roic_multiple = COALESCE(excluded.roe_roic_multiple, quarterly_financials.roe_roic_multiple),
                operating_cash_flow = COALESCE(excluded.operating_cash_flow, quarterly_financials.operating_cash_flow),
                capex = COALESCE(excluded.capex, quarterly_financials.capex),
                free_cash_flow = COALESCE(excluded.free_cash_flow, quarterly_financials.free_cash_flow),
                fcf_margin_pct = COALESCE(excluded.fcf_margin_pct, quarterly_financials.fcf_margin_pct),
                currency = COALESCE(excluded.currency, quarterly_financials.currency),
                data_source = excluded.data_source,
                updated_at = CURRENT_TIMESTAMP
            """,
            rows,
        )
    return len(rows)


def get_quarterly_financials(ticker: str, limit: int = 20) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT fiscal_date, revenue, revenue_yoy_pct,
                   gross_margin_pct, operating_margin_pct, net_margin_pct,
                   roic_pct, roe_pct, roe_roic_multiple,
                   operating_cash_flow, capex, free_cash_flow, fcf_margin_pct,
                   currency, data_source
            FROM quarterly_financials
            WHERE ticker = ?
            ORDER BY fiscal_date DESC
            LIMIT ?
            """,
            (ticker.upper(), limit),
        ).fetchall()
        # Return chronologically ascending for charting
        return [dict(r) for r in reversed(rows)]


def upsert_eps_revision(row: Dict[str, Any]) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO eps_revisions (
                ticker, as_of_date, ntm_cur, ntm_7d, ntm_30d, ntm_60d, ntm_90d,
                rev_7d_pct, rev_30d_pct, rev_60d_pct, rev_90d_pct, updated_at
            ) VALUES (
                :ticker, :as_of_date, :ntm_cur, :ntm_7d, :ntm_30d, :ntm_60d, :ntm_90d,
                :rev_7d_pct, :rev_30d_pct, :rev_60d_pct, :rev_90d_pct, CURRENT_TIMESTAMP
            )
            """,
            row,
        )


def get_eps_revision(ticker: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM eps_revisions WHERE ticker = ?",
            (ticker.upper(),),
        ).fetchone()
        return dict(row) if row else None


def get_all_eps_revisions() -> Dict[str, Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM eps_revisions").fetchall()
        return {r["ticker"]: dict(r) for r in rows}
