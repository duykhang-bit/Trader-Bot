"""Unit tests for autopilot_v2.AutoPilotV2Service (no network)."""
import os
import tempfile
import unittest
from unittest import mock

import numpy as np
import pandas as pd

import autopilot_v2 as ap2

BAR = ap2.BAR_MS
NOW = 1_800_000_000
SYMS = list(ap2.UNIVERSE)


def klines(now_ms, n=450, slope=0.002):
    last_open = (now_ms // BAR) * BAR - BAR
    rows = []
    for i in range(n):
        o = last_open - (n - 1 - i) * BAR
        p = 100.0 * (1 + slope) ** i
        rows.append([o, p, p * 1.01, p * 0.99, p, 1000, o + BAR - 1])
    return rows


class FakeExchange:
    def __init__(self, clock):
        self.clock = clock
        self.prices = {s: 100.0 for s in SYMS}
        self.orders = []

    def get_klines(self, symbol, interval, limit=500):
        return klines(self.clock[0] * 1000)

    def get_ticker_price(self, symbol):
        return self.prices[symbol]

    def place_market_order(self, *a, **k):
        self.orders.append(a)


class V2Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = os.path.join(self.tmp.name, "ap2.json")
        self.clock = [NOW]
        self.ex = FakeExchange(self.clock)
        self.sig = {s: 0 for s in SYMS}
        self.info = {s: {"high": 101.0, "low": 99.0, "close": 100.0, "atr": 2.0} for s in SYMS}  # 4×ATR = 8%
        patcher = mock.patch.object(ap2, "signals", lambda frames: (dict(self.sig), {k: dict(v) for k, v in self.info.items()}))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = {"open": [], "close": [], "move": []}
        self.svc = self._make()

    def tearDown(self):
        self.tmp.cleanup()

    def _make(self):
        c = self.calls
        return ap2.AutoPilotV2Service(
            self.ex, now_fn=lambda: self.clock[0], persistence_file=self.file, default_mode="PAPER",
            open_callback=lambda *a, **k: (c["open"].append(a) or {"ok": True, "qty": 1.0, "entry": 100.0, "sl": a[4]}),
            close_callback=lambda s, p: (c["close"].append(s) or {"ok": True, "exit": 100.0}),
            move_stop_callback=lambda s, p, new: (c["move"].append((s, round(new, 6))) or {"ok": True}))

    def next_bar(self):
        self.clock[0] += BAR // 1000

    def pos(self, s):
        return self.svc.snapshot()["positions"].get(s)

    def test_defaults(self):
        snap = self.svc.snapshot()
        self.assertEqual((snap["enabled"], snap["mode"], snap["risk_pct"], snap["leverage"]), (False, "PAPER", 0.01, 5))

    def test_risk_sizing_long_and_short(self):
        self.sig.update({"BTCUSDT": 1, "ETHUSDT": -1})
        self.svc.run_once()
        lng, sht = self.pos("BTCUSDT"), self.pos("ETHUSDT")
        # risk 1% / stop 8% → notional 12.5% of $200 = $25
        self.assertAlmostEqual(lng["notional"], 25.0)
        self.assertAlmostEqual(lng["margin"], 5.0)
        self.assertAlmostEqual(lng["stop"], lng["entry"] * 0.92)
        self.assertEqual(sht["side"], -1)
        self.assertAlmostEqual(sht["stop"], sht["entry"] * 1.08)
        self.assertEqual(self.ex.orders, [])
        self.assertEqual(self.calls["open"], [])

    def test_loss_at_stop_is_about_risk_pct(self):
        self.sig["SOLUSDT"] = 1
        self.svc.run_once()
        p = self.pos("SOLUSDT")
        self.ex.prices["SOLUSDT"] = p["stop"] * 0.999
        self.svc.check_stops()
        pnl = self.svc.snapshot()["closed"][-1]["pnl"]
        self.assertAlmostEqual(pnl, -2.0, delta=0.1)   # 1% of $200 + fees

    def test_notional_cap(self):
        self.info["BTCUSDT"]["atr"] = 0.05             # stop 0.2% → capped at 50% of equity
        self.sig["BTCUSDT"] = 1
        self.svc.run_once()
        self.assertAlmostEqual(self.pos("BTCUSDT")["notional"], 100.0)

    def test_trailing_moves_only_in_favour(self):
        self.sig.update({"BTCUSDT": 1, "ETHUSDT": -1})
        self.svc.run_once()
        l0, s0 = self.pos("BTCUSDT")["stop"], self.pos("ETHUSDT")["stop"]
        self.info["BTCUSDT"].update(high=110.0)       # 110 − 6 = 104 > 92
        self.info["ETHUSDT"].update(low=90.0)         # 90 + 6 = 96 < 108
        self.ex.prices.update({"BTCUSDT": 108.0, "ETHUSDT": 92.0})
        self.next_bar()
        self.svc.run_once()
        self.assertAlmostEqual(self.pos("BTCUSDT")["stop"], 104.0)
        self.assertAlmostEqual(self.pos("ETHUSDT")["stop"], 96.0)
        self.info["BTCUSDT"].update(high=100.0)       # would loosen → ignored
        self.info["ETHUSDT"].update(low=100.0)
        self.next_bar()
        self.svc.run_once()
        self.assertAlmostEqual(self.pos("BTCUSDT")["stop"], 104.0)
        self.assertAlmostEqual(self.pos("ETHUSDT")["stop"], 96.0)
        self.assertLess(l0, 104.0)
        self.assertGreater(s0, 96.0)

    def test_trailing_beyond_price_closes(self):
        self.sig["BTCUSDT"] = 1
        self.svc.run_once()
        self.info["BTCUSDT"].update(high=120.0)       # new stop 114, price 105
        self.ex.prices["BTCUSDT"] = 105.0
        self.next_bar()
        self.svc.run_once()
        self.assertIsNone(self.pos("BTCUSDT"))
        self.assertIn("trailing", self.svc.snapshot()["closed"][-1]["reason"])

    def test_flip_long_to_short_after_profit(self):
        self.sig["BTCUSDT"] = 1
        self.svc.run_once()
        self.ex.prices["BTCUSDT"] = 105.0
        self.sig["BTCUSDT"] = -1
        self.next_bar()
        self.svc.run_once()
        self.assertEqual(self.pos("BTCUSDT")["side"], -1)
        self.assertEqual(self.svc.snapshot()["closed"][-1]["side"], 1)

    def test_stop_blocks_same_side_until_reset(self):
        self.sig["XRPUSDT"] = -1
        self.svc.run_once()
        self.ex.prices["XRPUSDT"] = self.pos("XRPUSDT")["stop"] * 1.001
        self.svc.check_stops()
        self.assertEqual(self.svc.snapshot()["blocked"], {"XRPUSDT": -1})
        self.ex.prices["XRPUSDT"] = 100.0
        self.next_bar()
        self.svc.run_once()
        self.assertIsNone(self.pos("XRPUSDT"))
        self.sig["XRPUSDT"] = 0
        self.next_bar()
        self.svc.run_once()
        self.assertEqual(self.svc.snapshot()["blocked"], {})
        self.sig["XRPUSDT"] = -1
        for _ in range(ap2.LOSS_COOLDOWN_BARS - 2):   # vẫn trong 6 nến nghỉ sau lệnh lỗ
            self.next_bar()
            self.svc.run_once()
            self.assertIsNone(self.pos("XRPUSDT"))
        self.next_bar()
        self.svc.run_once()
        self.assertEqual(self.pos("XRPUSDT")["side"], -1)

    def test_hold_while_trend_intact_even_if_adx_drops(self):
        self.sig["SOLUSDT"] = -1
        self.svc.run_once()
        self.sig["SOLUSDT"] = 0                      # ADX tụt: không còn tín hiệu VÀO
        self.info["SOLUSDT"]["keep"] = -1            # nhưng EMA + BTC vẫn giảm → GIỮ
        self.next_bar()
        self.svc.run_once()
        self.assertEqual(self.pos("SOLUSDT")["side"], -1)
        self.info["SOLUSDT"]["keep"] = 0             # xu hướng đảo → đóng
        self.next_bar()
        self.svc.run_once()
        self.assertIsNone(self.pos("SOLUSDT"))
        self.assertEqual(self.svc.snapshot()["closed"][-1]["reason"], "xu hướng đảo")

    def test_loss_cooldown_six_bars_then_reenter(self):
        self.sig["ADAUSDT"] = 1
        self.svc.run_once()
        self.ex.prices["ADAUSDT"] = 97.0             # đóng lỗ do xu hướng đảo
        self.info["ADAUSDT"]["keep"] = 0
        self.sig["ADAUSDT"] = 0
        self.next_bar()
        self.svc.run_once()
        self.assertIsNone(self.pos("ADAUSDT"))
        self.info["ADAUSDT"].pop("keep")
        self.sig["ADAUSDT"] = 1
        self.ex.prices["ADAUSDT"] = 100.0
        for _ in range(ap2.LOSS_COOLDOWN_BARS - 1):
            self.next_bar()
            self.svc.run_once()
            self.assertIsNone(self.pos("ADAUSDT"))
        self.next_bar()
        self.svc.run_once()
        self.assertEqual(self.pos("ADAUSDT")["side"], 1)

    def test_profit_close_has_no_cooldown(self):
        self.sig["BNBUSDT"] = 1
        self.svc.run_once()
        self.ex.prices["BNBUSDT"] = 110.0
        self.sig["BNBUSDT"] = 0
        self.next_bar()
        self.svc.run_once()
        self.assertIsNone(self.pos("BNBUSDT"))
        self.assertEqual(self.svc.snapshot()["cool_until"], {})

    def test_pyramid_adds_once_and_raises_stop(self):
        self.sig["BTCUSDT"] = 1
        self.svc.run_once()
        first = self.pos("BTCUSDT")
        self.info["BTCUSDT"].update(close=103.0, high=103.5)   # +3 ≥ 1×ATR(2) từ lần vào
        self.ex.prices["BTCUSDT"] = 103.0
        self.next_bar()
        self.svc.run_once()
        p = self.pos("BTCUSDT")
        self.assertEqual(p["units"], 2)
        self.assertGreater(p["qty"], first["qty"] * 1.9)
        self.assertAlmostEqual(p["stop"], max(103.5 - 6.0, 103.0 * 0.92))  # chặt hơn giữa trailing và 4×ATR, không nới
        self.assertGreater(p["entry"], first["entry"])           # giá vào trung bình tăng
        self.info["BTCUSDT"].update(close=110.0, high=110.5)   # đã đủ 2 phần → không nhồi nữa
        self.ex.prices["BTCUSDT"] = 110.0
        self.next_bar()
        self.svc.run_once()
        self.assertEqual(self.pos("BTCUSDT")["units"], 2)

    def test_pyramid_stop_uses_add_level_when_tighter(self):
        self.sig["BNBUSDT"] = 1
        self.svc.run_once()
        self.info["BNBUSDT"].update(close=110.0, high=110.0, atr=1.0)  # trail 107, add-stop 110−4=106 → giữ 107
        self.ex.prices["BNBUSDT"] = 110.0
        self.next_bar()
        self.svc.run_once()
        self.assertAlmostEqual(self.pos("BNBUSDT")["stop"], 107.0)
        self.info["BNBUSDT"].update(close=112.0, high=112.0, atr=0.4)  # đủ 2 phần: chỉ trailing 110.8
        self.ex.prices["BNBUSDT"] = 112.0
        self.next_bar()
        self.svc.run_once()
        self.assertAlmostEqual(self.pos("BNBUSDT")["stop"], 112.0 - 1.2)

    def test_pyramid_short_and_off_switch(self):
        self.svc.set_config(pyramid=False)
        self.sig["ETHUSDT"] = -1
        self.svc.run_once()
        self.info["ETHUSDT"].update(close=96.0, low=95.5)
        self.ex.prices["ETHUSDT"] = 96.0
        self.next_bar()
        self.svc.run_once()
        self.assertEqual(self.pos("ETHUSDT")["units"], 1)          # tắt → không nhồi
        self.svc.set_config(pyramid=True)
        self.info["ETHUSDT"].update(close=95.0, low=94.5)
        self.ex.prices["ETHUSDT"] = 95.0
        self.next_bar()
        self.svc.run_once()
        p = self.pos("ETHUSDT")
        self.assertEqual(p["units"], 2)
        self.assertAlmostEqual(p["stop"], min(94.5 + 6.0, 95.0 * 1.08))

    def test_pyramid_real_uses_add_callback(self):
        adds = []
        self.svc.add_callback = lambda *a: (adds.append(a) or {"ok": True, "qty": 1.0, "entry": 103.0, "sl": a[5]})
        self.svc.set_config(mode="REAL", enabled=True, confirm=True, real_capital=200)
        self.sig["SOLUSDT"] = 1
        self.svc.run_once()
        self.info["SOLUSDT"].update(close=103.0, high=103.5)
        self.ex.prices["SOLUSDT"] = 103.0
        self.next_bar()
        self.svc.run_once()
        sym, side, notional, lev, _pos, stop = adds[0]
        self.assertEqual((sym, side, lev), ("SOLUSDT", "LONG", 5))
        self.assertAlmostEqual(stop, max(103.5 - 6.0, 103.0 * 0.92))
        p = self.pos("SOLUSDT")
        self.assertEqual((p["units"], p["qty"]), (2, 2.0))
        self.assertAlmostEqual(p["entry"], 101.5)
        self.assertEqual(self.calls["move"], [])                  # SL do add_callback đặt, không đặt 2 lần

    def test_failed_add_keeps_trailing_only(self):
        self.svc.add_callback = lambda *a: {"ok": False, "error": "thiếu tiền"}
        self.svc.set_config(mode="REAL", enabled=True, confirm=True, real_capital=200)
        self.sig["SOLUSDT"] = 1
        self.svc.run_once()
        self.info["SOLUSDT"].update(close=103.0, high=103.5)   # trail = 103.5 − 6 = 97.5
        self.ex.prices["SOLUSDT"] = 103.0
        self.next_bar()
        self.svc.run_once()
        self.assertEqual(self.pos("SOLUSDT")["units"], 1)
        self.assertEqual(self.calls["move"], [("SOLUSDT", 97.5)])

    def test_overext_delays_entry(self):
        self.sig["ETHUSDT"] = -1
        self.info["ETHUSDT"]["no_short"] = True
        self.svc.run_once()
        self.assertIsNone(self.pos("ETHUSDT"))
        self.assertTrue(any(e["kind"] == "skip" and "ETHUSDT" in e["msg"] for e in self.svc.snapshot()["events"]))
        self.info["ETHUSDT"]["no_short"] = False
        self.next_bar()
        self.svc.run_once()
        self.assertEqual(self.pos("ETHUSDT")["side"], -1)

    def test_overext_is_side_specific(self):
        self.sig["ETHUSDT"] = 1
        self.info["ETHUSDT"]["no_short"] = True
        self.svc.run_once()
        self.assertEqual(self.pos("ETHUSDT")["side"], 1)

    def test_overext_does_not_block_pyramid_add(self):
        self.sig["BTCUSDT"] = 1
        self.svc.run_once()
        self.info["BTCUSDT"].update(close=103.0, high=103.5, no_long=True)   # +1.5×ATR, đang quá đà
        self.ex.prices["BTCUSDT"] = 103.0
        self.next_bar()
        self.svc.run_once()
        self.assertEqual(self.pos("BTCUSDT")["units"], 2)

    def test_open_risk_cap_limits_new_entries(self):
        self.svc.set_config(risk_pct=0.015)                       # ~1.5% mỗi lệnh → trần 12% vừa 8 lệnh
        self.sig.update({s: 1 for s in SYMS})
        self.svc.run_once()
        snap = self.svc.snapshot()
        self.assertEqual(len(snap["positions"]), 8)
        self.assertTrue(any("rủi ro mở" in e["msg"] for e in snap["events"]))
        with self.svc._lock:
            heat = self.svc._open_risk(self.ex.prices, 200.0)
        self.assertLessEqual(heat, ap2.MAX_OPEN_RISK + 1e-9)

    def test_open_risk_cap_blocks_pyramid_add(self):
        self.svc.set_config(risk_pct=0.015)
        self.sig.update({s: 1 for s in SYMS[:8]})               # 8 lệnh ≈ 12% rủi ro mở (sát trần)
        self.svc.run_once()
        self.info["BTCUSDT"].update(close=103.0, high=103.5)    # đủ điều kiện nhồi
        self.ex.prices["BTCUSDT"] = 103.0
        self.next_bar()
        self.svc.run_once()
        # nhồi thêm 1.5% sẽ vượt 12% → không nhồi, chỉ trailing
        self.assertEqual(self.pos("BTCUSDT")["units"], 1)

    def test_stop_in_profit_counts_zero_open_risk(self):
        self.sig["BTCUSDT"] = 1
        self.svc.run_once()
        with self.svc._lock:
            self.svc._data["positions"]["BTCUSDT"]["stop"] = 101.0   # SL đã qua giá vào
            heat = self.svc._open_risk({"BTCUSDT": 105.0}, 200.0)
        p = self.pos("BTCUSDT")
        self.assertAlmostEqual(heat, p["qty"] * 4.0 / 200.0)            # chỉ phần lời có thể trả lại

    def test_real_uses_callbacks(self):
        self.svc.set_config(mode="REAL", enabled=True, confirm=True, real_capital=200)
        self.sig["ETHUSDT"] = -1
        self.svc.run_once()
        sym, side, notional, lev, stop = self.calls["open"][0]
        self.assertEqual((sym, side, lev), ("ETHUSDT", "SHORT", 5))
        self.assertAlmostEqual(notional, 25.0)
        self.assertAlmostEqual(stop, 108.0)
        self.assertEqual(self.svc.owned_symbols(), {"ETHUSDT"})
        self.info["ETHUSDT"].update(low=90.0)
        self.ex.prices["ETHUSDT"] = 92.0
        self.next_bar()
        self.svc.run_once()
        self.assertEqual(self.calls["move"], [("ETHUSDT", 96.0)])
        self.sig["ETHUSDT"] = 0
        self.next_bar()
        self.svc.run_once()
        self.assertEqual(self.calls["close"], ["ETHUSDT"])
        self.assertEqual(self.svc.owned_symbols(), set())

    def test_disabled_real_service_manages_owned_position_without_new_entries(self):
        self.svc.set_config(mode="REAL", enabled=True, confirm=True, real_capital=200)
        self.sig["ETHUSDT"] = -1
        self.svc.run_once()
        self.assertEqual(len(self.calls["open"]), 1)

        self.svc.set_config(enabled=False)
        self.info["ETHUSDT"].update(low=90.0, keep=-1)
        self.ex.prices["ETHUSDT"] = 92.0
        self.sig["BTCUSDT"] = 1
        self.next_bar()
        self.svc.run_once()

        self.assertEqual(self.calls["move"], [("ETHUSDT", 96.0)])
        self.assertEqual(len(self.calls["open"]), 1)
        self.assertIsNone(self.pos("BTCUSDT"))

    def test_sync_real_removes_and_blocks(self):
        self.svc.set_config(mode="REAL", enabled=True, confirm=True, real_capital=200)
        self.sig["ETHUSDT"] = -1
        self.svc.run_once()
        self.svc.sync_real(lambda s: {"positionAmt": "0"})
        snap = self.svc.snapshot()
        self.assertEqual(snap["positions"], {})
        self.assertEqual(snap["blocked"], {"ETHUSDT": -1})

    def test_config_validation(self):
        self.assertTrue(self.svc.set_config(risk_pct=1)["ok"])
        self.assertEqual(self.svc.snapshot()["risk_pct"], 0.01)
        self.assertTrue(self.svc.set_config(risk_pct=0.015)["ok"])
        self.assertTrue(self.svc.set_config(risk_pct=0.03)["ok"])
        self.assertFalse(self.svc.set_config(mode="REAL")["ok"])
        self.assertTrue(self.svc.set_config(mode="REAL", confirm=True)["ok"])
        self.assertFalse(self.svc.set_config(enabled=True)["ok"])
        self.assertTrue(self.svc.set_config(enabled=True, confirm=True)["ok"])       # không còn tối thiểu $50
        self.assertTrue(self.svc.set_config(real_capital=20, enabled=True, confirm=True)["ok"])

    def test_persists(self):
        self.sig["BTCUSDT"] = -1
        self.svc.run_once()
        self.assertEqual(self._make().snapshot()["positions"]["BTCUSDT"]["side"], -1)


class RealOnlyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = os.path.join(self.tmp.name, "ap2.json")
        self.clock = [NOW]
        self.ex = FakeExchange(self.clock)
        self.sig = {s: 0 for s in SYMS}
        self.info = {s: {"high": 101.0, "low": 99.0, "close": 100.0, "atr": 2.0} for s in SYMS}
        patcher = mock.patch.object(ap2, "signals", lambda frames: (dict(self.sig), {k: dict(v) for k, v in self.info.items()}))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.opens = []
        self.equity = [300.0]

    def tearDown(self):
        self.tmp.cleanup()

    def make(self):
        return ap2.AutoPilotV2Service(
            self.ex, now_fn=lambda: self.clock[0], persistence_file=self.file, equity_fn=lambda: self.equity[0],
            open_callback=lambda *a, **k: (self.opens.append(a) or {"ok": True, "qty": 1.0, "entry": 100.0, "sl": a[4]}))

    def test_capital_share_splits_base(self):
        svc = ap2.AutoPilotV2Service(self.ex, now_fn=lambda: self.clock[0], persistence_file=self.file,
                                     equity_fn=lambda: self.equity[0], capital_share_fn=lambda: 0.7)
        svc.set_config(real_capital=1000)
        self.assertAlmostEqual(svc._real_base(), 700.0)
        self.assertAlmostEqual(svc.full_base(), 1000.0)
        sizing = svc.snapshot()["sizing"]
        self.assertEqual((sizing["full_base"], sizing["share"], sizing["base"]), (1000.0, 0.7, 700.0))
    def test_capital_share_default_is_full(self):
        svc = self.make()
        svc.set_config(real_capital=1000)
        self.assertAlmostEqual(svc._real_base(), 1000.0)
    def test_capital_share_error_keeps_last_and_clamps(self):
        share = [0.6]
        def fn():
            if share[0] is None:
                raise RuntimeError("boom")
            return share[0]
        svc = ap2.AutoPilotV2Service(self.ex, now_fn=lambda: self.clock[0], persistence_file=self.file,
                                     capital_share_fn=fn)
        svc.set_config(real_capital=1000)
        self.assertAlmostEqual(svc._real_base(), 600.0)
        share[0] = None
        self.assertAlmostEqual(svc._real_base(), 600.0)
        share[0] = 1.5
        self.assertAlmostEqual(svc._real_base(), 1000.0)
        share[0] = -0.2
        self.assertAlmostEqual(svc._real_base(), 0.0)
    def test_default_is_real_and_paper_rejected(self):
        svc = self.make()
        self.assertEqual(svc.snapshot()["mode"], "REAL")
        self.assertFalse(svc.snapshot()["enabled"])
        self.assertFalse(svc.set_config(mode="PAPER")["ok"])
        self.assertFalse(svc.set_config(enabled=True)["ok"])
        self.assertTrue(svc.set_config(enabled=True, confirm=True)["ok"])

    def test_corrupt_state_stays_disabled(self):
        with open(self.file, "w", encoding="utf-8") as fh:
            fh.write('{"enabled": "yes", "mode": "REAL"}')
        svc = self.make()
        self.assertFalse(svc.snapshot()["enabled"])

    def test_saved_paper_state_migrates_to_real(self):
        import json
        with open(self.file, "w") as fh:
            json.dump({"mode": "PAPER", "enabled": True, "positions": {"BTCUSDT": {"side": -1, "qty": 1, "entry": 100,
                       "stop": 108, "opened_at": 0}}}, fh)
        snap = self.make().snapshot()
        self.assertEqual((snap["mode"], snap["enabled"], snap["positions"]), ("REAL", False, {}))

    def test_capital_auto_uses_wallet_equity(self):
        svc = self.make()
        svc.set_config(enabled=True, confirm=True)
        self.sig["ETHUSDT"] = -1
        svc.run_once()
        _, _, notional, lev, _ = self.opens[0]
        self.assertAlmostEqual(notional, 0.125 * 300.0)       # 1% rủi ro / SL 8% × số dư ví $300
        self.assertEqual(lev, 5)
        self.assertTrue(svc.snapshot()["capital_auto"])

    def test_manual_capital_overrides_wallet(self):
        svc = self.make()
        svc.set_config(real_capital=40)
        svc.set_config(enabled=True, confirm=True)
        self.sig["ETHUSDT"] = 1
        svc.run_once()
        self.assertAlmostEqual(self.opens[0][2], 0.125 * 40.0)

    def test_leverage_choice_and_stop_cap(self):
        svc = self.make()
        self.assertFalse(svc.set_config(leverage=7)["ok"])
        self.assertTrue(svc.set_config(leverage=20)["ok"])
        self.assertTrue(svc.set_config(enabled=True, confirm=True)["ok"])
        self.info["BTCUSDT"]["atr"] = 4.0                   # 4×ATR = 16% nhưng 20x → SL tối đa 4.5%
        self.sig["BTCUSDT"] = 1
        svc.run_once()
        sym, side, notional, lev, stop = self.opens[0]
        self.assertEqual(lev, 20)
        self.assertAlmostEqual(stop, 100.0 * (1 - 0.045))
        self.assertAlmostEqual(notional, 0.01 / 0.045 * 300.0)  # SL gần hơn → lệnh to hơn, rủi ro vẫn 1%

    def test_min_lot_passes_risk_capped_max_notional(self):
        calls = []
        svc = self.make()
        svc.open_callback = lambda *a, **k: (calls.append((a, k)) or {"ok": True, "qty": 0.05, "entry": 100.0, "sl": a[4]})
        self.equity[0] = 18.0
        svc.set_config(enabled=True, confirm=True)
        self.sig["SOLUSDT"] = -1
        svc.run_once()
        (sym, side, notional, lev, stop), kw = calls[0]
        self.assertAlmostEqual(notional, 18.0 * 0.01 / 0.08)            # theo rủi ro: $2.25
        self.assertAlmostEqual(kw["max_notional"], 18.0 * 0.03 / 0.08)  # trần lệnh nâng: $6.75
        self.assertAlmostEqual(svc.snapshot()["positions"]["SOLUSDT"]["notional"], 5.0)

    def test_min_lot_off_sends_no_max(self):
        calls = []
        svc = self.make()
        svc.set_config(min_lot=False)
        svc.set_config(enabled=True, confirm=True)
        svc.open_callback = lambda *a, **k: (calls.append(k) or {"ok": False, "error": "nhỏ"})
        self.sig["SOLUSDT"] = -1
        svc.run_once()
        self.assertEqual(calls, [{}])

    def test_paused_bot_keeps_bar_for_after_resume(self):
        on = [False]
        svc = self.make()
        svc.set_config(enabled=True, confirm=True)
        svc.can_trade_fn = lambda: on[0]
        self.sig["SOLUSDT"] = -1
        self.assertEqual(svc.run_once()["state"], "paused")
        self.assertEqual(self.opens, [])
        on[0] = True
        self.assertEqual(svc.run_once()["state"], "decided")       # cùng nến, vào được sau Resume
        self.assertEqual(len(self.opens), 1)

    def test_sizing_plan_for_web(self):
        svc = self.make()
        self.sig["SOLUSDT"] = -1
        svc.run_once()
        snap = svc.snapshot()
        self.assertEqual(snap["sizing"]["base"], 300.0)
        self.assertAlmostEqual(snap["sizing"]["loss_per_trade"], 3.0)
        r = snap["last_plan"]["SOLUSDT"]
        self.assertEqual((r["signal"], r["sl_pct"], r["notional"], r["margin"], r["loss"]), (-1, 8.0, 37.5, 7.5, 3.0))
        self.assertIn("BTCUSDT", snap["last_plan"])                    # cả coin chưa có tín hiệu

    def test_zero_wallet_does_not_trade(self):
        self.equity[0] = 0.0
        svc = self.make()
        self.sig["BTCUSDT"] = 1
        svc.run_once()
        self.assertEqual(self.opens, [])


class SignalTest(unittest.TestCase):
    def frames(self, slope):
        rows = klines(NOW * 1000, slope=slope)
        idx = pd.to_datetime([r[0] for r in rows], unit="ms", utc=True)
        df = pd.DataFrame({"open": [r[1] for r in rows], "high": [r[2] for r in rows], "low": [r[3] for r in rows],
                           "close": [r[4] for r in rows], "volume": [r[5] for r in rows]}, index=idx)
        return {s: df for s in SYMS}

    def test_uptrend_long_downtrend_short(self):
        up, _ = ap2.signals(self.frames(0.003))
        dn, info = ap2.signals(self.frames(-0.003))
        self.assertTrue(all(v == 1 for v in up.values()))
        self.assertTrue(all(v == -1 for v in dn.values()))
        self.assertTrue(all(np.isfinite(i["atr"]) and i["atr"] > 0 for i in info.values()))

    def test_overext_flags_present(self):
        sig, info = ap2.signals(self.frames(0.01))
        self.assertTrue(all(v == 1 for v in sig.values()))
        self.assertTrue(all(isinstance(i["no_long"], bool) and isinstance(i["no_short"], bool) for i in info.values()))


if __name__ == "__main__":
    unittest.main()
