"""Unit tests for autopilot_bab.AutoPilotBABService (no network, fake exchange)."""
import inspect
import json
import math
import os
import tempfile
import threading
import unittest
import zlib
from unittest import mock
import numpy as np
import requests
import autopilot_bab as bab
DAY = bab.DAY_MS
T0 = 20_000 * 86_400            # một mốc 00:00 UTC (giây)
DS = 86_400
def make_rows(day_open_ms_list, closes):
    return [[o, c, c, c, c, 1.0, o + DAY - 1] for o, c in zip(day_open_ms_list, closes)]
class FakeExchange:
    def __init__(self, clock):
        self.clock = clock
        self.positions = {}          # symbol -> [amt_signed, entry, mark]
        self.pos_queue = {}          # symbol -> scripted get_position results
        self.pos_raise = set()
        self.orders = []             # market orders
        self.market_fail = {}        # symbol -> "raise" | "none"
        self.stop_fail = {}          # symbol -> "raise" | "none"
        self.stops = []
        self.algo_open = {}          # algoId -> symbol
        self.orders_open = []        # regular open orders
        self.delete_mode = None      # "raise" | "none"
        self.deletes = []
        self.algo_listing = None
        self.prices = {}
        self.lev_calls = []
        self.lev_override = {}
        self.balance = 1e6
        self.kmode = {}
        self.beta = {}
        self.calls = []
        self.n = 0
    # positions
    def get_position(self, symbol):
        self.calls.append(("get_position", symbol))
        q = self.pos_queue.get(symbol)
        if q:
            r = q.pop(0)
            if isinstance(r, Exception):
                raise r
            if r is None:
                return None
            amt, entry, mark = r
            return {"symbol": symbol, "positionAmt": str(amt), "entryPrice": str(entry), "markPrice": str(mark)}
        if symbol in self.pos_raise:
            raise RuntimeError("read fail")
        p = self.positions.get(symbol)
        if not p or p[0] == 0:
            return None
        return {"symbol": symbol, "positionAmt": str(p[0]), "entryPrice": str(p[1]), "markPrice": str(p[2])}
    def place_market_order(self, symbol, side, quantity, reduce_only=False, client_order_id=""):
        self.calls.append(("market", symbol))
        self.orders.append({"symbol": symbol, "side": side, "qty": quantity, "reduce_only": reduce_only})
        mode = self.market_fail.get(symbol)
        if mode == "raise":
            raise RuntimeError("order failed")
        if mode == "none":
            return None
        px = self.get_ticker_price(symbol)
        p = self.positions.setdefault(symbol, [0.0, px, px])
        sgn = 1 if side == "BUY" else -1
        if p[0] == 0:
            p[1] = px
        p[0] = round(p[0] + sgn * quantity, 10)
        self.n += 1
        return {"orderId": self.n, "avgPrice": str(px)}
    def place_stop_loss_order(self, symbol, side, quantity, stop_price):
        self.calls.append(("stop", symbol))
        self.stops.append({"symbol": symbol, "side": side, "qty": quantity, "stop": stop_price})
        mode = self.stop_fail.get(symbol)
        if mode == "raise":
            raise RuntimeError("stop failed")
        if mode == "none":
            return None
        self.n += 1
        self.algo_open[self.n] = symbol
        return {"algoId": self.n}
    def _delete(self, endpoint, params=None):
        self.calls.append(("delete", (params or {}).get("symbol")))
        self.deletes.append((endpoint, dict(params or {})))
        if self.delete_mode == "raise":
            raise RuntimeError("500")
        if self.delete_mode == "none":
            return None
        p = params or {}
        if "algoId" in p:
            self.algo_open.pop(p["algoId"], None)
        self.orders_open = [o for o in self.orders_open
                            if not (o.get("orderId") == p.get("orderId") and "orderId" in p)
                            and not (o.get("clientOrderId") == p.get("origClientOrderId") and "origClientOrderId" in p)]
        return {"code": 200}
    def _get(self, endpoint, params=None, signed=False):
        self.calls.append(("get", endpoint))
        if endpoint == "/fapi/v1/openAlgoOrders":
            if self.algo_listing is not None:
                return self.algo_listing
            return [{"algoId": i, "symbol": s} for i, s in self.algo_open.items()]
        if endpoint == "/fapi/v1/exchangeInfo":
            return {"symbols": [{"symbol": "SOLUSDT", "filters": [
                {"filterType": "LOT_SIZE", "stepSize": "0.01", "maxQty": "1000"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"}]}]}
        raise AssertionError(endpoint)
    def get_open_orders(self, symbol):
        self.calls.append(("open_orders", symbol))
        return [o for o in self.orders_open if o.get("symbol") == symbol]
    def set_leverage(self, symbol, lev):
        self.calls.append(("leverage", symbol))
        self.lev_calls.append((symbol, lev))
        return self.lev_override.get(symbol, lev)
    def get_account_balance(self):
        return self.balance
    def get_ticker_price(self, symbol):
        return self.prices.get(symbol, 100.0)
    # klines
    def beta_of(self, s):
        if s in self.beta:
            return self.beta[s]
        return 0.2 + 0.08 * bab.ALTS.index(s) if s in bab.ALTS else 1.0
    def get_klines(self, symbol, interval, limit=500):
        self.calls.append(("klines", symbol))
        mode = self.kmode.get(symbol)
        if mode == "raise":
            raise RuntimeError("timeout")
        if mode == "400":
            raise requests.HTTPError("400 Invalid symbol", response=mock.Mock(status_code=400))
        if mode == "none":
            return None
        now_ms = int(self.clock[0] * 1000)
        last_open = (now_ms // DAY) * DAY - DAY
        n = 30 if mode == "short" else limit
        opens = [last_open - (n - 1 - i) * DAY for i in range(n)] + [last_open + DAY]
        b, seed = self.beta_of(symbol), zlib.crc32(symbol.encode())
        p, closes = 100.0, []
        for o in opens:
            di = o // DAY
            rb = np.random.default_rng(int(di)).normal(0, 0.03)
            r = rb if symbol == bab.FACTOR else b * rb + np.random.default_rng([seed, int(di)]).normal(0, 0.002)
            p *= math.exp(r)
            closes.append(p)
        return make_rows(opens, closes)
class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = os.path.join(self.tmp.name, "bab.json")
        self.clock = [T0 + 600]
        self.ex = FakeExchange(self.clock)
        self.base = 1000.0
        self.can_trade = True
        self.free = 6
        self.notes, self.trades, self.sym_calls = [], [], []
        self.entries = []
        self.other = set()
        self.entry_mode = {}
        self.lots = {}
        self.sym_raise = False
    def tearDown(self):
        self.tmp.cleanup()
    def entry(self, symbol, side, qty, cid, allow_existing):
        self.entries.append({"symbol": symbol, "side": side, "qty": qty, "cid": cid, "allow_existing": allow_existing})
        if symbol in self.other:
            return False
        mode = self.entry_mode.get(symbol)
        if mode == "nofill":
            self.ex.orders_open.append({"symbol": symbol, "clientOrderId": cid, "reduceOnly": False})
            return {"orderId": 1}
        self.ex.place_market_order(symbol, side, qty)
        if mode == "late":
            self.ex.pos_queue[symbol] = [None]
        if mode == "fill_raise":
            raise RuntimeError("timeout after fill")
        if mode == "fill_raise_hidden":
            p = self.ex.positions[symbol]
            old = (p[0] - (qty if side == "BUY" else -qty), p[1], p[2])
            self.ex.pos_queue[symbol] = [old, old]
            raise RuntimeError("timeout after fill")
        return {"orderId": 99}
    def sym_cb(self, added=(), removed=()):
        self.sym_calls.append(("added", set(added)) if added else ("removed", set(removed)))
        if self.sym_raise:
            raise RuntimeError("cb boom")
    def make(self, **kw):
        args = dict(entry_fn=self.entry, capacity_fn=lambda: (self.free, 6), position_fn=self.ex.get_position,
                    full_base_fn=lambda: self.base, can_trade_fn=lambda: self.can_trade,
                    symbols_changed_fn=self.sym_cb, notify_fn=self.notes.append, trade_log_fn=self.trades.append,
                    lot_fn=lambda s: self.lots.get(s, (0.001, 1e6, 3, 5.0)), sleep_fn=lambda s: None,
                    now_fn=lambda: self.clock[0], persistence_file=self.file)
        args.update(kw)
        return bab.AutoPilotBABService(self.ex, **args)
    def seed(self, svc, s, side, qty, entry=100.0, lev=3, mark=None, live=None, ref=True):
        mark = mark or entry
        self.ex.positions[s] = [side * (qty if live is None else live), entry, mark]
        aid = None
        if ref:
            self.ex.n += 1
            aid = self.ex.n
            self.ex.algo_open[aid] = s
        svc._data["positions"][s] = {"side": side, "qty": qty, "entry": entry, "lev": lev,
                                     "stop": entry * (1 - side * min(0.25, 0.9 / lev)),
                                     "stop_ref": {"algoId": aid} if ref else None, "opened_at": 0,
                                     "unprotected": False, "critical_sent": False, "upnl": 0.0}
        return aid
    def enable(self, svc):
        r = svc.set_config(enabled=True, confirm=True)
        self.assertTrue(r["ok"], r)
    def market(self, reduce_only=None, symbol=None):
        return [o for o in self.ex.orders if (reduce_only is None or o["reduce_only"] == reduce_only)
                and (symbol is None or o["symbol"] == symbol)]
    def events(self, svc):
        return [e["msg"] for e in svc._data["events"]]
# ───────────────────────── item 2: pure functions ─────────────────────────
class PureTest(unittest.TestCase):
    def test_betas_match_cov_over_var(self):
        rng = np.random.default_rng(1)
        btc = 100 * np.exp(np.cumsum(rng.normal(0, 0.03, 31)))
        closes = {f"S{i}": 50 * np.exp(np.cumsum(rng.normal(0, 0.04, 31))) for i in range(5)}
        got = bab.betas(closes, btc)
        rb = np.diff(np.log(btc))
        for s, c in closes.items():
            ri = np.diff(np.log(c))
            self.assertAlmostEqual(got[s], np.cov(ri, rb)[0, 1] / np.var(rb, ddof=1), delta=1e-9)
    def test_betas_zero_btc_variance(self):
        self.assertEqual(bab.betas({"A": np.linspace(1, 2, 31)}, np.full(31, 100.0)), {})
    def _b(self, n):
        return {f"S{i:02d}": float(i) for i in range(n)}
    def test_build_legs_hysteresis_band(self):
        b = self._b(12)
        self.assertEqual(bab.build_legs(b, ["S03"], []), (["S03", "S00", "S01"], ["S11", "S10", "S09"]))
        self.assertEqual(bab.build_legs(b, ["S04"], [])[0], ["S04", "S00", "S01"])
        self.assertEqual(bab.build_legs(b, ["S05"], [])[0], ["S00", "S01", "S02"])
        self.assertEqual(bab.build_legs(b, [], ["S07"])[1], ["S07", "S11", "S10"])
        self.assertEqual(bab.build_legs(b, [], ["S06"])[1], ["S11", "S10", "S09"])
        lo, hi = bab.build_legs(b, ["S00", "S01", "S02", "S03"], ["S11", "S10", "S09", "S08"])
        self.assertEqual((len(lo), len(hi)), (3, 3))
    def test_build_legs_no_band_and_too_few(self):
        b = self._b(11)
        self.assertEqual(bab.build_legs(b, ["S03"], [])[0], ["S00", "S01", "S02"])
        self.assertEqual(bab.build_legs(self._b(7), [], []), ([], []))
        self.assertEqual(len(bab.build_legs(self._b(8), [], [])[0]), 3)
    def test_build_legs_ties_by_name(self):
        b = {s: 1.0 for s in ("D", "C", "B", "A", "E", "F", "G", "H")}
        self.assertEqual(bab.build_legs(b, [], []), (["A", "B", "C"], ["H", "G", "F"]))
    def test_leg_weights(self):
        b = {"L1": 0.4, "L2": 0.5, "L3": 0.6, "H1": 1.4, "H2": 1.5, "H3": 1.6}
        w, reason = bab.leg_weights(["L1", "L2", "L3"], ["H1", "H2", "H3"], b)
        self.assertEqual(reason, "")
        self.assertAlmostEqual(sum(abs(v) for v in w.values()), 1.0, delta=1e-9)
        lt = sum(w[s] for s in ("L1", "L2", "L3"))
        st = -sum(w[s] for s in ("H1", "H2", "H3"))
        self.assertAlmostEqual(lt / st, (1 / 0.5) / (1 / 1.5), delta=1e-9)
        self.assertAlmostEqual(w["L1"], w["L3"])
        self.assertAlmostEqual(w["H1"], w["H2"])
        self.assertLess(w["H1"], 0)
        b["L1"] = b["L2"] = b["L3"] = 0.04
        self.assertEqual(bab.leg_weights(["L1", "L2", "L3"], ["H1", "H2", "H3"], b), ({}, "beta trung bình ≤ 0.05"))
        self.assertEqual(bab.leg_weights([], [], b)[0], {})
    def test_parse_lot(self):
        s = {"symbol": "X", "filters": [{"filterType": "LOT_SIZE", "stepSize": "0.001", "maxQty": "1000"},
                                        {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.001", "maxQty": "120"},
                                        {"filterType": "MIN_NOTIONAL", "notional": "20"}]}
        self.assertEqual(bab.parse_lot(s), (0.001, 120.0, 3, 20.0))
        self.assertEqual(bab.parse_lot({"filters": [{"filterType": "LOT_SIZE", "stepSize": "1", "maxQty": "9"}]}),
                         (1.0, 9.0, 0, 5.0))
        with self.assertRaises(KeyError):
            bab.parse_lot({"symbol": "X", "filters": [{"filterType": "MIN_NOTIONAL", "notional": "5"}]})
        with self.assertRaises(StopIteration):
            next(x for x in [s] if x["symbol"] == "Y")
    def test_vn_full_date(self):
        self.assertEqual(bab.vn_full_date(0), "Thứ Năm, 01/01/1970 07:00 (giờ VN)")
        self.assertEqual(bab.vn_full_date(T0 + 17 * 3600), "Thứ Bảy, 05/10/2024 00:00 (giờ VN)")
        self.assertEqual(bab.vn_full_date(1_765_900_800), "Thứ Ba, 16/12/2025 23:00 (giờ VN)")
# ───────────────────────── item 3: skeleton ─────────────────────────
class ConfigTest(Base):
    def test_fresh_disabled_no_exchange_calls(self):
        exm = mock.Mock()
        svc = bab.AutoPilotBABService(exm, entry_fn=mock.Mock(), capacity_fn=mock.Mock(), position_fn=exm.get_position,
                                      persistence_file=self.file, now_fn=lambda: self.clock[0])
        self.assertFalse(svc.snapshot()["enabled"])
        svc.run_once()
        self.assertEqual(exm.method_calls, [])
    def test_bab_pct_validation(self):
        svc = self.make()
        for bad in (0.6, float("nan"), float("inf"), True, 0.05, "x"):
            r = svc.set_config(bab_pct=bad)
            self.assertFalse(r["ok"], bad)
            self.assertEqual(r["msg"], r["error"])
        self.assertTrue(svc.set_config(bab_pct=30)["ok"])
        self.assertEqual(svc._data["bab_pct"], 0.30)
        self.assertTrue(svc.set_config(bab_pct=0.2)["ok"])
        self.assertEqual(svc._data["bab_pct"], 0.2)
    def test_leverage_validation(self):
        svc = self.make()
        for bad in (7, 2.5, float("nan"), True, 0):
            self.assertFalse(svc.set_config(leverage=bad)["ok"], bad)
        self.assertTrue(svc.set_config(leverage=5.0)["ok"])
        self.assertEqual(svc._data["leverage"], 5)
    def test_enable_rules(self):
        svc = self.make()
        r = svc.set_config(enabled=True)
        self.assertFalse(r["ok"])
        self.assertIn("xác nhận", r["msg"])
        self.assertFalse(self.make(full_base_fn=None).set_config(enabled=True, confirm=True)["ok"])
        self.base = 0
        self.assertFalse(svc.set_config(enabled=True, confirm=True)["ok"])
        self.base = 1000
        self.enable(svc)
        self.assertEqual((svc._data["start_capital"], svc._data["peak"]), (300.0, 300.0))
        svc._data["peak"] = 350.0
        r = svc.set_config(enabled=True, confirm=True)
        self.assertEqual((r["ok"], r["msg"]), (True, "BAB đang bật"))
        self.assertEqual(svc._data["peak"], 350.0)
    def test_enable_with_new_pct_same_call(self):
        svc = self.make()
        self.assertTrue(svc.set_config(enabled=True, bab_pct=0.5, confirm=True)["ok"])
        self.assertEqual(svc._data["start_capital"], 500.0)
    def test_enable_rejected_while_closing(self):
        svc = self.make()
        svc._data["close_all"] = True
        self.assertFalse(svc.set_config(enabled=True, confirm=True)["ok"])
        svc._data["close_all"] = False
        self.seed(svc, "SOLUSDT", 1, 1.0)
        r = svc.set_config(enabled=True, confirm=True)
        self.assertFalse(r["ok"])
        self.assertIn("đang đóng", r["msg"])
    def test_disable_sets_close_all(self):
        svc = self.make()
        self.enable(svc)
        svc._data["signals"] = {"1": {}}
        r = svc.set_config(enabled=False)
        self.assertTrue(r["ok"])
        self.assertEqual((svc._data["enabled"], svc._data["close_all"], svc._data["signals"]), (False, True, {}))
    def test_pct_change_while_enabled_shifts_reference(self):
        svc = self.make()
        self.enable(svc)
        svc._data["peak"] = 320.0
        svc.set_config(bab_pct=0.4)
        self.assertAlmostEqual(svc._data["start_capital"], 400.0)
        self.assertAlmostEqual(svc._data["peak"], 420.0)
    def test_capital_split_with_v2(self):
        import autopilot_v2 as ap2
        svc = self.make()
        v2 = ap2.AutoPilotV2Service(object(), persistence_file=os.path.join(self.tmp.name, "v2.json"),
                                    capital_share_fn=lambda: 1 - svc.capital_share())
        v2.set_config(real_capital=1000)
        svc.full_base_fn = v2.full_base
        self.assertAlmostEqual(v2._real_base(), 1000.0)
        self.enable(svc)
        self.assertAlmostEqual(v2._real_base(), 700.0)
        self.assertAlmostEqual(svc.sleeve_capital(), 300.0)
        svc.set_config(enabled=False)
        svc._data["close_all"] = False
        self.assertAlmostEqual(v2._real_base(), 1000.0)
    def test_persistence_roundtrip(self):
        svc = self.make()
        self.enable(svc)
        self.seed(svc, "SOLUSDT", -1, 2.0)
        svc._data["peak"] = 333.0
        svc._data["signals"] = {"123": {"day": 123, "weights": {}}}
        svc._persist()
        d = self.make()._data
        self.assertEqual((d["enabled"], d["peak"], d["bab_pct"]), (True, 333.0, 0.3))
        self.assertEqual(d["positions"]["SOLUSDT"]["qty"], 2.0)
        self.assertIn("123", d["signals"])
    def test_corrupt_file_defaults(self):
        with open(self.file, "w") as fh:
            fh.write("{not json")
        svc = self.make()
        self.assertFalse(svc._data["enabled"])
        self.assertTrue(any(f.startswith("bab.json.corrupt-") for f in os.listdir(self.tmp.name)))
        self.assertIn("File trạng thái lỗi, chạy mặc định (TẮT)", self.events(svc))
    def test_invalid_saved_config_disables(self):
        with open(self.file, "w") as fh:
            json.dump({"enabled": True, "bab_pct": 0.9, "leverage": 3}, fh)
        d = self.make()._data
        self.assertEqual((d["enabled"], d["bab_pct"]), (False, 0.3))
    def test_snapshot_keys(self):
        svc = self.make()
        svc._data["orphan_stops"] = [{"symbol": "X", "ref": {"algoId": 1}, "since": 5, "keep_while_side": 1}]
        snap = svc.snapshot()
        self.assertNotIn("equity", snap)
        for k in ("enabled", "bab_pct", "leverage", "capital", "full_base", "sleeve_equity", "drawdown_pct",
                  "positions", "orphan_stops", "signal", "legs", "rows", "next_rebalance_ts", "last_exec",
                  "events", "closed", "max_dd", "stop_pct", "backtest_note", "version", "realized"):
            self.assertIn(k, snap)
        self.assertEqual(snap["orphan_stops"], [{"symbol": "X", "since": 5, "kept": True}])
        self.assertEqual(snap["capital"], 300.0)
    def test_worker_thread_name(self):
        svc = self.make()
        with mock.patch.object(svc, "run_once"):
            t = svc.start()
            self.assertEqual(t.name, "autopilot-bab")
            svc.stop()
# ───────────────────────── item 4: safety core ─────────────────────────
class SafetyTest(Base):
    S = "SOLUSDT"
    def test_reduce_opposite_side_not_owned(self):
        svc = self.make()
        self.seed(svc, self.S, 1, 1.0)
        self.ex.positions[self.S][0] = -1.0
        self.assertEqual(svc._reduce(self.S), "not_owned")
        self.assertEqual(self.market(), [])
        self.assertNotIn(self.S, svc._data["positions"])
        self.assertEqual(self.ex.algo_open, {})
        self.assertTrue(any("bỏ quản lý" in n for n in self.notes))
    def test_same_side_larger_keeps_stop_until_flat(self):
        svc = self.make()
        aid = self.seed(svc, self.S, 1, 1.0, live=2.0)
        svc.run_once()
        self.assertNotIn(self.S, svc._data["positions"])
        self.assertIn(aid, self.ex.algo_open)
        self.assertEqual(svc._data["orphan_stops"][0]["keep_while_side"], 1)
        self.assertTrue(svc.snapshot()["orphan_stops"][0]["kept"])
        svc.run_once()
        self.assertIn(aid, self.ex.algo_open)
        self.ex.positions[self.S][0] = 0
        svc.run_once()
        self.assertNotIn(aid, self.ex.algo_open)
        self.assertEqual(svc._data["orphan_stops"], [])
        self.assertEqual(self.market(), [])
    def test_reduce_rejects_larger_qty(self):
        svc = self.make()
        self.seed(svc, self.S, 1, 1.0)
        self.assertEqual(svc._reduce(self.S, qty=2.0), "rejected")
        self.assertEqual(self.market(), [])
    def test_reduce_already_flat(self):
        svc = self.make()
        aid = self.seed(svc, self.S, 1, 1.0)
        self.ex.positions[self.S][0] = 0
        self.assertEqual(svc._reduce(self.S), "done")
        self.assertNotIn(aid, self.ex.algo_open)
        self.assertIn(("removed", {self.S}), self.sym_calls)
        self.assertEqual(len(self.notes), 1)
        self.assertEqual(len(svc._data["closed"]), 1)
    def test_reduce_none_result_failed(self):
        svc = self.make()
        self.seed(svc, self.S, 1, 1.0)
        self.ex.market_fail[self.S] = "none"
        self.assertEqual(svc._reduce(self.S), "failed")
        self.assertIn(self.S, svc._data["positions"])
        self.assertEqual(svc._data["closed"], [])
    def test_unrelated_positions_untouched(self):
        svc = self.make()
        self.enable(svc)
        self.ex.positions["XYZUSDT"] = [5.0, 10.0, 10.0]
        self.seed(svc, self.S, 1, 1.0)
        svc.set_config(enabled=False)
        svc.run_once()
        self.assertEqual([o["symbol"] for o in self.ex.orders], [self.S])
        self.assertEqual(self.ex.positions["XYZUSDT"][0], 5.0)
    def test_stop_fail_then_side_flips_before_flatten(self):
        svc = self.make()
        self.seed(svc, self.S, 1, 1.0)
        self.ex.stop_fail[self.S] = "raise"
        self.ex.pos_queue[self.S] = [(1.0, 100.0, 100.0)]
        self.ex.positions[self.S][0] = -1.0
        self.assertTrue(svc._place_stop(self.S))
        self.assertEqual(self.market(), [])
        self.assertNotIn(self.S, svc._data["positions"])
    def test_same_side_add_then_stop_failure_flattens_bab_qty(self):
        svc = self.make()
        self.seed(svc, self.S, 1, 1.0, live=2.5)
        self.ex.stop_fail[self.S] = "none"
        svc._place_stop(self.S)
        self.assertEqual([o["qty"] for o in self.market(True)], [1.0])
        self.assertEqual(len(self.ex.stops), 3)
        self.assertNotIn(self.S, svc._data["positions"])
    def test_stop_distance_by_leverage(self):
        svc = self.make()
        self.seed(svc, self.S, 1, 1.0, lev=3, ref=False)
        self.assertTrue(svc._place_stop(self.S))
        self.assertAlmostEqual(self.ex.stops[-1]["stop"], 75.0)
        self.seed(svc, "ETHUSDT", -1, 1.0, lev=5, ref=False)
        svc._place_stop("ETHUSDT")
        self.assertAlmostEqual(self.ex.stops[-1]["stop"], 118.0)
        self.assertEqual(self.ex.stops[-1]["side"], "BUY")
    def test_new_stop_before_old_cancel(self):
        svc = self.make()
        old = self.seed(svc, self.S, 1, 1.0)
        svc._place_stop(self.S)
        kinds = [c[0] for c in self.ex.calls if c[0] in ("stop", "delete")]
        self.assertEqual(kinds, ["stop", "delete"])
        self.assertEqual(len(self.ex.algo_open), 1)
        self.assertNotIn(old, self.ex.algo_open)
        self.assertEqual(svc._data["positions"][self.S]["stop_ref"], {"algoId": list(self.ex.algo_open)[0]})
    def test_stop_none_three_times_closes(self):
        svc = self.make()
        self.seed(svc, self.S, -1, 2.0)
        self.ex.stop_fail[self.S] = "none"
        self.assertTrue(svc._place_stop(self.S))
        self.assertEqual(len(self.ex.stops), 3)
        self.assertEqual([(o["side"], o["qty"]) for o in self.market(True)], [("BUY", 2.0)])
        self.assertNotIn(self.S, svc._data["positions"])
    def test_mark_past_stop_flatten_fails_retried(self):
        svc = self.make()
        self.seed(svc, self.S, 1, 1.0, mark=70.0)
        self.ex.market_fail[self.S] = "raise"
        self.assertFalse(svc._place_stop(self.S))
        self.assertTrue(svc._data["positions"][self.S]["unprotected"])
        self.assertEqual(self.ex.stops, [])
        self.assertEqual(len(self.market()), 5)
        self.assertEqual(sum("KHẨN CẤP" in n for n in self.notes), 1)
        svc.run_once()
        self.assertEqual(len(self.market()), 10)
        self.assertEqual(sum("KHẨN CẤP" in n for n in self.notes), 1)
    def test_stop_failure_telegram_once_per_episode(self):
        svc = self.make()
        self.seed(svc, self.S, 1, 1.0)
        self.ex.stop_fail[self.S] = "raise"
        self.ex.market_fail[self.S] = "raise"
        self.assertFalse(svc._place_stop(self.S))
        svc.run_once()
        svc.run_once()
        self.assertEqual(sum("không đặt được SL" in n for n in self.notes), 1)
        self.assertEqual(sum("KHẨN CẤP" in n for n in self.notes), 1)
        self.ex.stop_fail.pop(self.S)
        svc.run_once()
        p = svc._data["positions"][self.S]
        self.assertEqual((p["unprotected"], p["critical_sent"]), (False, False))
    def test_cancel_fails_goes_to_orphans_then_retried(self):
        svc = self.make()
        aid = self.seed(svc, self.S, 1, 1.0)
        self.ex.positions[self.S][0] = 0
        self.ex.delete_mode = "raise"
        svc.run_once()
        self.assertNotIn(self.S, svc._data["positions"])
        self.assertEqual(svc._data["orphan_stops"][0]["ref"], {"algoId": aid})
        self.assertEqual(sum("chưa hủy được SL cũ" in n for n in self.notes), 1)
        svc.run_once()
        self.assertEqual(sum("chưa hủy được SL cũ" in n for n in self.notes), 1)
        self.ex.delete_mode = None
        svc.run_once()
        self.assertEqual(svc._data["orphan_stops"], [])
        self.assertNotIn(aid, self.ex.algo_open)
        self.assertIn(f"Đã hủy SL cũ của BAB {self.S}", self.events(svc))
    def test_cancel_raises_but_listing_empty(self):
        svc = self.make()
        self.ex.delete_mode = "raise"
        self.ex.algo_listing = {"total": 0, "orders": []}
        self.assertTrue(svc._cancel_stop(self.S, {"algoId": 5}))
        self.ex.algo_listing = {"total": 1, "orders": [{"algoId": "5"}]}
        self.assertFalse(svc._cancel_stop(self.S, {"algoId": 5}))
        self.ex.algo_listing = "garbage"
        self.assertFalse(svc._cancel_stop(self.S, {"algoId": 5}))
    def test_reduce_all_with_smaller_live_qty(self):
        svc = self.make()
        self.seed(svc, self.S, 1, 2.0, live=1.0)
        self.assertEqual(svc._reduce(self.S), "done")
        self.assertEqual([o["qty"] for o in self.market(True)], [1.0])
        self.assertNotIn(self.S, svc._data["positions"])
        self.assertEqual(self.ex.stops, [])
        self.assertEqual(svc._data["closed"][-1]["qty"], 2.0)
    def test_partial_reduce_replaces_stop(self):
        svc = self.make()
        old = self.seed(svc, self.S, 1, 2.0)
        self.assertEqual(svc._reduce(self.S, qty=0.5), "done")
        self.assertAlmostEqual(svc._data["positions"][self.S]["qty"], 1.5)
        self.assertEqual(self.ex.stops[-1]["qty"], 1.5)
        self.assertNotIn(old, self.ex.algo_open)
        self.assertEqual(len(self.ex.algo_open), 1)
    def test_reconcile_flat_books_with_telegram(self):
        svc = self.make()
        self.seed(svc, self.S, 1, 1.0, mark=90.0)
        svc._data["marks"][self.S] = 90.0
        self.ex.positions[self.S][0] = 0
        svc.run_once()
        self.assertEqual(len(svc._data["closed"]), 1)
        self.assertAlmostEqual(svc._data["closed"][0]["exit"], 90.0)
        self.assertTrue(any("đã đóng trên sàn" in n for n in self.notes))
    def test_reconcile_partial_close(self):
        svc = self.make()
        old = self.seed(svc, self.S, -1, 2.0, live=1.2)
        svc.run_once()
        self.assertAlmostEqual(svc._data["positions"][self.S]["qty"], 1.2)
        self.assertEqual(self.ex.stops[-1]["qty"], 1.2)
        self.assertNotIn(old, self.ex.algo_open)
        self.assertEqual(len(svc._data["closed"]), 1)
    def test_raising_callback_does_not_stop_close(self):
        svc = self.make()
        self.sym_raise = True
        svc.notify_fn = mock.Mock(side_effect=RuntimeError("tg down"))
        self.seed(svc, self.S, 1, 1.0)
        self.ex.positions[self.S][0] = 0
        self.assertEqual(svc._reduce(self.S), "done")
        self.assertNotIn(self.S, svc._data["positions"])
    def test_close_all_while_paused(self):
        svc = self.make()
        self.enable(svc)
        self.seed(svc, self.S, 1, 1.0)
        self.seed(svc, "ETHUSDT", -1, 2.0)
        svc.set_config(enabled=False)
        self.can_trade = False
        svc.run_once()
        self.assertEqual(sorted(o["symbol"] for o in self.market(True)), ["ETHUSDT", self.S])
        self.assertEqual(svc._data["positions"], {})
        self.assertFalse(svc._data["close_all"])
        self.assertEqual(svc.capital_share(), 0.0)
# ───────────────────────── item 5: entries ─────────────────────────
class EntryTest(Base):
    S = "SOLUSDT"
    def test_entry_gate_rejects(self):
        svc = self.make()
        self.enable(svc)
        self.other.add(self.S)
        r = svc._enter(self.S, 1, 1.0, False, 100.0)
        self.assertIn("EntryGate chặn", r)
        self.assertEqual(svc._data["inflight"], {})
        self.assertEqual(self.sym_calls, [("added", {self.S}), ("removed", {self.S})])
    def test_precheck_foreign_order_no_leverage(self):
        svc = self.make()
        self.enable(svc)
        self.ex.orders_open.append({"symbol": self.S, "reduceOnly": False, "orderId": 7})
        r = svc._enter(self.S, 1, 1.0, False, 100.0)
        self.assertEqual(r, "coin đang có vị thế/lệnh chờ của tính năng khác")
        self.assertEqual(self.ex.lev_calls, [])
        self.assertEqual(self.entries, [])
    def test_leverage_not_granted(self):
        svc = self.make()
        self.enable(svc)
        self.ex.lev_override[self.S] = 2
        self.assertEqual(svc._enter(self.S, 1, 1.0, False, 100.0), "Binance không cho 3x")
        self.assertEqual(self.entries, [])
    def test_open_adopted_with_stop_and_trade_log(self):
        svc = self.make()
        self.enable(svc)
        self.assertEqual(svc._enter(self.S, -1, 0.5, False, 100.0), "sent")
        p = svc._data["positions"][self.S]
        self.assertEqual((p["side"], p["qty"]), (-1, 0.5))
        self.assertEqual(len(self.ex.algo_open), 1)
        self.assertEqual(len(self.trades), 1)
        t = self.trades[0]
        self.assertEqual((t["side"], t["status"], t["note"], t["tp"]), ("SHORT", "OPEN", "autopilot_bab", 0))
        self.assertAlmostEqual(t["sl"], 125.0)
        self.assertEqual(svc._data["inflight"], {})
        self.assertEqual(self.ex.lev_calls, [(self.S, 3)])
    def test_fill_then_raise_adopted(self):
        svc = self.make()
        self.enable(svc)
        self.entry_mode[self.S] = "fill_raise"
        self.assertEqual(svc._enter(self.S, 1, 0.5, False, 100.0), "sent")
        self.assertIn(self.S, svc._data["positions"])
        self.assertEqual(len(self.ex.algo_open), 1)
    def test_late_fill_seen_on_reread(self):
        svc = self.make()
        self.enable(svc)
        self.entry_mode[self.S] = "late"
        svc._enter(self.S, 1, 0.5, False, 100.0)
        self.assertIn(self.S, svc._data["positions"])
        self.assertFalse(any("không khớp" in m for m in self.events(svc)))
    def test_never_fills_cancel_by_cid(self):
        svc = self.make()
        self.enable(svc)
        self.entry_mode[self.S] = "nofill"
        svc._enter(self.S, 1, 0.5, False, 100.0)
        cid = svc._data["inflight"][self.S]["cid"]
        self.assertTrue(cid.startswith("bab_"))
        self.assertIn(self.S, svc.owned_symbols())
        self.clock[0] += 241
        self.ex.delete_mode = "raise"
        svc._resolve_intent(self.S)
        self.assertIn(self.S, svc._data["inflight"])
        self.ex.delete_mode = None
        svc._resolve_intent(self.S)
        self.assertIn(("/fapi/v1/order", {"symbol": self.S, "origClientOrderId": cid}), self.ex.deletes)
        self.assertEqual(svc._data["inflight"], {})
        self.assertIn(("removed", {self.S}), self.sym_calls)
    def test_increase_fill_raise_adopted_next_loop(self):
        svc = self.make()
        self.enable(svc)
        old = self.seed(svc, self.S, 1, 1.0)
        self.entry_mode[self.S] = "fill_raise_hidden"
        self.assertEqual(svc._enter(self.S, 1, 0.5, True, 100.0), "sent")
        self.assertIn(self.S, svc._data["inflight"])
        self.assertTrue(self.entries[-1]["allow_existing"])
        svc.run_once()
        self.assertEqual(svc._data["inflight"], {})
        self.assertAlmostEqual(svc._data["positions"][self.S]["qty"], 1.5)
        self.assertFalse(any("bỏ quản lý" in m for m in self.events(svc)))
        self.assertEqual(len(self.ex.algo_open), 1)
        self.assertNotIn(old, self.ex.algo_open)
        self.assertEqual(self.trades, [])
        self.assertEqual(self.ex.lev_calls, [])
    def test_orphan_blocks_enter(self):
        svc = self.make()
        self.enable(svc)
        svc._data["orphan_stops"].append({"symbol": self.S, "ref": {"algoId": 1}, "since": 0, "keep_while_side": None})
        self.assertEqual(svc._enter(self.S, 1, 1.0, False, 100.0), "SL cũ của BAB chưa hủy được")
        self.assertEqual(self.entries, [])
    def test_persisted_intent_adopted_by_new_instance(self):
        svc = self.make()
        svc._data["inflight"][self.S] = {"side": 1, "qty": 0.5, "cid": "bab_1", "ts": self.clock[0], "prev_qty": 0,
                                         "lev": 3, "wait_logged": False}
        svc._persist()
        self.ex.positions[self.S] = [0.5, 100.0, 100.0]
        svc2 = self.make()
        svc2.run_once()
        self.assertIn(self.S, svc2._data["positions"])
        self.assertEqual(len(self.ex.algo_open), 1)
    def test_lot_from_exchange_info(self):
        svc = self.make(lot_fn=None)
        self.assertEqual(svc.lot_fn(self.S), (0.01, 1000.0, 2, 5.0))
        svc.lot_fn(self.S)
        self.assertEqual(sum(1 for c in self.ex.calls if c == ("get", "/fapi/v1/exchangeInfo")), 1)
        with self.assertRaises(StopIteration):
            svc.lot_fn("NOPEUSDT")
# ───────────────────────── item 6: signal ─────────────────────────
class SignalTest(Base):
    def D(self):
        return bab.AutoPilotBABService._day_bounds(self.clock[0])[1]
    def test_grace_window_uses_previous_day(self):
        svc = self.make()
        self.clock[0] = T0 + 180
        rec = svc._compute_signal(self.clock[0])
        self.assertIsNotNone(rec)
        self.assertEqual(rec["day"], T0 * 1000 - 2 * DAY)
        self.assertEqual(rec["exec_at"], (rec["day"] + 2 * DAY) / 1000 + 300)
        self.clock[0] = T0 + 600
        self.assertEqual(svc._compute_signal(self.clock[0])["day"], T0 * 1000 - DAY)
    def test_ranking_and_skips(self):
        svc = self.make()
        self.ex.kmode["SUIUSDT"] = "short"
        self.ex.kmode["OPUSDT"] = "400"
        rec = svc._compute_signal(self.clock[0])
        self.assertEqual(rec["skipped"]["SUIUSDT"], "ít hơn 31 nến ngày")
        self.assertTrue(rec["skipped"]["OPUSDT"].startswith("lỗi tải nến"))
        self.assertEqual(rec["long"], ["DOGEUSDT", "SOLUSDT", "BNBUSDT"])
        self.assertEqual(rec["short"], ["1000PEPEUSDT", "ARBUSDT", "INJUSDT"])
        self.assertAlmostEqual(rec["betas"]["SOLUSDT"], 0.28, delta=0.03)
        self.assertAlmostEqual(sum(abs(v) for v in rec["weights"].values()), 1.0, delta=1e-9)
        self.assertEqual(rec["hyst_source"], "none")
    def test_alt_raising_skipped_on_fourth_loop(self):
        svc = self.make()
        self.ex.kmode["ETHUSDT"] = "raise"
        for _ in range(3):
            self.assertIsNone(svc._compute_signal(self.clock[0]))
        rec = svc._compute_signal(self.clock[0])
        self.assertIsNotNone(rec)
        self.assertTrue(rec["skipped"]["ETHUSDT"].startswith("lỗi tải nến"))
        self.assertNotIn("ETHUSDT", rec["betas"])
    def test_alt_none_counts_failure(self):
        svc = self.make()
        self.ex.kmode["XRPUSDT"] = "none"
        self.assertIsNone(svc._compute_signal(self.clock[0]))
        self.assertEqual(svc._data["kline_fail"]["counts"]["XRPUSDT"], 1)
        self.assertEqual(svc._data["signals"], {})
    def test_btc_none_sets_error(self):
        svc = self.make()
        self.ex.kmode["BTCUSDT"] = "none"
        self.assertIsNone(svc._compute_signal(self.clock[0]))
        self.assertIn("Thiếu dữ liệu BTC", svc._data["error"])
        svc._compute_signal(self.clock[0])
        self.assertEqual(sum("Thiếu dữ liệu BTC" in m for m in self.events(svc)), 1)
    def test_hysteresis_sources(self):
        svc = self.make()
        D = self.D()
        svc._data["signals"][str(D - DAY)] = {"day": D - DAY, "long": ["XRPUSDT"], "short": [],
                                              "weights": {"XRPUSDT": 0.5}}
        rec = svc._compute_signal(self.clock[0])
        self.assertEqual(rec["hyst_source"], "signal")
        self.assertIn("XRPUSDT", rec["long"])
        svc._data["signals"] = {str(D - DAY): {"day": D - DAY, "long": ["XRPUSDT"], "short": [], "weights": {}}}
        rec = svc._compute_signal(self.clock[0])
        self.assertEqual(rec["long"], ["DOGEUSDT", "SOLUSDT", "BNBUSDT"])
        svc._data["signals"] = {}
        self.seed(svc, "XRPUSDT", 1, 1.0)
        rec = svc._compute_signal(self.clock[0])
        self.assertEqual(rec["hyst_source"], "positions")
        self.assertIn("XRPUSDT", rec["long"])
    def test_signal_computed_while_paused_keeps_two(self):
        svc = self.make()
        self.enable(svc)
        self.can_trade = False
        for i in range(3):
            self.clock[0] = T0 + 600 + i * DS
            svc.run_once()
        self.assertEqual(len(svc._data["signals"]), 2)
        self.assertEqual(self.ex.orders, [])
# ───────────────────────── item 7: execution / risk ─────────────────────────
class ExecTest(Base):
    def due(self):
        return bab.AutoPilotBABService._day_bounds(self.clock[0])[1] - DAY
    def inject(self, svc, weights, day=None):
        day = self.due() if day is None else day
        long = [s for s, w in weights.items() if w > 0]
        short = [s for s, w in weights.items() if w < 0]
        svc._data["signals"][str(day)] = {"day": day, "weights": weights, "long": long, "short": short,
                                          "betas": {}, "flat_reason": "" if weights else "beta trung bình ≤ 0.05",
                                          "exec_at": (day + 2 * DAY) / 1000 + 300}
    def summaries(self):
        return [n for n in self.notes if "BAB rebalance" in n]
    def test_one_day_delay(self):
        svc = self.make()
        self.enable(svc)
        svc.run_once()                                   # D+1 00:10: signal D computed
        D = T0 * 1000 - DAY
        self.assertIn(str(D), svc._data["signals"])
        self.assertEqual(self.ex.orders, [])
        self.clock[0] = T0 + DS + 60                     # D+2 00:01 (grace)
        svc.run_once()
        self.assertEqual(self.ex.orders, [])
        self.clock[0] = T0 + DS + 360                    # D+2 00:06
        svc.run_once()
        self.assertEqual(len(self.market(False)), 6)
        self.assertEqual(svc._data["last_exec_day"], D)
        self.assertEqual(len(self.summaries()), 1)
        self.assertIn("Thứ", self.summaries()[0])
        n = len(self.ex.orders)
        svc.run_once()
        self.assertEqual(len(self.ex.orders), n)
        self.clock[0] = T0 + 3 * DS + 360
        svc.run_once()
        self.assertEqual(len(self.ex.orders), n)
        self.assertTrue(any("đã quá hạn" in m for m in self.events(svc)))
        self.assertEqual(len(self.summaries()), 1)
    def test_min_notional_and_max_qty(self):
        svc = self.make()
        self.enable(svc)
        self.lots["SOLUSDT"] = (0.001, 1e6, 3, 100.0)
        self.lots["ETHUSDT"] = (0.001, 0.1, 3, 5.0)
        self.inject(svc, {"SOLUSDT": 0.25, "ETHUSDT": 0.25, "XRPUSDT": -0.5})
        svc.run_once()
        self.assertEqual(self.market(symbol="SOLUSDT"), [])
        self.assertEqual([o["qty"] for o in self.market(symbol="ETHUSDT")], [0.1])
        le = svc._data["last_exec"]
        self.assertIn({"symbol": "SOLUSDT", "reason": "dưới min notional"}, le["skipped"])
        self.assertEqual([p["note"] for p in le["placed"] if p["symbol"] == "ETHUSDT"], ["giới hạn maxQty sàn"])
        self.assertTrue(any("SOL: dưới min notional" in m for m in self.summaries()))
    def test_rebalance_threshold(self):
        svc = self.make()
        self.enable(svc)
        self.seed(svc, "SOLUSDT", 1, 1.0)
        self.inject(svc, {"SOLUSDT": 110 / 300})
        svc.run_once()
        self.assertEqual(self.ex.orders, [])
        self.assertIn("không thay đổi (mọi chênh lệch < 20%)", self.summaries()[0])
        svc._data["last_exec_day"] = 0
        self.inject(svc, {"SOLUSDT": 150 / 300})
        svc.run_once()
        self.assertEqual([round(e["qty"], 6) for e in self.entries], [0.5])
        self.assertAlmostEqual(svc._data["positions"]["SOLUSDT"]["qty"], 1.5)
    def test_reduce_and_flat_signal(self):
        svc = self.make()
        self.enable(svc)
        self.seed(svc, "SOLUSDT", 1, 2.0)
        self.seed(svc, "ETHUSDT", -1, 1.0)
        self.inject(svc, {"SOLUSDT": 100 / 300})
        svc.run_once()
        self.assertEqual(sorted((o["symbol"], o["qty"]) for o in self.market(True)), [("ETHUSDT", 1.0), ("SOLUSDT", 1.0)])
        svc._data["last_exec_day"] = 0
        self.inject(svc, {})
        svc.run_once()
        self.assertEqual(svc._data["positions"], {})
        self.assertIn("Tín hiệu phẳng", self.summaries()[-1])
    def test_pause_blocks_execution_logs_once(self):
        svc = self.make()
        self.enable(svc)
        self.inject(svc, {"SOLUSDT": 0.5, "ETHUSDT": -0.5})
        self.can_trade = False
        svc.run_once()
        svc.run_once()
        self.assertEqual(self.ex.orders, [])
        self.assertEqual(sum("bot đang Pause" in m for m in self.events(svc)), 1)
        self.can_trade = True
        svc.run_once()
        self.assertEqual(len(self.market(False)), 2)
    def test_max_loss_closes_all_even_paused(self):
        svc = self.make()
        self.enable(svc)
        self.seed(svc, "SOLUSDT", 1, 3.0, mark=69.0)
        self.can_trade = False
        svc.run_once()
        self.assertFalse(svc._data["enabled"])
        self.assertEqual(svc._data["positions"], {})
        self.assertEqual(len(self.market(True)), 1)
        self.assertTrue(any("BAB dừng" in n for n in self.notes))
        self.assertIn("Sụt", svc._data["halted_reason"])
    def test_max_loss_uses_stale_upnl_after_five_failures(self):
        svc = self.make()
        self.enable(svc)
        self.seed(svc, "SOLUSDT", 1, 3.0, mark=69.0)
        self.seed(svc, "ETHUSDT", 1, 1.0)
        self.ex.pos_raise.add("ETHUSDT")
        for _ in range(4):
            svc.run_once()
            self.assertTrue(svc._data["enabled"])
        svc.run_once()
        self.assertFalse(svc._data["enabled"])
        self.assertIn("Dùng giá cũ của ETHUSDT cho kiểm tra sụt tối đa", self.events(svc))
        self.assertNotIn("SOLUSDT", svc._data["positions"])
    def test_rerun_on_new_instance_no_duplicates(self):
        svc = self.make()
        self.enable(svc)
        self.inject(svc, {"SOLUSDT": 0.5, "ETHUSDT": -0.5})
        svc.run_once()
        n = len(self.ex.orders)
        self.assertEqual(n, 2)
        self.make().run_once()
        self.assertEqual(len(self.ex.orders), n)
        svc2 = self.make()
        svc2._data["last_exec_day"] = 0            # crash mid-execution
        svc2._data["exec_in_progress"] = self.due()
        svc2._persist()
        svc3 = self.make()
        self.assertTrue(any("Tiếp tục thực thi dở" in m for m in self.events(svc3)))
        svc3.run_once()
        self.assertEqual(len(self.ex.orders), n)
    def test_capacity_all_or_nothing(self):
        svc = self.make()
        self.enable(svc)
        self.seed(svc, "SOLUSDT", 1, 0.1)
        self.free = 1
        self.inject(svc, {"SOLUSDT": 0.3, "ETHUSDT": 0.2, "XRPUSDT": -0.25, "DOGEUSDT": -0.25})
        svc.run_once()
        self.assertEqual([e["symbol"] for e in self.entries], ["SOLUSDT"])
        sk = svc._data["last_exec"]["skipped"]
        self.assertTrue(all("thiếu chỗ" in x["reason"] for x in sk if x["symbol"] != "SOLUSDT"))
        self.assertEqual(svc._data["last_exec"]["capacity"], {"free": 1, "max": 6})
    def test_capacity_error_skips_opens(self):
        svc = self.make(capacity_fn=mock.Mock(side_effect=RuntimeError("openOrders trống")))
        self.enable(svc)
        self.inject(svc, {"SOLUSDT": 0.5, "ETHUSDT": -0.5})
        svc.run_once()
        self.assertEqual(self.entries, [])
        self.assertIn("không kiểm tra được số lệnh", svc._data["last_exec"]["skipped"][0]["reason"])
    def test_flip_with_failed_close_skips_open(self):
        svc = self.make()
        self.enable(svc)
        self.seed(svc, "SOLUSDT", 1, 1.0)
        self.ex.market_fail["SOLUSDT"] = "raise"
        self.inject(svc, {"SOLUSDT": -0.5})
        svc.run_once()
        self.assertIn({"symbol": "SOLUSDT", "reason": "chưa đóng được chiều cũ"}, svc._data["last_exec"]["skipped"])
        self.assertEqual(self.ex.lev_calls, [])
        self.assertEqual(self.entries, [])
        self.assertEqual(len(self.summaries()), 1)
    def test_flip_success_opens_new_side(self):
        svc = self.make()
        self.enable(svc)
        self.seed(svc, "SOLUSDT", 1, 1.0)
        self.inject(svc, {"SOLUSDT": -0.5})
        svc.run_once()
        self.assertEqual(svc._data["positions"]["SOLUSDT"]["side"], -1)
        self.assertAlmostEqual(svc._data["positions"]["SOLUSDT"]["qty"], 1.5)
        self.assertEqual(len(self.summaries()), 1)
    def test_snapshot_rows_and_equity(self):
        svc = self.make()
        self.enable(svc)
        self.inject(svc, {"SOLUSDT": 0.5, "ETHUSDT": -0.5})
        svc.run_once()
        snap = svc.snapshot()
        rows = {r["symbol"]: r for r in snap["rows"]}
        self.assertIn("SOLUSDT", rows)
        self.assertIsInstance(snap["sleeve_equity"], float)
        self.assertEqual(snap["next_rebalance_ts"], snap["signal"]["exec_at"])
# ───────────────────────── item 9: dashboard ─────────────────────────
class DashboardTest(Base):
    def setUp(self):
        super().setUp()
        import web_dashboard as web
        self.web = web
        self.svc = self.make()
        self._old = (web._state, web._lock)
        web._state = {"_autopilot_bab_service": self.svc}
        web._lock = threading.RLock()
        web.app.config["TESTING"] = True
        self.client = web.app.test_client()
    def tearDown(self):
        self.web._state, self.web._lock = self._old
        super().tearDown()
    def login(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
    def post(self, body=None, raw=None):
        if raw is not None:
            return self.client.post("/api/autopilot-bab/config", data=raw, content_type="application/json")
        return self.client.post("/api/autopilot-bab/config", json=body)
    def test_requires_auth(self):
        self.assertEqual(self.post({"bab_pct": 0.3}).status_code, 401)
    def test_validation(self):
        self.login()
        r = self.post({"bab_pct": 0.6})
        self.assertEqual(r.status_code, 400)
        self.assertTrue(r.get_json()["msg"])
        self.assertEqual(self.post({"leverage": 7}).status_code, 400)
        self.assertEqual(self.post({"enabled": "yes"}).status_code, 400)
        self.assertEqual(self.post({"bab_pct": "0.3"}).status_code, 400)
        self.assertEqual(self.post(raw='{"bab_pct": NaN}').status_code, 400)
        self.assertEqual(self.post(raw='{"leverage": Infinity}').status_code, 400)
        self.assertEqual(self.post(raw='[1]').status_code, 400)
        r = self.post({"bab_pct": 0.2, "leverage": 2})
        self.assertEqual(r.status_code, 200)
        self.assertEqual((self.svc._data["bab_pct"], self.svc._data["leverage"]), (0.2, 2))
        r = self.post({"enabled": True})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.post({"enabled": True, "confirm": True}).status_code, 200)
        self.assertTrue(self.svc._data["enabled"])
    def test_missing_service_503(self):
        self.login()
        self.web._state = {}
        self.assertEqual(self.post({"bab_pct": 0.3}).status_code, 503)
    def test_state_and_page(self):
        res = self.web._get_autopilot_safe("_autopilot_bab_service")
        self.assertTrue(res["available"], res)
        self.assertIsInstance(res["sleeve_equity"], (int, float))
        self.assertIn('"autopilot_bab": _get_autopilot_safe("_autopilot_bab_service")',
                      inspect.getsource(self.web.api_state))
        self.login()
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("BAB (trung tính BTC)", r.get_data(as_text=True))
    def test_pro_html_jinja_safe_bab_block(self):
        import pro_dashboard
        html = pro_dashboard.PRO_HTML
        i = html.index("function renderBab")
        block = html[i:html.index("function refreshAll")]
        for tok in ("{{", "{%", "{#"):
            self.assertNotIn(tok, block)
# ───────────────────────── code review fixes (F1–F5) ─────────────────────────
class ReviewFixTest(Base):
    S = "SOLUSDT"
    def test_f1_restart_before_first_stop_places_stop(self):
        svc = self.make()
        self.ex.positions[self.S] = [1.0, 100.0, 100.0]
        svc._data["inflight"][self.S] = {"side": 1, "qty": 1.0, "cid": "bab_1", "ts": self.clock[0],
                                         "prev_qty": 0.0, "lev": 3, "wait_logged": False}
        with mock.patch.object(svc, "_place_stop", return_value=False):   # "crash" trước khi có SL
            svc._resolve_intent(self.S)
        with open(self.file) as fh:
            self.assertTrue(json.load(fh)["positions"][self.S]["unprotected"])
        svc2 = self.make()
        svc2.run_once()
        p = svc2._data["positions"][self.S]
        self.assertFalse(p["unprotected"])
        self.assertIn(p["stop_ref"]["algoId"], self.ex.algo_open)
    def test_f1_new_fill_persisted_unprotected_until_stop(self):
        svc = self.make()
        seen = []
        orig = self.ex.place_stop_loss_order
        def spy(*a):
            with open(self.file) as fh:
                seen.append(json.load(fh)["positions"][self.S]["unprotected"])
            return orig(*a)
        self.ex.place_stop_loss_order = spy
        self.ex.positions[self.S] = [1.0, 100.0, 100.0]
        svc._data["inflight"][self.S] = {"side": 1, "qty": 1.0, "cid": "bab_1", "ts": self.clock[0],
                                         "prev_qty": 0.0, "lev": 3, "wait_logged": False}
        svc._resolve_intent(self.S)
        self.assertEqual(seen, [True])
        self.assertFalse(svc._data["positions"][self.S]["unprotected"])
    def test_f1_missing_stop_replaced(self):
        svc = self.make()
        aid = self.seed(svc, self.S, 1, 1.0)
        self.ex.algo_open.pop(aid)                     # hủy tay / sàn hết hạn
        svc.run_once()
        p = svc._data["positions"][self.S]
        self.assertFalse(p["unprotected"])
        self.assertNotEqual(p["stop_ref"]["algoId"], aid)
        self.assertIn(p["stop_ref"]["algoId"], self.ex.algo_open)
        self.assertTrue(any("không còn trên sàn" in e for e in self.events(svc)))
    def test_f1_wrong_qty_stop_replaced_and_listing_error_ignored(self):
        svc = self.make()
        aid = self.seed(svc, self.S, 1, 2.0)
        self.ex.algo_listing = [{"algoId": aid, "symbol": self.S, "side": "SELL", "quantity": "1.0"}]
        svc._verify_stops()
        self.assertTrue(svc._data["positions"][self.S]["unprotected"])
        svc2 = self.make()
        self.seed(svc2, "ETHUSDT", 1, 1.0)
        self.ex.algo_listing = {"code": -1}           # không đọc được → không đụng
        svc2._verify_stops()
        self.assertFalse(svc2._data["positions"]["ETHUSDT"]["unprotected"])
    def test_f2_max_loss_when_last_position_closes_on_exchange(self):
        svc = self.make()
        self.enable(svc)                               # tham chiếu $300
        svc._data["realized_since_enable"] = -50.0
        self.seed(svc, self.S, 1, 3.0, mark=75.0)
        svc._data["marks"][self.S] = 75.0
        self.ex.positions[self.S][0] = 0               # SL khẩn cấp đã khớp
        svc.run_once()
        self.assertEqual(svc._data["positions"], {})
        self.assertFalse(svc._data["enabled"])
        self.assertIn("Sụt", svc._data["halted_reason"])
    def test_f3_sizing_follows_sleeve_equity_not_wallet(self):
        svc = self.make()
        self.enable(svc)                               # $1000 × 30% = $300
        svc._data["realized_since_enable"] = -60.0
        self.base = 600.0                              # ví giảm: theo ví sẽ là $180
        self.assertAlmostEqual(svc._exec_capital(), 240.0)
        self.assertAlmostEqual(svc.snapshot()["capital"], 240.0)
        svc.set_config(enabled=False)
        self.assertAlmostEqual(svc._exec_capital(), 180.0)
    def test_f4_partial_reduce_non_binary_qty(self):
        self.lots[self.S] = (0.1, 1e6, 1, 5.0)
        svc = self.make()
        self.seed(svc, self.S, 1, 12.3)
        self.assertEqual(svc._reduce(self.S, qty=4.1), "done")
        self.assertEqual(svc._data["positions"][self.S]["qty"], 8.2)
        self.assertEqual(self.ex.stops[-1]["qty"], 8.2)
        self.assertEqual(len(self.market(True)), 1)
    def test_f5_enable_refused_when_state_not_written(self):
        svc = self.make()
        with mock.patch("autopilot_bab.os.replace", side_effect=OSError("disk full")):
            r = svc.set_config(enabled=True, confirm=True)
        self.assertFalse(r["ok"])
        self.assertFalse(svc._data["enabled"])
        self.assertIn("file trạng thái", r["msg"])
    def test_f5_entry_not_sent_when_intent_not_written(self):
        svc = self.make()
        self.enable(svc)
        with mock.patch("autopilot_bab.os.replace", side_effect=OSError("disk full")):
            r = svc._enter(self.S, 1, 1.0, False, 100.0)
        self.assertEqual(r, "không ghi được file trạng thái")
        self.assertEqual(self.entries, [])
        self.assertEqual(svc._data["inflight"], {})
    def test_f5_persist_failure_after_fill_alerts_once(self):
        svc = self.make()
        self.enable(svc)
        self.seed(svc, self.S, 1, 1.0)
        with mock.patch("autopilot_bab.os.replace", side_effect=OSError("disk full")), \
                mock.patch.object(svc, "_daily_step"):
            svc.run_once()
            svc._persist()
            svc.run_once()
        self.assertEqual(sum("không ghi được file trạng thái" in n for n in self.notes), 1)
        self.assertEqual(svc._enter("ETHUSDT", 1, 1.0, False, 100.0), "không ghi được file trạng thái")
        svc._persist()
        self.assertFalse(svc._persist_failed)
if __name__ == "__main__":
    unittest.main()
