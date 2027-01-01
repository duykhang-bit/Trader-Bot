"""Unit tests for the fixed cross-sectional strategy (no network)."""
import os
import tempfile
import unittest

import numpy as np
import cross_sectional as cs


def ranked(*, weakest_at_bottom=False, reversal=False, reclaimed=True):
    rows = [
        {
            "symbol": "SOLUSDT", "score": 1.4, "previous_score": 0.4, "close": 100.0,
            "prior": {"high": 99.0}, "current": {"close": 100.0},
            "at_structural_low": False, "prior_at_structural_low": False,
            "structural_low_distance_atr": 2.0, "prior_structural_low_distance_atr": 2.0,
            "structural_low_window": 6, "structural_low_atr": 0.75,
        },
        {
            "symbol": "ADAUSDT", "score": 0.1,
            "previous_score": -1.5 if reversal else 0.1, "close": 1.0,
            "prior": {"high": 1.0}, "current": {"close": 1.01 if reclaimed else 0.99},
            "at_structural_low": False, "prior_at_structural_low": reversal,
            "structural_low_distance_atr": 1.0,
            "prior_structural_low_distance_atr": 0.2 if reversal else 1.0,
            "structural_low_window": 6, "structural_low_atr": 0.75,
        },
        {
            "symbol": "DOGEUSDT", "score": -0.4, "previous_score": -0.4, "close": 0.2,
            "prior": {"high": 0.21}, "current": {"close": 0.2},
            "at_structural_low": weakest_at_bottom, "prior_at_structural_low": False,
            "structural_low_distance_atr": 0.2 if weakest_at_bottom else 1.0,
            "prior_structural_low_distance_atr": 1.0,
            "structural_low_window": 6, "structural_low_atr": 0.75,
        },
    ]
    return rows


def rising_btc():
    return [100.0 + i for i in range(84)]


def falling_btc():
    return [200.0 - i for i in range(84)]


class FakeExchange:
    def __init__(self):
        self.mark = 100.0

    def get_mark_price(self, symbol):
        return self.mark


class PureStrategyTests(unittest.TestCase):
    def test_bullish_btc_selects_strongest_long(self):
        result = cs.decide_trade(ranked(), rising_btc())
        self.assertEqual((result["symbol"], result["side"]), ("SOLUSDT", "LONG"))

    def test_bearish_btc_selects_weakest_short_away_from_bottom(self):
        result = cs.decide_trade(ranked(), falling_btc())
        self.assertEqual((result["symbol"], result["side"]), ("DOGEUSDT", "SHORT"))
        self.assertEqual(result["reason"], "momentum")

    def test_bearish_btc_blocks_short_at_structural_bottom(self):
        self.assertIsNone(cs.decide_trade(ranked(weakest_at_bottom=True), falling_btc()))

    def test_bearish_btc_allows_confirmed_bottom_reversal_long(self):
        result = cs.decide_trade(ranked(reversal=True), falling_btc())
        self.assertEqual((result["symbol"], result["side"]), ("ADAUSDT", "LONG"))
        self.assertEqual(result["reason"], "bottom_reversal")
        self.assertLess(result["evidence"]["prior_high"], result["evidence"]["current_close"])

    def test_false_bottom_reversal_does_not_open_long(self):
        result = cs.decide_trade(
            ranked(weakest_at_bottom=True, reversal=True, reclaimed=False), falling_btc()
        )
        self.assertIsNone(result)

    def test_low_dispersion_has_no_trade(self):
        rows = [
            {"symbol": "A", "score": 0.5},
            {"symbol": "B", "score": 0.4},
        ]
        self.assertIsNone(cs.decide_trade(rows, rising_btc()))

    def test_neutral_btc_has_no_trade(self):
        flat = [100.0] * 84
        self.assertIsNone(cs.decide_trade(ranked(), flat))

    def test_atr_score_and_ranking_reject_nonfinite_data(self):
        def bars(last_close):
            rows = []
            for index in range(16):
                close = 100.0 + index if index < 15 else last_close
                rows.append([index, close, close + 1, close - 1, close, 1, index + 1])
            return rows
        result = cs.rank_symbols({"WEAK": bars(114.1), "STRONG": bars(122.0)})
        self.assertEqual(result[0]["symbol"], "STRONG")
        self.assertIn("prior", result[0])
        self.assertIn("current", result[0])
        self.assertIn("prior_at_structural_low", result[0])
        with self.assertRaises(ValueError):
            cs.rank_symbols({"BAD": bars(float("nan"))})
        with self.assertRaises(ValueError):
            cs.atr14(bars(100.0)[:14])

    def test_closed_bar_filter_excludes_boundary_and_open_bars(self):
        boundary_ms = 8 * 60 * 60 * 1000
        old = [0, 1, 2, 0.5, 1, 1, boundary_ms - 1]
        at_boundary = [0, 1, 2, 0.5, 1, 1, boundary_ms]
        self.assertEqual(
            cs.CrossSectionalService._closed_at_boundary([old, at_boundary], boundary_ms),
            [old],
        )

    def test_live_boundary_payload_matches_research_100_closed_bars(self):
        from cross_sectional_backtest import HOUR_MS, decision_at
        boundary_ms = 100 * HOUR_MS
        symbols = tuple(cs.UNIVERSE) + (cs.BTC_SYMBOL,)
        payload = {}
        for symbol_index, symbol in enumerate(symbols):
            rows = []
            slope = (symbol_index - len(symbols) / 2) * 0.00035
            if symbol == cs.BTC_SYMBOL:
                slope = 0.001
            for index in range(101):
                close = 100.0 * (1.0 + slope * index)
                rows.append([
                    index * HOUR_MS, close - 0.1, close + 1.0,
                    close - 1.0, close, 1.0, (index + 1) * HOUR_MS - 1,
                ])
            payload[symbol] = rows
        class Exchange:
            def get_klines(self, symbol, interval, limit):
                self_limit = limit
                if interval != "1h" or self_limit != 101:
                    raise AssertionError((interval, self_limit))
                return payload[symbol]
        service = cs.CrossSectionalService.__new__(cs.CrossSectionalService)
        service.exchange = Exchange()
        live_decision, live_ranked = service._fetch_decision(boundary_ms // 1000)
        grid = np.asarray([index * HOUR_MS for index in range(100)])
        bars = {
            symbol: np.asarray(payload[symbol][:100], dtype=float)
            for symbol in symbols
        }
        research_decision, research_ranked = decision_at(grid, bars, 99)
        self.assertEqual(live_decision, research_decision)
        self.assertEqual(live_ranked, research_ranked)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "cross.json")
        self.clock = [cs.DECISION_SECONDS * 100]
        self.exchange = FakeExchange()
        self.opened = []
        self.closed = []
        self.master_enabled = True

        def open_callback(signal):
            self.opened.append(signal)
            return {"ok": True, "order_id": "one"}

        def close_callback(item):
            self.closed.append(item)
            return {"ok": True}

        self.service = cs.CrossSectionalService(
            None,
            self.exchange,
            entry_callback=open_callback,
            close_callback=close_callback,
            is_trading_enabled=lambda: self.master_enabled,
            now_fn=lambda: self.clock[0],
            persistence_file=self.path,
        )
        self.service._fetch_decision = lambda key: (
            cs.decide_trade(ranked(), rising_btc()), ranked()
        )

    def tearDown(self):
        self.service.stop(0)
        self.tmp.cleanup()

    def test_one_position_decision_dedupe_and_restart_persistence(self):
        self.service.toggle_real(True)
        first = self.service.run_once()
        self.assertEqual(first["state"], "opened")
        self.assertEqual(len(self.opened), 1)  # REAL-only: signal goes straight to Binance
        self.assertEqual(self.service.run_once()["state"], "holding")

        restarted = cs.CrossSectionalService(
            None, self.exchange, now_fn=lambda: self.clock[0], persistence_file=self.path,
            close_callback=lambda item: {"ok": True},
        )
        restarted._fetch_decision = lambda key: self.fail("must not decide while holding")
        self.assertEqual(restarted.run_once()["state"], "holding")
        self.assertIsNotNone(restarted.snapshot()["current_trade"])

        self.clock[0] += cs.DECISION_SECONDS
        self.exchange.mark = 110.0
        self.assertEqual(restarted.run_once()["state"], "closed")
        result = restarted.snapshot()["history"][0]
        expected_gross = (110.0 - 100.0) / 100.0 * 10.0
        self.assertAlmostEqual(result["gross_pnl"], expected_gross)
        self.assertAlmostEqual(result["cost"], 10.0 * 0.0013)
        self.assertAlmostEqual(result["net_pnl"], expected_gross - 10.0 * 0.0013)

        # The current boundary was consumed by the persisted open trade.
        restarted._fetch_decision = lambda key: (None, ranked())
        self.assertEqual(restarted.run_once()["state"], "no_trade")
        self.assertEqual(restarted.run_once()["state"], "already_decided")

    def test_real_requires_explicit_toggle_and_master_enable(self):
        self.service.toggle_real(True)
        self.master_enabled = False
        self.assertEqual(self.service.run_once()["state"], "real_blocked")
        snap = self.service.snapshot()
        self.assertIsNone(snap["current_trade"])          # no paper trade
        self.assertEqual(snap["history"], [])
        self.assertIn("master", snap["last_block"]["error"])
        self.assertEqual(self.opened, [])

    def test_monitoring_without_real_never_creates_paper_trade(self):
        self.service.toggle(True)
        self.assertEqual(self.service.run_once()["state"], "real_blocked")
        self.assertIsNone(self.service.snapshot()["current_trade"])
        self.assertEqual(self.opened, [])

    def test_old_paper_history_dropped_on_load(self):
        import json
        with open(self.path, "w") as fh:
            json.dump({"history": [{"symbol": "BNBUSDT", "net_pnl": 0.5, "real": {"ok": False}},
                                   {"symbol": "ETHUSDT", "net_pnl": 0.1, "real": {"ok": True}}],
                       "current_trade": {"symbol": "PEPE", "real": {"ok": False}, "expires_at": 0}}, fh)
        svc = cs.CrossSectionalService(None, self.exchange, now_fn=lambda: self.clock[0],
                                       persistence_file=self.path)
        snap = svc.snapshot()
        self.assertEqual([h["symbol"] for h in snap["history"]], ["ETHUSDT"])
        self.assertIsNone(snap["current_trade"])

    def test_real_callbacks_receive_source_and_close_after_eight_hours(self):
        self.assertTrue(self.service.update_settings(12, 3, True)["ok"])
        self.service.toggle_real(True)
        self.assertEqual(self.service.run_once()["state"], "opened")
        self.assertEqual(len(self.opened), 1)
        signal = self.opened[0]
        self.assertEqual(signal["source"], "cross_sectional")
        self.assertEqual(signal["notional"], 36)
        self.assertTrue(signal["protection_enabled"])
        self.assertEqual(signal["hold_seconds"], cs.DECISION_SECONDS)

        self.clock[0] += cs.DECISION_SECONDS - 1
        self.assertEqual(self.service.run_once()["state"], "holding")
        self.clock[0] += 1
        self.exchange.mark = 105.0
        self.assertEqual(self.service.run_once()["state"], "closed")
        self.assertEqual(len(self.closed), 1)
        self.assertEqual(self.closed[0]["source"], "cross_sectional")
        self.assertEqual(self.closed[0]["close_reason"], "TIME_8H")

    def test_missed_boundary_does_not_chase_stale_signal(self):
        self.clock[0] += cs.DECISION_GRACE_SECONDS + 1
        self.service.toggle(True)
        self.service._fetch_decision = lambda key: self.fail("stale boundary must not fetch")
        result = self.service.run_once()
        self.assertEqual(result["state"], "missed_boundary")
        self.assertEqual(self.service.run_once()["state"], "missed_boundary")

    def test_settings_validation(self):
        self.assertFalse(self.service.update_settings(10, 0)["ok"])
        self.assertFalse(self.service.update_settings(10, 21)["ok"])
        self.assertFalse(self.service.update_settings(float("nan"), 1)["ok"])
        self.assertTrue(self.service.update_settings(10, 20, False)["ok"])


if __name__ == "__main__":
    unittest.main()
