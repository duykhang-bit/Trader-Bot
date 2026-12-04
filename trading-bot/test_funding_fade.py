"""Unit tests for funding_fade (paper only, no network)."""
import os
import tempfile
import unittest

import funding_fade as ff

H = ff.HOUR_MS


def bar(t, o, h, l, c):
    return [t, str(o), str(h), str(l), str(c), "0", t + H - 1]


class FakeEx:
    def __init__(self):
        self.funding = []
        self.klines = {}
        self.orders = 0
    def _get(self, path, params=None, signed=False):
        assert not signed, "paper module must only use public endpoints"
        if path == "/fapi/v1/ticker/24hr":
            return [{"symbol": "AAAUSDT", "quoteVolume": "100"}, {"symbol": "BBBUSDT", "quoteVolume": "50"}]
        if path == "/fapi/v1/fundingRate":
            return self.funding
        raise AssertionError(path)
    def get_klines(self, sym, interval, limit=100):
        return self.klines.get(sym, [])[-limit:]
    def place_market_order(self, *a, **k):
        self.orders += 1


class FundingFadeTests(unittest.TestCase):
    def setUp(self):
        self.ex = FakeEx()
        self.now = [100 * H / 1000]
        self.svc = ff.FundingFadeService(self.ex, now_fn=lambda: self.now[0],
                                         persistence_file=os.path.join(tempfile.mkdtemp(), "f.json"))

    def test_signal_needs_two_consecutive_extremes(self):
        self.assertEqual(ff.signal_from_prints([0.002]), 0)
        self.assertEqual(ff.signal_from_prints([0.0005, 0.002]), 0)
        self.assertEqual(ff.signal_from_prints([0.0016, 0.002]), -1)
        self.assertEqual(ff.signal_from_prints([-0.0016, -0.002]), 1)

    def test_short_flow_confirm_entry_and_tp(self):
        p1, p2 = 90 * H, 94 * H
        self.ex.funding = [{"symbol": "AAAUSDT", "fundingTime": p1, "fundingRate": "0.002"},
                           {"symbol": "AAAUSDT", "fundingTime": p2, "fundingRate": "0.0018"}]
        self.ex.klines["AAAUSDT"] = [bar(93 * H, 100, 101, 99, 100.5), bar(94 * H, 100.5, 102, 100, 101),
                                     bar(95 * H, 101, 101, 99, 99.5),    # red & lower close → confirm
                                     bar(96 * H, 99.5, 100, 98, 99)]     # entry = 99.5
        self.now[0] = 97 * H / 1000
        self.svc.run_once()
        snap = self.svc.snapshot()
        self.assertIn("AAAUSDT", snap["open"])
        self.assertEqual(snap["open"]["AAAUSDT"]["entry"], 99.5)
        self.assertEqual(snap["open"]["AAAUSDT"]["side"], -1)
        # TP 3% below entry hit
        self.ex.klines["AAAUSDT"].append(bar(97 * H, 99, 99.2, 96.0, 96.5))
        self.now[0] = 98 * H / 1000
        self.svc.run_once()
        snap = self.svc.snapshot()
        self.assertEqual(snap["open"], {})
        c = snap["closed"][-1]
        self.assertEqual(c["reason"], "TP")
        self.assertAlmostEqual(c["pnl_pct"], 3.0 - 0.16, places=2)
        self.assertEqual(snap["stats"]["wins"], 1)
        self.assertEqual(self.ex.orders, 0)

    def test_sl_and_funding_cost(self):
        t = {"symbol": "X", "side": -1, "entry": 100.0, "entry_ms": 10 * H}
        kl = [bar(10 * H, 100, 111, 99, 108)]
        res = ff.evaluate(t, kl, [(10 * H + 5, 0.002)], 12 * H)
        self.assertEqual(res["reason"], "SL")
        self.assertAlmostEqual(res["pnl_pct"], (-0.10 + 0.002 - 0.0016) * 100, places=4)

    def test_time_exit_after_48h(self):
        t = {"symbol": "X", "side": 1, "entry": 100.0, "entry_ms": 0}
        kl = [bar(i * H, 100, 100.5, 99.5, 100.2) for i in range(48)]
        res = ff.evaluate(t, kl, [], 60 * H)
        self.assertEqual(res["reason"], "TIME")

    def test_armed_expires_without_confirmation(self):
        self.ex.funding = [{"symbol": "AAAUSDT", "fundingTime": 80 * H, "fundingRate": "0.002"},
                           {"symbol": "AAAUSDT", "fundingTime": 84 * H, "fundingRate": "0.002"}]
        self.ex.klines["AAAUSDT"] = [bar(i * H, 100, 101, 99.5, 100 + (i - 80) * 0.1) for i in range(80, 99)]
        self.now[0] = 99 * H / 1000
        self.svc.run_once()
        snap = self.svc.snapshot()
        self.assertEqual(snap["open"], {})
        self.assertEqual(snap["armed"], {})


if __name__ == "__main__":
    unittest.main()
