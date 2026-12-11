#!/usr/bin/env python3
"""Local UI preview with DEMO data (no Binance keys, no orders).

Run:  py preview_dashboard.py      ->  http://127.0.0.1:5555/pro  (password: demo)
"""
import random
import threading
import time
from datetime import datetime
from types import SimpleNamespace

import web_dashboard as wd


class DemoLedger:
    """Mimics BinanceTradeLedger.snapshot() with synthetic closed cycles."""

    def __init__(self):
        rnd = random.Random(7)
        now = int(time.time() * 1000)
        self.cycles, self.events = [], []
        for i in range(60):
            t = now - (60 - i) * 3 * 3_600_000
            sym = rnd.choice(["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT"])
            net = round(rnd.gauss(0.4, 2.2), 2)
            when = datetime.fromtimestamp(t / 1000).strftime("%Y-%m-%d %H:%M:%S")
            entry = round(rnd.uniform(1, 100), 4)
            self.cycles.append(dict(
                cycle_id=f"demo:{i}", symbol=sym, side=rnd.choice(["LONG", "SHORT"]),
                opened_at=when, opened_at_ms=t - 3_600_000, closed_at=when, closed_at_ms=t,
                entry_price=entry, close_price=round(entry * (1 + net / 100), 4),
                gross_realized_pnl=net + 0.05, commission=0.05, funding=0.0, net_pnl=net,
                commission_complete=True, funding_complete=True, net_complete=True, complete=True))
            self.events.append(dict(
                event_id=f"demo-e:{i}", event_type="realized_pnl", time_ms=t, time=when, symbol=sym,
                gross=net + 0.05, commission=0.05, funding=0.0, net=net,
                commission_complete=True, net_complete=True))

    def snapshot(self):
        return dict(
            ready=True, source="DEMO", stale=False, syncing=False, errors=[],
            synced_at=datetime.now().strftime("%H:%M:%S"), window_start="", window_start_ms=0,
            window_clipped=False, cycles=self.cycles, financial_events=self.events, transfers=[],
            non_usdt_commission_assets=[], ambiguous_funding_event_ids=[],
            financial_warnings=["DEMO data — preview only, not your real account"],
            account=dict(wallet_balance=1250.40, margin_balance=1262.10, available_balance=980.75, positions=[]))


def main():
    state = {
        "running": True, "paused": False, "scan_no": 128, "last_scan": "10:45",
        "trade_log": [], "prices": {}, "_watchlist": [], "candidates": [],
        "open_positions": [
            {"symbol": "BTCUSDT", "positionAmt": "0.004", "entryPrice": "96250", "_mark": 96980, "_pnl": 2.92, "_pct": 0.76, "_lev": 5},
            {"symbol": "SOLUSDT", "positionAmt": "-1.5", "entryPrice": "212.4", "_mark": 214.1, "_pnl": -2.55, "_pct": -0.8, "_lev": 5},
        ],
        "pending_orders_cache": [
            {"symbol": "ETHUSDT", "side": "BUY", "type": "LIMIT", "price": 3480.5, "qty": 0.05, "order_id": "123456"},
        ],
    }
    wd._state, wd._lock = state, threading.Lock()
    wd._config = SimpleNamespace(WEB_PASSWORD="demo", WEB_SECRET_KEY="local-preview")
    wd._ledger = DemoLedger()
    wd.app.config["SECRET_KEY"] = "local-preview"
    print("Preview: http://127.0.0.1:5555/pro   (password: demo)")
    wd.app.run(host="127.0.0.1", port=5555, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
