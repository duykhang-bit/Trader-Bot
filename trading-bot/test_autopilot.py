"""Unit tests for autopilot.AutoPilotService (no network)."""
import os
import tempfile
import unittest

import autopilot as ap

BAR = ap.BAR_MS
NOW = 1_800_000_000  # seconds; fixed clock


def klines(n=300, now_ms=NOW * 1000, price=100.0):
    last_open = (now_ms // BAR) * BAR - BAR  # newest CLOSED bar
    rows = []
    for i in range(n):
        o = last_open - (n - 1 - i) * BAR
        p = price * (1 + 0.001 * i)
        rows.append([o, p, p * 1.01, p * 0.99, p, 1000, o + BAR - 1])
    # an unfinished bar must be ignored
    rows.append([last_open + BAR, price, price, price, price, 1, last_open + 2 * BAR - 1])
    return rows


class FakeExchange:
    def __init__(self, symbols, clock=None):
        self.prices = {s: 100.0 for s in symbols}
        self.orders = []
        self.clock = clock or [NOW]

    def get_klines(self, symbol, interval, limit=500):
        return klines(now_ms=self.clock[0] * 1000)

    def get_ticker_price(self, symbol):
        return self.prices[symbol]

    # Any of these being called in PAPER is a bug
    def place_market_order(self, *a, **k):
        self.orders.append(a)


class FakeStrategy:
    def __init__(self, symbols):
        self.universe = tuple(symbols)
        self.signal = {s: 0.0 for s in symbols}

    def decision(self, frames):
        assert all(len(f) >= 250 for f in frames.values())
        return dict(self.signal)


SYMS = [f"C{i}USDT" for i in range(10)]


class AutoPilotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = os.path.join(self.tmp.name, "ap.json")
        self.clock = [NOW]
        self.ex = FakeExchange(SYMS, self.clock)
        self.strat = FakeStrategy(SYMS)
        self.opens, self.closes = [], []
        self.svc = self._make()

    def tearDown(self):
        self.tmp.cleanup()

    def _make(self):
        return ap.AutoPilotService(
            self.ex, now_fn=lambda: self.clock[0], persistence_file=self.file, strategy=self.strat,
            open_callback=lambda *a: (self.opens.append(a) or {"ok": True, "qty": 1.0, "entry": 100.0, "sl": 92.0}),
            close_callback=lambda s, p: (self.closes.append(s) or {"ok": True, "exit": 110.0}))

    def next_bar(self):
        self.clock[0] += BAR // 1000

    def test_defaults_paper_off_3x(self):
        snap = self.svc.snapshot()
        self.assertFalse(snap["enabled"])
        self.assertEqual(snap["mode"], "PAPER")
        self.assertEqual(snap["leverage"], 3)

    def test_paper_open_margin_and_leverage(self):
        self.svc.set_config(leverage=5, paper_capital=200)
        self.strat.signal["C0USDT"] = 1.0
        self.svc.run_once()
        pos = self.svc.snapshot()["positions"]["C0USDT"]
        self.assertAlmostEqual(pos["margin"], 20.0)          # 10% of $200
        self.assertEqual(pos["lev"], 5)
        self.assertAlmostEqual(pos["qty"] * pos["entry"], 100.0, places=6)  # 20 × 5x
        self.assertAlmostEqual(pos["sl"], pos["entry"] * 0.92)
        self.assertEqual(self.ex.orders, [])
        self.assertEqual(self.opens, [])                      # PAPER never calls the exchange callback

    def test_same_bar_is_not_reprocessed(self):
        self.strat.signal["C0USDT"] = 1.0
        self.assertEqual(self.svc.run_once()["state"], "decided")
        self.assertEqual(self.svc.run_once()["state"], "waiting")

    def test_paper_close_on_signal_off_books_pnl(self):
        self.svc.set_config(leverage=2)
        self.strat.signal["C1USDT"] = 1.0
        self.svc.run_once()
        self.ex.prices["C1USDT"] = 110.0
        self.strat.signal["C1USDT"] = 0.0
        self.next_bar()
        self.svc.run_once()
        snap = self.svc.snapshot()
        self.assertNotIn("C1USDT", snap["positions"])
        trade = snap["closed"][-1]
        # +10% price × $40 notional ≈ +$4 minus fees/slippage
        self.assertGreater(trade["pnl"], 3.5)
        self.assertLess(trade["pnl"], 4.0)
        self.assertAlmostEqual(snap["paper_cash"], 200 + trade["pnl"], places=3)

    def test_stop_loss_then_blocked_until_signal_resets(self):
        self.strat.signal["C2USDT"] = 1.0
        self.svc.run_once()
        sl = self.svc.snapshot()["positions"]["C2USDT"]["sl"]
        self.ex.prices["C2USDT"] = sl * 0.99
        self.svc.check_stops()
        snap = self.svc.snapshot()
        self.assertNotIn("C2USDT", snap["positions"])
        self.assertEqual(snap["closed"][-1]["reason"], "SL")
        self.assertIn("C2USDT", snap["blocked"])
        # signal still on → no re-entry
        self.ex.prices["C2USDT"] = 100.0
        self.next_bar()
        self.svc.run_once()
        self.assertNotIn("C2USDT", self.svc.snapshot()["positions"])
        # signal off then on → re-entry allowed
        self.strat.signal["C2USDT"] = 0.0
        self.next_bar()
        self.svc.run_once()
        self.assertNotIn("C2USDT", self.svc.snapshot()["blocked"])
        self.strat.signal["C2USDT"] = 1.0
        self.next_bar()
        self.svc.run_once()
        self.assertIn("C2USDT", self.svc.snapshot()["positions"])

    def test_leverage_limits(self):
        self.assertFalse(self.svc.set_config(leverage=6)["ok"])
        self.assertFalse(self.svc.set_config(leverage=0)["ok"])
        self.assertTrue(self.svc.set_config(leverage=5)["ok"])

    def test_no_leverage_or_mode_change_with_open_positions(self):
        self.strat.signal["C0USDT"] = 1.0
        self.svc.run_once()
        self.assertFalse(self.svc.set_config(leverage=1)["ok"])
        self.assertFalse(self.svc.set_config(mode="REAL", confirm=True)["ok"])

    def test_real_requires_confirm_and_min_capital(self):
        self.assertFalse(self.svc.set_config(mode="REAL")["ok"])
        self.assertEqual(self.svc.snapshot()["mode"], "PAPER")
        self.assertTrue(self.svc.set_config(mode="REAL", confirm=True)["ok"])
        self.assertFalse(self.svc.set_config(enabled=True)["ok"])  # real_capital 0 < 50
        self.assertTrue(self.svc.set_config(real_capital=100, enabled=True)["ok"])

    def test_real_uses_callbacks_and_owned_symbols(self):
        self.svc.set_config(mode="REAL", confirm=True, real_capital=100, leverage=4)
        self.strat.signal["C3USDT"] = 1.0
        self.svc.run_once()
        self.assertEqual(self.opens, [("C3USDT", 10.0, 4, ap.STOP_PCT)])
        self.assertEqual(self.svc.owned_symbols(), {"C3USDT"})
        self.strat.signal["C3USDT"] = 0.0
        self.next_bar()
        self.svc.run_once()
        self.assertEqual(self.closes, ["C3USDT"])
        self.assertEqual(self.svc.owned_symbols(), set())

    def test_real_position_gone_on_exchange_is_synced_and_blocked(self):
        self.svc.set_config(mode="REAL", confirm=True, real_capital=100)
        self.strat.signal["C4USDT"] = 1.0
        self.svc.run_once()
        self.svc.sync_real(lambda s: {"positionAmt": "0"})
        snap = self.svc.snapshot()
        self.assertNotIn("C4USDT", snap["positions"])
        self.assertIn("C4USDT", snap["blocked"])

    def test_state_persists_across_restart(self):
        self.svc.set_config(leverage=2)
        self.strat.signal["C5USDT"] = 1.0
        self.svc.run_once()
        again = self._make()
        snap = again.snapshot()
        self.assertEqual(snap["leverage"], 2)
        self.assertIn("C5USDT", snap["positions"])

    def test_closed_frame_drops_unfinished_bar(self):
        frame = ap.closed_frame(klines(10), NOW * 1000)
        self.assertEqual(len(frame), 10)

    def test_real_strategy_compiles_and_decides(self):
        svc = ap.AutoPilotService(self.ex, now_fn=lambda: NOW, persistence_file=self.file)
        self.assertEqual(len(svc.universe), 10)
        self.ex.prices = {s: 100.0 for s in svc.universe}
        res = svc.run_once()
        self.assertEqual(res["state"], "decided")
        self.assertEqual(set(res["signal"]), set(svc.universe))


if __name__ == "__main__":
    unittest.main()
