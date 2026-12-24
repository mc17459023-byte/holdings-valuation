"""Export SQLite valuation database to static GitHub Pages bundle (docs/data.json + docs/index.html)."""
import json
import shutil
from pathlib import Path

import app as app_mod
import db

ROOT = Path(__file__).parent
DOCS_DIR = ROOT / "docs"


def build() -> None:
    db.init_db()
    DOCS_DIR.mkdir(parents=True, exist_ok=True)

    client = app_mod.app.test_client()
    overview = client.get("/api/overview").get_json()
    # Strip share counts before publishing to public GitHub Pages (keep only ticker + % weight)
    for h in overview.get("holdings", []):
        h["shares"] = 0

    history = {}
    fundamentals = {}
    for h in overview["holdings"]:
        sym = h["ticker"]
        history[sym] = client.get(f"/api/history/{sym}?range=ALL").get_json()
        fundamentals[sym] = client.get(f"/api/fundamentals/{sym}").get_json()
    history["PORTFOLIO"] = client.get("/api/history/PORTFOLIO?range=ALL").get_json()

    bundle = {
        "mode": "static",
        "overview": overview,
        "history": history,
        "fundamentals": fundamentals,
        "revisions": db.get_all_eps_revisions(),
    }

    (DOCS_DIR / "data.json").write_text(json.dumps(bundle, separators=(",", ":")), encoding="utf-8")
    shutil.copyfile(ROOT / "templates" / "index.html", DOCS_DIR / "index.html")
    print(f"Exported static dashboard to {DOCS_DIR}/index.html and {DOCS_DIR}/data.json")


if __name__ == "__main__":
    build()
