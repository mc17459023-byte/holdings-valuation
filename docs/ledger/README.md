# Portfolio Ledger (docs/ledger)

A single-page tracker for a US stock portfolio, in the spirit of Sharesight: holdings, cost basis, gains, dividends, an earnings calendar, a performance chart and a sector heatmap, shown in USD, HKD or TWD.

**Open it:** `docs/ledger/index.html`, also served by GitHub Pages at `/ledger/`. It runs in any browser with no build step and no server.

## Your data stays in your browser

This copy holds **no portfolio data**. When you open it, it starts empty and saves the trades you add to your own browser (localStorage). Nothing is sent anywhere. Use **Load sample** to try it with made-up demo trades.

Live prices, dividends and exchange rates are filled in only when the page runs as a Claude artifact connected to its database and the scheduled price task. On its own, the page uses the prices you enter.

## How this copy is kept in sync

`index.html` is copied unchanged from the live Claude artifact. `VERSION.json` records which artifact version it is and the file's SHA-256, so you can check that this copy, the live ledger and the page used for the daily PDF report are the same file.
