import json
import os
import tempfile
import unittest
from unittest import mock

from pump_entry_coordinator import (
    BearishBosResult,
    PumpEntryCoordinator,
    PumpEntryState,
    decide_short_entry,
    detect_bearish_bos_1m,
)


def candle(close_time, high, low, close, open_=None):
    return {
        "close_time": close_time,
        "open": close if open_ is None else open_,
        "high": high,
        "low": low,
        "close": close,
    }


def bearish_structure(last_close=99.0, last_low=98.5):
    # peak(110) -> structure low(100) -> lower high(108) -> close BOS < 100
    return [
        candle(1_000, 110, 104, 108),
        candle(2_000, 106, 100, 102),
        candle(3_000, 108, 102, 105),
        candle(4_000, 105, 99.5, 101),
        candle(5_000, 104, 98.8, 100.5),
        candle(6_000, 103, last_low, last_close),
    ]


class BearishBosTests(unittest.TestCase):
    def test_closed_candle_peak_lower_high_and_bos(self):
        result = detect_bearish_bos_1m(
            bearish_structure(), now_ms=7_000, lookback=30
        )
        self.assertTrue(result.confirmed)
        self.assertEqual(result.peak_price, 110)
        self.assertEqual(result.lower_high, 108)
        self.assertEqual(result.broken_level, 100)
        self.assertEqual(result.bos_close_time, 6_000)

    def test_wick_break_without_close_is_not_bos(self):
        result = detect_bearish_bos_1m(
            bearish_structure(last_close=100.5, last_low=98.0),
            now_ms=7_000,
        )
        self.assertFalse(result.confirmed)
        self.assertEqual(result.reason, "no_close_below_structure_low")

    def test_open_candle_is_ignored(self):
        rows = bearish_structure(last_close=100.5, last_low=98.0)
        rows.append(candle(9_000, 101, 95, 96))  # still open at now_ms
        result = detect_bearish_bos_1m(rows, now_ms=8_000)
        self.assertFalse(result.confirmed)
        self.assertEqual(result.bos_close_time, 6_000)

    def test_new_high_invalidates_structure(self):
        rows = bearish_structure()
        rows[4] = candle(5_000, 111, 100, 105)
        result = detect_bearish_bos_1m(rows, now_ms=7_000)
        self.assertFalse(result.confirmed)


class ShortEntryDecisionTests(unittest.TestCase):
    def test_price_below_planned_entry_places_non_marketable_sell_limit(self):
        decision = decide_short_entry(current_price=98, planned_entry=100)
        self.assertEqual(decision.action, "LIMIT")
        self.assertEqual(decision.price, 100)
        self.assertGreater(decision.price, 98)

    def test_market_only_when_price_is_near_entry(self):
        decision = decide_short_entry(current_price=100.1, planned_entry=100)
        self.assertEqual(decision.action, "MARKET")

    def test_price_too_far_above_entry_is_rejected(self):
        decision = decide_short_entry(current_price=101, planned_entry=100)
        self.assertEqual(decision.action, "REJECT")
        self.assertEqual(decision.reason, "price_too_far_above_entry")

    def test_retest_too_far_below_is_rejected(self):
        decision = decide_short_entry(
            current_price=90, planned_entry=100, max_retest_distance_pct=5
        )
        self.assertEqual(decision.action, "REJECT")


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.coordinator = PumpEntryCoordinator(
            reservation_ttl_sec=5,
            watch_ttl_sec=30,
            clock=lambda: self.now,
        )
        self.bos = BearishBosResult(
            True, "bearish_bos_confirmed", peak_price=110,
            lower_high=108, broken_level=100, bos_close=99,
            bos_close_time=6_000,
        )

    def test_state_transition_and_single_reservation(self):
        state = self.coordinator.observe_pump("AAAUSDT", 110, "ws")
        self.assertEqual(state, PumpEntryState.WATCHING_TOP)
        self.assertTrue(self.coordinator.confirm_bos("AAAUSDT", self.bos))
        self.assertEqual(
            self.coordinator.snapshot("AAAUSDT"), PumpEntryState.BOS_CONFIRMED
        )
        first = self.coordinator.reserve("AAAUSDT", "ws")
        self.assertIsNotNone(first)
        self.assertIsNone(self.coordinator.reserve("AAAUSDT", "pump_detector"))
        self.assertTrue(
            self.coordinator.placement_succeeded(first, in_trade=True)
        )
        self.assertEqual(
            self.coordinator.snapshot("AAAUSDT"), PumpEntryState.IN_TRADE
        )

    def test_new_high_resets_bos_confirmation(self):
        self.coordinator.observe_pump("AAAUSDT", 110, "ws")
        self.coordinator.confirm_bos("AAAUSDT", self.bos)
        state = self.coordinator.observe_pump("AAAUSDT", 111, "confirmed_top")
        self.assertEqual(state, PumpEntryState.WATCHING_TOP)

    def test_failed_placement_releases_reservation(self):
        self.coordinator.observe_pump("AAAUSDT", 110, "ws")
        self.coordinator.confirm_bos("AAAUSDT", self.bos)
        reservation = self.coordinator.reserve("AAAUSDT", "ws")
        self.assertTrue(self.coordinator.placement_failed(reservation))
        self.assertEqual(
            self.coordinator.snapshot("AAAUSDT"), PumpEntryState.WATCHING_TOP
        )

    def test_stale_reservation_expires_without_deadlock(self):
        self.coordinator.observe_pump("AAAUSDT", 110, "ws")
        self.coordinator.confirm_bos("AAAUSDT", self.bos)
        self.assertIsNotNone(self.coordinator.reserve("AAAUSDT", "ws"))
        self.now += 6
        self.assertEqual(
            self.coordinator.snapshot("AAAUSDT"), PumpEntryState.WATCHING_TOP
        )

    def test_closed_trade_moves_through_cooldown(self):
        self.coordinator.observe_pump("AAAUSDT", 110, "ws")
        self.coordinator.confirm_bos("AAAUSDT", self.bos)
        reservation = self.coordinator.reserve("AAAUSDT", "ws")
        self.coordinator.placement_succeeded(reservation, in_trade=True)
        self.coordinator.mark_flat("AAAUSDT", cooldown_sec=7)
        self.assertEqual(
            self.coordinator.snapshot("AAAUSDT"), PumpEntryState.COOLDOWN
        )
        self.now += 8
        self.assertEqual(
            self.coordinator.snapshot("AAAUSDT"), PumpEntryState.IDLE
        )

    def test_acknowledged_limit_owned_until_terminal_reconciliation(self):
        self.coordinator.observe_pump("AAAUSDT", 110, "pump_detector")
        self.coordinator.confirm_bos("AAAUSDT", self.bos)
        reservation = self.coordinator.reserve("AAAUSDT", "pump_detector")
        self.coordinator.placement_succeeded(reservation, in_trade=False)
        self.now += 600
        self.assertEqual(
            self.coordinator.snapshot("AAAUSDT"), PumpEntryState.ENTRY_PENDING
        )
        self.coordinator.release_pending("AAAUSDT")
        state = self.coordinator.observe_pump("AAAUSDT", 111, "new_high")
        self.assertEqual(state, PumpEntryState.WATCHING_TOP)


class _Telegram:
    def __init__(self):
        self.messages = []

    def send(self, message, **kwargs):
        self.messages.append(message)


class _Notifier:
    def __init__(self):
        self.telegram = _Telegram()


class PumpExchangeIntegrationTests(unittest.TestCase):
    def setUp(self):
        import bot
        self.bot = bot
        self.bot._pump_entry_coordinator = PumpEntryCoordinator(
            reservation_ttl_sec=20, watch_ttl_sec=180
        )
        with self.bot.lock:
            self.bot.state["pump_limit_orders"] = {}
            self.bot.state["pump_trade_symbols"] = set()
            self.bot.state["pending_smart_orders"] = {}

    def _prepared(self, symbol="AAAUSDT"):
        coordinator = self.bot._pump_entry_coordinator
        coordinator.observe_pump(symbol, 110, "pump_detector")
        bos = BearishBosResult(
            True, "bearish_bos_confirmed", peak_price=110,
            lower_high=108, broken_level=100, bos_close=99,
            bos_close_time=6_000,
        )
        self.assertTrue(coordinator.confirm_bos(symbol, bos))
        reservation = coordinator.reserve(symbol, "pump_detector")
        decision = decide_short_entry(current_price=99, planned_entry=100)
        return reservation, decision, bos

    def test_tp_only_entry_without_final_tp_is_rejected_before_submission(self):
        import exit_controls
        class Exchange:
            place_market_order = mock.Mock()
        exit_controls.set_tp_only_exit("COPYUSDT", True)
        try:
            result = self.bot._place_entry_order_safely(
                Exchange(), "COPYUSDT", "BUY", 1, order_type="MARKET"
            )
            self.assertFalse(result)
            Exchange.place_market_order.assert_not_called()
            self.assertFalse(self.bot._order_was_accepted({}))
        finally:
            exit_controls.set_tp_only_exit("COPYUSDT", False)

    def test_tp_only_market_fill_with_tp_failure_stays_owned_for_retry(self):
        import exit_controls
        import order_ownership
        bot = self.bot

        class Exchange:
            def __init__(fake):
                fake.position = 0.0
                fake.market_calls = 0
            def _get(fake, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v2/positionRisk":
                    return [{"symbol": "AAAUSDT", "positionAmt": str(fake.position)}]
                if endpoint in ("/fapi/v1/openOrders", "/fapi/v1/openAlgoOrders"):
                    return []
                if endpoint == "/fapi/v1/order":
                    return {
                        "symbol": "AAAUSDT", "orderId": 41,
                        "status": "FILLED", "executedQty": "1",
                    }
                raise AssertionError(endpoint)
            def place_market_order(fake, symbol, side, qty, **kwargs):
                fake.market_calls += 1
                fake.position = -float(qty)
                return {
                    "orderId": 41, "status": "FILLED", "executedQty": str(qty),
                    "clientOrderId": kwargs.get("client_order_id"),
                }
            def place_take_profit_order(fake, *args, **kwargs):
                raise RuntimeError("TP rejected")

        prepared = self._prepared()
        exchange = Exchange()
        exit_controls.set_tp_only_exit("AAAUSDT", True)
        try:
            with tempfile.TemporaryDirectory() as directory, mock.patch.object(
                order_ownership, "_PATH", os.path.join(directory, "managed.json")
            ):
                result = bot._place_reserved_pump_order(
                    exchange, prepared, "AAAUSDT", 1,
                    order_type="MARKET", final_tp_price=90,
                )
                self.assertFalse(result)
                self.assertEqual(exchange.market_calls, 1)
                self.assertEqual(
                    bot._pump_entry_coordinator.snapshot("AAAUSDT"),
                    PumpEntryState.IN_TRADE,
                )
                loaded = order_ownership.load_records()
                key, owned = next(iter(loaded.items()))
                self.assertEqual(owned["strategy"], "pump_market_tp_only_retry")
                self.assertTrue(owned["tp_only"])
                self.assertEqual(owned["sl"], 0)
                self.assertEqual(owned["tp"], 90)
                self.assertEqual(owned["order_id"], 41)

                # Simulate a fresh process restoring the sidecar, then confirm
                # startup reconciliation places the final TP and clears it.
                with bot.lock:
                    bot.state["pending_smart_orders"] = loaded
                exchange.place_take_profit_order = mock.Mock(
                    return_value={"algoId": 99, "status": "NEW"}
                )
                active = bot._reconcile_managed_entries_on_startup(
                    exchange, _Notifier()
                )
                self.assertEqual(active, 0)
                self.assertNotIn(key, bot.state["pending_smart_orders"])
                self.assertEqual(order_ownership.load_records(), {})
        finally:
            exit_controls.set_tp_only_exit("AAAUSDT", False)

    def test_tp_only_pump_ownership_corruption_fails_restart_closed(self):
        import order_ownership
        record = {
            "symbol": "AAAUSDT", "side": "SHORT",
            "client_order_id": "pump_market_owned", "order_id": 41,
            "qty": 1.0, "sl": 0, "tp": 90.0,
            "timestamp": 100.0, "strategy": "pump_market_tp_only_retry",
            "tp_only": True,
        }
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            order_ownership, "_PATH", os.path.join(directory, "managed.json")
        ):
            with open(order_ownership.path(), "w", encoding="utf-8") as handle:
                handle.write("{not-json")
            with self.assertRaises(json.JSONDecodeError):
                order_ownership.load_records()
            with open(order_ownership.path(), "w", encoding="utf-8") as handle:
                json.dump({"valid": record, "invalid": {"symbol": "AAAUSDT"}}, handle)
            with self.assertRaisesRegex(ValueError, "invalid"):
                order_ownership.load_records()

    def test_post_only_sell_rounds_up_and_remains_above_fresh_bid(self):
        from exchange import BinanceFutures

        exchange = BinanceFutures("key", "secret")
        exchange._tick_cache["AAAUSDT"] = 0.1
        submitted = {}

        def fake_get(endpoint, params=None, signed=False, retries=3):
            self.assertEqual(endpoint, "/fapi/v1/ticker/bookTicker")
            return {"bidPrice": "100.05", "askPrice": "100.15"}

        def fake_post(endpoint, params=None, retries=3):
            submitted.update(params)
            return {"orderId": 7, "status": "NEW"}

        exchange._get = fake_get
        exchange._post = fake_post
        result = exchange.place_limit_order(
            "AAAUSDT", "SELL", 1, 100.01,
            post_only=True, client_order_id="pump_retest_test",
        )

        self.assertEqual(submitted["timeInForce"], "GTX")
        self.assertEqual(submitted["newClientOrderId"], "pump_retest_test")
        self.assertEqual(float(submitted["price"]), 100.1)
        self.assertGreater(float(submitted["price"]), 100.05)
        self.assertEqual(float(result["price"]), 100.1)

    def test_accepted_after_timeout_is_reconciled_and_owned(self):
        bot = self.bot

        class FakeExchange:
            def _get(fake, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v2/positionRisk":
                    return [{"symbol": "AAAUSDT", "positionAmt": "0"}]
                if endpoint == "/fapi/v1/openOrders":
                    return []
                if endpoint == "/fapi/v1/order":
                    return {
                        "symbol": "AAAUSDT", "orderId": 42, "status": "NEW",
                        "price": "100.1", "executedQty": "0",
                        "origClientOrderId": params["origClientOrderId"],
                    }
                raise AssertionError(endpoint)

            def place_limit_order(fake, symbol, side, qty, price, **kwargs):
                self.assertTrue(kwargs["post_only"])
                self.assertTrue(kwargs["client_order_id"].startswith("pump_retest_"))
                raise TimeoutError("accepted, response lost")

        prepared = self._prepared()
        result = bot._place_reserved_pump_order(
            FakeExchange(), prepared, "AAAUSDT", 2,
            order_type="LIMIT", price=100.01,
            limit_metadata={"cycle_peak": 110, "sl_price": 113, "tp1_price": 90},
        )

        self.assertEqual(result["orderId"], 42)
        info = bot.state["pump_limit_orders"]["AAAUSDT"]
        self.assertEqual(info["order_id"], 42)
        self.assertTrue(info["client_order_id"].startswith("pump_retest_"))
        self.assertEqual(
            bot._pump_entry_coordinator.snapshot("AAAUSDT"),
            PumpEntryState.ENTRY_PENDING,
        )

    def test_startup_cancels_only_owned_limit_and_flattens_partial_fill(self):
        bot = self.bot
        notifier = _Notifier()

        class FakeExchange:
            def __init__(fake):
                fake.position = -0.4
                fake.cancelled = []

            def _get(fake, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v1/openOrders":
                    return [
                        {"symbol": "AAAUSDT", "orderId": 1, "type": "LIMIT",
                         "reduceOnly": False, "clientOrderId": "pump_retest_deadbeef"},
                        {"symbol": "BBBUSDT", "orderId": 2, "type": "LIMIT",
                         "reduceOnly": False, "clientOrderId": "manual_order"},
                        {"symbol": "CCCUSDT", "orderId": 3, "type": "LIMIT",
                         "reduceOnly": False, "clientOrderId": "scan_limit"},
                    ]
                if endpoint == "/fapi/v2/positionRisk":
                    symbol = (params or {}).get("symbol", "AAAUSDT")
                    return [{"symbol": symbol, "positionAmt": str(fake.position)}]
                raise AssertionError(endpoint)

            def _delete(fake, endpoint, params=None, **kwargs):
                fake.cancelled.append(params["orderId"])
                return {"status": "CANCELED", "executedQty": "0.4"}

            def place_market_order(fake, symbol, side, qty, reduce_only=False, **kwargs):
                self.assertTrue(reduce_only)
                fake.position = 0
                return {"status": "FILLED"}

        exchange = FakeExchange()
        from unittest.mock import patch
        with patch.object(bot.time, "sleep", return_value=None):
            count = bot._cleanup_pump_limits_on_startup(exchange, notifier)

        self.assertEqual(count, 1)
        self.assertEqual(exchange.cancelled, [1])
        self.assertEqual(exchange.position, 0)
        self.assertEqual(len(notifier.telegram.messages), 1)

    def test_fast_spike_producer_routes_through_real_bos_coordinator(self):
        bot = self.bot
        from types import SimpleNamespace
        from unittest.mock import patch
        now = int(__import__("time").time() * 1000)
        rows = bearish_structure()
        klines = []
        for index, row in enumerate(rows):
            klines.append([
                now - (len(rows) - index + 1) * 60_000,
                row["open"], row["high"], row["low"], row["close"], 10,
                now - (len(rows) - index) * 60_000,
                0, 0, 0, 0, 0,
            ])

        class FakeExchange:
            def __init__(fake):
                fake.position = 0
                fake.market_orders = []

            def set_leverage(fake, symbol, leverage):
                return leverage

            def get_ticker_price(fake, symbol):
                return 99.0

            def get_klines(fake, symbol, interval, limit=30):
                return rows if False else klines

            def _get(fake, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v2/positionRisk":
                    return [{"symbol": "AAAUSDT", "positionAmt": str(fake.position)}]
                if endpoint == "/fapi/v1/openOrders":
                    return []
                raise AssertionError(endpoint)

            def place_market_order(fake, symbol, side, qty, **kwargs):
                fake.market_orders.append((symbol, side, kwargs.get("client_order_id")))
                fake.position = -qty
                return {"orderId": 9, "status": "FILLED"}

            def place_stop_loss_order(fake, *args, **kwargs):
                return {"status": "NEW"}

        signal = SimpleNamespace(
            entry_price=99.0, sl_price=113.0, tp1_price=90.0,
            pump_pct=20.0, score=90,
        )
        exchange = FakeExchange()
        with patch("qty_utils.calc_qty_precise", return_value=(1.0, None)), \
             patch.object(bot.time, "sleep", return_value=None), \
             patch.object(bot, "_append_trade", return_value=None):
            bot._execute_spike_short(
                "AAAUSDT", signal, exchange, _Notifier()
            )

        self.assertEqual(len(exchange.market_orders), 1)
        self.assertTrue(exchange.market_orders[0][2].startswith("pump_market_"))
        self.assertEqual(
            bot._pump_entry_coordinator.snapshot("AAAUSDT"),
            PumpEntryState.IN_TRADE,
        )
    def test_post_only_reject_releases_without_market_fallback(self):
        bot = self.bot

        class FakeExchange:
            market_calls = 0

            def _get(fake, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v2/positionRisk":
                    return [{"symbol": "AAAUSDT", "positionAmt": "0"}]
                if endpoint == "/fapi/v1/openOrders":
                    return []
                raise AssertionError(endpoint)

            def place_limit_order(fake, *args, **kwargs):
                raise ValueError("post-only SELL AAAUSDT is marketable")

            def place_market_order(fake, *args, **kwargs):
                fake.market_calls += 1
                raise AssertionError("must not fall back to MARKET")

        prepared = self._prepared()
        exchange = FakeExchange()
        result = bot._place_reserved_pump_order(
            exchange, prepared, "AAAUSDT", 1,
            order_type="LIMIT", price=100,
            limit_metadata={"sl_price": 113, "tp1_price": 90},
        )
        self.assertFalse(result)
        self.assertEqual(exchange.market_calls, 0)
        self.assertNotIn("AAAUSDT", bot.state["pump_limit_orders"])
        self.assertEqual(
            bot._pump_entry_coordinator.snapshot("AAAUSDT"),
            PumpEntryState.WATCHING_TOP,
        )

    def test_market_timeout_checks_live_position_before_release(self):
        bot = self.bot

        class FakeExchange:
            def __init__(fake):
                fake.position = 0

            def _get(fake, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v2/positionRisk":
                    return [{"symbol": "AAAUSDT", "positionAmt": str(fake.position)}]
                if endpoint == "/fapi/v1/openOrders":
                    return []
                if endpoint == "/fapi/v1/order":
                    raise RuntimeError("-2013 Order does not exist")
                raise AssertionError(endpoint)

            def place_market_order(fake, *args, **kwargs):
                fake.position = -1
                raise TimeoutError("response lost after fill")

        prepared = self._prepared()
        result = bot._place_reserved_pump_order(
            FakeExchange(), prepared, "AAAUSDT", 1, order_type="MARKET"
        )
        self.assertTrue(result)
        self.assertEqual(
            bot._pump_entry_coordinator.snapshot("AAAUSDT"),
            PumpEntryState.IN_TRADE,
        )

    @staticmethod
    def _http_2013():
        import requests
        response = requests.Response()
        response.status_code = 400
        response._content = b'{"code": -2013, "msg": "Order does not exist."}'
        return requests.HTTPError("400 Client Error: Bad Request", response=response)

    def test_limit_reconcile_http_2013_is_absent_not_retained(self):
        # Real HTTPError text has no Binance code; the body must be read.
        bot = self.bot
        err = self._http_2013()
        class FakeExchange:
            def _get(fake, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v1/order":
                    raise err
                if endpoint == "/fapi/v2/positionRisk":
                    return [{"symbol": "AAAUSDT", "positionAmt": "0"}]
                if endpoint == "/fapi/v1/openOrders":
                    return []
                raise AssertionError(endpoint)
            def place_limit_order(fake, *args, **kwargs):
                raise RuntimeError("Margin is insufficient")
        prepared = self._prepared()
        result = bot._place_reserved_pump_order(
            FakeExchange(), prepared, "AAAUSDT", 2,
            order_type="LIMIT", price=100.01,
            limit_metadata={"cycle_peak": 110, "sl_price": 113, "tp1_price": 90},
        )
        self.assertFalse(result)
        self.assertNotIn("AAAUSDT", bot.state["pump_limit_orders"])

    def test_limit_monitor_drops_expired_order_that_binance_never_had(self):
        bot = self.bot
        info = self._seed_monitored_limit()
        info["ts"] -= 700  # past the 10-minute expiry
        err = self._http_2013()
        class FakeExchange:
            def _delete(fake, endpoint, params=None, **kwargs):
                raise RuntimeError("400 Client Error")  # -2011 unknown order
            def _get(fake, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v1/order":
                    bot.state["running"] = False  # stop after one cycle
                    raise err
                return []
        from unittest.mock import patch
        running = bot.state.get("running")
        pending = bot.state.get("pending_smart_orders")
        bot.state["running"] = True
        bot.state["pending_smart_orders"] = {}
        try:
            with patch.object(bot.time, "sleep", return_value=None):
                bot.limit_order_monitor(FakeExchange(), _Notifier())
        finally:
            bot.state["running"] = running
            bot.state["pending_smart_orders"] = pending if pending is not None else {}
        self.assertNotIn("AAAUSDT", bot.state["pump_limit_orders"])
        self.assertNotEqual(
            bot._pump_entry_coordinator.snapshot("AAAUSDT"),
            PumpEntryState.ENTRY_PENDING,
        )

    def test_spike_short_sizes_with_effective_leverage(self):
        # set_leverage fell back to 10x: qty must use 10x, not config 20x.
        bot = self.bot
        import qty_utils
        from types import SimpleNamespace
        from unittest.mock import patch
        sizes = []
        class FakeExchange:
            def set_leverage(fake, symbol, leverage):
                return 10
            def get_ticker_price(fake, symbol):
                return 1.0
        def fake_place(exchange, prepared, symbol, qty, **kwargs):
            sizes.append(qty)
            return False
        sig = SimpleNamespace(
            entry_price=1.0, sl_price=1.1, tp_price=0.9, tp1_price=0.9
        )
        with patch.object(bot.config, "LEVERAGE", 20), \
             patch.object(bot.config, "MAX_ORDER_USDT", 4), \
             patch.object(qty_utils, "get_step_info", return_value=(1, 1e9, 0, 5)), \
             patch.object(bot, "_prepare_pump_short",
                          return_value=(object(), SimpleNamespace(action="MARKET"))), \
             patch.object(bot, "_place_reserved_pump_order", side_effect=fake_place):
            bot._execute_spike_short("AAAUSDT", sig, FakeExchange(), _Notifier())
        self.assertEqual(sizes, [40])

    def _seed_monitored_limit(self):
        bot = self.bot
        reservation, _decision, _bos = self._prepared()
        self.assertTrue(
            bot._pump_entry_coordinator.placement_succeeded(
                reservation, in_trade=False
            )
        )
        info = {
            "entry_price": 100.0,
            "sl_price": 113.0,
            "tp1_price": 90.0,
            "qty": 1.0,
            "order_id": 77,
            "client_order_id": "pump_retest_bounded",
            "ts": __import__("time").time(),
        }
        with bot.lock:
            bot.state["pump_limit_orders"]["AAAUSDT"] = info
        return info

    def test_limit_monitor_partial_fill_cancels_exact_remainder_and_protects_live_qty(self):
        bot = self.bot
        notifier = _Notifier()
        info = self._seed_monitored_limit()

        class FakeExchange:
            def __init__(fake):
                fake.position = -0.4
                fake.cancelled = []
                fake.sl_calls = []
                fake.tp_calls = []

            def _delete(fake, endpoint, params=None, **kwargs):
                self.assertEqual(endpoint, "/fapi/v1/order")
                fake.cancelled.append(dict(params))
                fake.position = -0.6  # last fill races cancellation
                return {"status": "CANCELED", "executedQty": "0.6"}

            def _get(fake, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v2/positionRisk":
                    return [{
                        "symbol": "AAAUSDT", "positionAmt": str(fake.position),
                        "entryPrice": "100", "markPrice": "101",
                    }]
                raise AssertionError(endpoint)

            def place_stop_loss_order(fake, symbol, side, qty, price):
                fake.sl_calls.append((symbol, side, qty, price))
                return {"status": "NEW"}

            def place_take_profit_order(fake, symbol, side, qty, price):
                fake.tp_calls.append((symbol, side, qty, price))
                return {"status": "NEW"}

        exchange = FakeExchange()
        from unittest.mock import patch
        with patch.object(bot.time, "sleep", return_value=None), \
             patch.object(bot, "_append_trade", return_value=None):
            bot._protect_pump_limit_fill_once(
                exchange, notifier, "AAAUSDT", info
            )

        self.assertEqual(exchange.cancelled, [{
            "symbol": "AAAUSDT", "orderId": 77,
        }])
        self.assertEqual(exchange.sl_calls, [("AAAUSDT", "BUY", 0.6, 113.0)])
        self.assertEqual(exchange.tp_calls, [("AAAUSDT", "BUY", 0.6, 90.0)])
        self.assertNotIn("AAAUSDT", bot.state["pump_limit_orders"])
        self.assertIn("AAAUSDT", bot.state["pump_trade_symbols"])
        self.assertEqual(
            bot._pump_entry_coordinator.snapshot("AAAUSDT"),
            PumpEntryState.IN_TRADE,
        )

    def test_limit_monitor_unconfirmed_cancel_emergency_flattens(self):
        bot = self.bot
        notifier = _Notifier()
        info = self._seed_monitored_limit()

        class FakeExchange:
            def __init__(fake):
                fake.position = -0.4
                fake.market_calls = []
                fake.sl_calls = 0

            def _delete(fake, endpoint, params=None, **kwargs):
                raise TimeoutError("cancel response lost")

            def _get(fake, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v1/order":
                    return {"status": "PARTIALLY_FILLED", "executedQty": "0.4"}
                if endpoint == "/fapi/v2/positionRisk":
                    return [{"symbol": "AAAUSDT", "positionAmt": str(fake.position)}]
                raise AssertionError(endpoint)

            def place_market_order(fake, symbol, side, qty, reduce_only=False, **kwargs):
                self.assertTrue(reduce_only)
                fake.market_calls.append((symbol, side, qty))
                fake.position = 0
                return {"status": "FILLED"}

            def place_stop_loss_order(fake, *args, **kwargs):
                fake.sl_calls += 1
                raise AssertionError("must flatten before placing protection")

        exchange = FakeExchange()
        from unittest.mock import patch
        with patch.object(bot.time, "sleep", return_value=None):
            bot._protect_pump_limit_fill_once(
                exchange, notifier, "AAAUSDT", info
            )

        self.assertEqual(exchange.market_calls, [("AAAUSDT", "BUY", 0.4)])
        self.assertEqual(exchange.sl_calls, 0)
        self.assertEqual(exchange.position, 0)
        self.assertNotIn("AAAUSDT", bot.state["pump_limit_orders"])

    def test_limit_monitor_sl_failure_emergency_flattens_without_tp(self):
        bot = self.bot
        notifier = _Notifier()
        info = self._seed_monitored_limit()

        class FakeExchange:
            def __init__(fake):
                fake.position = -0.6
                fake.sl_calls = 0
                fake.tp_calls = 0
                fake.market_calls = []

            def _delete(fake, endpoint, params=None, **kwargs):
                return {"status": "CANCELED", "executedQty": "0.6"}

            def _get(fake, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v2/positionRisk":
                    return [{
                        "symbol": "AAAUSDT", "positionAmt": str(fake.position),
                        "entryPrice": "100", "markPrice": "101",
                    }]
                raise AssertionError(endpoint)

            def place_stop_loss_order(fake, *args, **kwargs):
                fake.sl_calls += 1
                raise RuntimeError("temporary exchange failure")

            def place_take_profit_order(fake, *args, **kwargs):
                fake.tp_calls += 1
                raise AssertionError("TP must not be placed without SL")

            def place_market_order(fake, symbol, side, qty, reduce_only=False, **kwargs):
                self.assertTrue(reduce_only)
                fake.market_calls.append((symbol, side, qty))
                fake.position = 0
                return {"status": "FILLED"}

        exchange = FakeExchange()
        from unittest.mock import patch
        with patch.object(bot.time, "sleep", return_value=None):
            bot._protect_pump_limit_fill_once(
                exchange, notifier, "AAAUSDT", info
            )

        self.assertEqual(exchange.sl_calls, 3)
        self.assertEqual(exchange.tp_calls, 0)
        self.assertEqual(exchange.market_calls, [("AAAUSDT", "BUY", 0.6)])
        self.assertEqual(exchange.position, 0)
        self.assertNotIn("AAAUSDT", bot.state["pump_limit_orders"])

    @classmethod
    def tearDownClass(cls):
        # atexit owns normal shutdown; explicit cleanup keeps test imports clean.
        import bot
        bot._release_single_instance()


class PumpStructureTargetTests(unittest.TestCase):
    def test_light_and_strong_targets_follow_pump_bottom(self):
        from pump_detector import pump_retracement_targets

        light, strong, structured = pump_retracement_targets(120.0, 100.0)
        lower_light, lower_strong, lower_structured = pump_retracement_targets(120.0, 80.0)

        self.assertTrue(structured and lower_structured)
        self.assertLessEqual(100.0, strong)
        self.assertLess(strong, light)
        self.assertLess(light, 120.0)
        self.assertLess(lower_light, light)
        self.assertLess(lower_strong, strong)

    def test_structure_target_change_keeps_entry_sl_and_rr_guard_inputs(self):
        from pump_detector import pump_retracement_targets

        entry, pump_high, sl_buffer_pct = 120.0, 125.0, 6.0
        sl = pump_high * (1 + sl_buffer_pct / 100)
        light_a, strong_a, _ = pump_retracement_targets(entry, 100.0)
        light_b, strong_b, _ = pump_retracement_targets(entry, 90.0)

        self.assertEqual(entry, 120.0)
        self.assertEqual(sl, 132.5)
        self.assertGreater((entry - light_b) / (sl - entry), (entry - light_a) / (sl - entry))
        self.assertGreater((entry - strong_b) / (sl - entry), (entry - strong_a) / (sl - entry))

    def test_missing_structure_uses_existing_percentage_fallbacks(self):
        from pump_detector import pump_retracement_targets

        light, strong, structured = pump_retracement_targets(
            100.0, 0.0, light_fallback_pct=10.0, strong_fallback_pct=15.0
        )
        self.assertFalse(structured)
        self.assertEqual((light, strong), (90.0, 85.0))


class PumpDetectorReversalGateTests(unittest.TestCase):
    def test_reversal_required_only_when_enabled(self):
        import pandas as pd
        import pump_detector as module
        from unittest.mock import patch

        frame = pd.DataFrame({
            "open": [90.0] * 30,
            "high": [100.0] * 30,
            "low": [80.0] * 30,
            "close": [99.5] * 30,
            "volume": [10.0] * 30,
        })
        detector = module.PumpDetector({
            "PUMP_PRICE_RISE_PCT": 15,
            "PUMP_TOP_MIN_SCORE": 60,
            "PUMP_SIGNAL_COOLDOWN_S": 0,
            "PUMP_REQUIRE_REVERSAL": True,
        })
        detector.cfg["PUMP_REQUIRE_REVERSAL"] = True
        detector._detect_pump_move = lambda df: (25.0, 80.0, 100.0)
        detector._score_pump_top = lambda *args: (100, [])
        detector._confirm_reversal = lambda *args: False

        with patch.object(module, "calculate_atr", return_value=pd.Series([1.0] * 30)), \
             patch.object(module, "calculate_rsi", return_value=pd.Series([80.0] * 30)):
            signal = detector.analyze("AAAUSDT", frame)

        self.assertIsNotNone(signal)
        self.assertEqual(signal.entry_type, "LIMIT")
        self.assertFalse(signal.is_pump_top)

    def test_default_enters_near_top_without_waiting_reversal(self):
        import pandas as pd
        import pump_detector as module
        from unittest.mock import patch

        frame = pd.DataFrame({
            "open": [90.0] * 30,
            "high": [100.0] * 30,
            "low": [80.0] * 30,
            "close": [99.5] * 30,
            "volume": [10.0] * 30,
        })
        detector = module.PumpDetector({
            "PUMP_PRICE_RISE_PCT": 15,
            "PUMP_TOP_MIN_SCORE": 60,
            "PUMP_SIGNAL_COOLDOWN_S": 0,
        })
        detector._detect_pump_move = lambda df: (25.0, 80.0, 100.0)
        detector._score_pump_top = lambda *args: (100, [])
        detector._confirm_reversal = lambda *args: False

        with patch.object(module, "calculate_atr", return_value=pd.Series([1.0] * 30)), \
             patch.object(module, "calculate_rsi", return_value=pd.Series([80.0] * 30)):
            signal = detector.analyze("AAAUSDT", frame)

        self.assertIsNotNone(signal)
        self.assertEqual(signal.entry_type, "LIMIT")
        self.assertTrue(signal.is_pump_top)


class PumpRealtimeTierTests(unittest.TestCase):
    def setUp(self):
        import bot
        self.bot = bot
        self.bot._pump_spike_tracker.clear()
        with self.bot.lock:
            self.old_nhe = list(self.bot.state.get("pump_nhe_coins", []))
            self.old_strong = list(self.bot.state.get("pump_watch_coins", []))
            self.old_positions = list(self.bot.state.get("open_positions", []))
            self.bot.state["pump_nhe_coins"] = ["AKEUSDT"]
            self.bot.state["pump_watch_coins"] = []
            self.bot.state["open_positions"] = []

    def tearDown(self):
        with self.bot.lock:
            self.bot.state["pump_nhe_coins"] = self.old_nhe
            self.bot.state["pump_watch_coins"] = self.old_strong
            self.bot.state["open_positions"] = self.old_positions
        self.bot._pump_spike_tracker.clear()

    def test_stair_step_pump_keeps_low_and_upgrades_light_to_strong(self):
        """AKE-like legs remain one cumulative move after a deep pullback."""
        from unittest.mock import patch

        analyses = []

        class ImmediateThread:
            def __init__(self, target, args, daemon):
                self.target = target
                self.args = args

            def start(self):
                analyses.append(self.args)

        ticks = [(100.0, 100.0), (101.0, 100.0), (102.0, 112.0),
                 (112.0, 108.0), (113.0, 110.0), (120.0, 131.0)]
        with patch("threading.Thread", ImmediateThread), \
             patch.object(self.bot.config, "PUMP_NHE_AUTO_SHORT", False):
            for timestamp, price in ticks:
                with patch("time.time", return_value=timestamp):
                    self.bot._ws_pump_spike_check(
                        "AKEUSDT", price, object(), object()
                    )

        tracker = self.bot._pump_spike_tracker["AKEUSDT"]
        self.assertEqual(len(analyses), 2)
        self.assertAlmostEqual(analyses[0][2], 12.0)
        self.assertAlmostEqual(analyses[1][2], 31.0)
        self.assertEqual(tracker["last_analysis_tier"], "strong")
        self.assertEqual(tracker["pump_low"], 100.0)
        self.assertEqual(tracker["ws_high"], 131.0)
        self.assertEqual(tracker["invalidated_high"], 0.0)
        self.assertTrue(tracker["active"])

    def test_twelve_percent_move_remains_light(self):
        """A normal light pump is analyzed without being promoted."""
        from unittest.mock import patch

        analyses = []

        class ImmediateThread:
            def __init__(self, target, args, daemon):
                self.args = args

            def start(self):
                analyses.append(self.args)

        with patch("threading.Thread", ImmediateThread), \
             patch.object(self.bot.config, "PUMP_NHE_AUTO_SHORT", False):
            for timestamp, price in [(100.0, 100.0), (101.0, 100.0),
                                     (102.0, 112.0)]:
                with patch("time.time", return_value=timestamp):
                    self.bot._ws_pump_spike_check(
                        "AKEUSDT", price, object(), object()
                    )

        tracker = self.bot._pump_spike_tracker["AKEUSDT"]
        self.assertEqual(len(analyses), 1)
        self.assertAlmostEqual(analyses[0][2], 12.0)
        self.assertEqual(tracker["last_analysis_tier"], "light")

    def test_exact_kline_wick_replaces_one_second_mark_high(self):
        """A sub-second AKE-like wick becomes the authoritative cycle peak."""
        from unittest.mock import patch

        analyses = []

        class ImmediateThread:
            def __init__(self, target, args, daemon):
                self.args = args

            def start(self):
                analyses.append(self.args)

        with patch("threading.Thread", ImmediateThread), \
             patch.object(self.bot.config, "PUMP_NHE_AUTO_SHORT", False):
            for timestamp, price in [(100.0, 0.100000), (101.0, 0.100000),
                                     (102.0, 0.112000)]:
                with patch("time.time", return_value=timestamp):
                    self.bot._ws_pump_spike_check(
                        "AKEUSDT", price, object(), object()
                    )
            changed = self.bot._ws_apply_exact_pump_high(
                "AKEUSDT", 0.164696, 102.25, object(), object()
            )

        tracker = self.bot._pump_spike_tracker["AKEUSDT"]
        self.assertTrue(changed)
        self.assertEqual(tracker["ws_high"], 0.164696)
        self.assertAlmostEqual(tracker["pump_pct"], 64.696)
        self.assertEqual(tracker["last_analysis_tier"], "strong")
        self.assertEqual(len(analyses), 2)
        self.assertEqual(analyses[-1][1], 0.164696)
        self.assertEqual(
            self.bot._fresh_pump_cycle_high("AKEUSDT", now=103.0),
            0.164696,
        )
        self.assertEqual(
            self.bot._fresh_pump_cycle_high("AKEUSDT", now=2000.0),
            0.0,
        )

    def test_price_streams_add_exact_kline_only_for_pump_coins(self):
        streams = self.bot._build_price_ws_streams(
            ["BTCUSDT", "AKEUSDT", "PORTALUSDT"],
            ["AKEUSDT", "PORTALUSDT"],
        ).split("/")
        self.assertIn("btcusdt@markPrice@1s", streams)
        self.assertIn("akeusdt@markPrice@1s", streams)
        self.assertIn("akeusdt@kline_1m", streams)
        self.assertIn("portalusdt@kline_1m", streams)
        self.assertNotIn("btcusdt@kline_1m", streams)

    def test_pump_profit_lock_has_independent_opt_in(self):
        from unittest.mock import patch

        pump_symbols = {"AKEUSDT"}
        with patch.object(self.bot.config, "PROFIT_LOCK_APPLY_PUMP", False):
            self.assertFalse(
                self.bot._profit_lock_applies_to_symbol(
                    "AKEUSDT", pump_symbols
                )
            )
            self.assertTrue(
                self.bot._profit_lock_applies_to_symbol(
                    "BTCUSDT", pump_symbols
                )
            )
        with patch.object(self.bot.config, "PROFIT_LOCK_APPLY_PUMP", True):
            self.assertTrue(
                self.bot._profit_lock_applies_to_symbol(
                    "AKEUSDT", pump_symbols
                )
            )

    def test_pump_profit_protection_has_independent_opt_in(self):
        from unittest.mock import patch

        pump_symbols = {"AKEUSDT"}
        with patch.object(self.bot.config, "PP_APPLY_PUMP", False), \
             patch.object(self.bot.config, "PP_APPLY_SCAN", True):
            self.assertFalse(
                self.bot._profit_protection_applies_to_symbol(
                    "AKEUSDT", pump_symbols
                )
            )
            self.assertTrue(
                self.bot._profit_protection_applies_to_symbol(
                    "BTCUSDT", pump_symbols
                )
            )
        with patch.object(self.bot.config, "PP_APPLY_PUMP", True):
            self.assertTrue(
                self.bot._profit_protection_applies_to_symbol(
                    "AKEUSDT", pump_symbols
                )
            )

    def test_rejected_peak_does_not_rearm_without_new_high(self):
        """Preserved history must not repeatedly analyze one stale peak."""
        from unittest.mock import patch

        analyses = []

        class ImmediateThread:
            def __init__(self, target, args, daemon):
                self.args = args

            def start(self):
                analyses.append(self.args)

        ticks = [(100.0, 100.0), (101.0, 100.0), (102.0, 112.0),
                 (112.0, 108.0), (113.0, 111.5), (114.0, 112.0)]
        with patch("threading.Thread", ImmediateThread), \
             patch.object(self.bot.config, "PUMP_NHE_AUTO_SHORT", False):
            for timestamp, price in ticks:
                with patch("time.time", return_value=timestamp):
                    self.bot._ws_pump_spike_check(
                        "AKEUSDT", price, object(), object()
                    )

        tracker = self.bot._pump_spike_tracker["AKEUSDT"]
        self.assertEqual(len(analyses), 1)
        self.assertFalse(tracker["active"])
        self.assertEqual(tracker["invalidated_high"], 112.0)




class PumpNoBosEntryTests(unittest.TestCase):
    """Như trước 26/09: không chờ nến 1m thủng đáy, nhưng vẫn chống vào trùng."""
    def setUp(self):
        import bot
        self.bot = bot
        self.coord = PumpEntryCoordinator()
        self.patch = __import__("unittest.mock", fromlist=["patch"]).patch.object(
            bot, "_pump_entry_coordinator", self.coord)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def _ex(self):
        class Ex:
            def get_klines(self, *a, **k):
                raise AssertionError("must not fetch 1m klines for BOS")
        return Ex()

    def test_prepare_returns_market_without_bos(self):
        prepared = self.bot._prepare_pump_short(self._ex(), "AAAUSDT", "ws_light", 110.0, 100.0, 100.0)
        self.assertIsNotNone(prepared)
        self.assertEqual(prepared[1].action, "MARKET")

    def test_second_entry_same_symbol_is_blocked(self):
        first = self.bot._prepare_pump_short(self._ex(), "AAAUSDT", "ws_light", 110.0, 100.0, 100.0)
        self.assertIsNotNone(first)
        second = self.bot._prepare_pump_short(self._ex(), "AAAUSDT", "pump_nhe", 110.0, 100.0, 100.0)
        self.assertIsNone(second)

    def test_price_far_above_entry_rejected(self):
        self.assertIsNone(self.bot._prepare_pump_short(self._ex(), "BBBUSDT", "ws_light", 110.0, 102.0, 100.0))


class PumpVelocityGateTests(unittest.TestCase):
    """Đỉnh thật = bay nhanh rồi rơi nhanh; pump bậc thang chậm không SHORT."""
    def setUp(self):
        import bot
        from unittest.mock import patch
        self.bot = bot
        bot._pump_spike_tracker.clear(); bot._executing_symbols.clear()
        with bot.lock:
            self.saved = (list(bot.state.get("pump_nhe_coins", [])), list(bot.state.get("pump_watch_coins", [])),
                          list(bot.state.get("open_positions", [])))
            bot.state["pump_nhe_coins"] = ["AAAUSDT"]; bot.state["pump_watch_coins"] = []
            bot.state["open_positions"] = []
        self.triggers = []
        cfg = {"PUMP_NHE_AUTO_SHORT": True, "PUMP_NHE_PRICE_RISE_PCT": 10.0, "PUMP_WS_LIGHT_PULLBACK_PCT": 0.6,
               "PUMP_WS_LIGHT_PEAK_MAX_AGE_SEC": 15.0, "PUMP_WS_LIGHT_MAX_ENTRY_DROP_PCT": 3.0,
               "PUMP_WS_CONFIRM_TICKS": 2, "PUMP_WS_SPEED_WINDOW_SEC": 60, "PUMP_WS_LIGHT_MIN_SPEED_PCT": 4.0,
               "MAX_OPEN_POSITIONS": 5}
        self.patches = [patch.object(bot.config, k, v, create=True) for k, v in cfg.items()]
        class Sync:
            def __init__(s, target=None, args=(), daemon=None, **_): s.t, s.a = target, args
            def start(s): s.t(*s.a)
        self.patches += [patch("threading.Thread", Sync),
                         patch.object(bot, "_ws_spike_full_analysis", lambda *a, **k: None),
                         patch.object(bot, "_ws_realtime_pump_short",
                                      lambda sym, *a: (self.triggers.append(sym), bot._executing_symbols.discard(sym)))]
        for p in self.patches: p.start()
    def tearDown(self):
        for p in self.patches: p.stop()
        with self.bot.lock:
            self.bot.state["pump_nhe_coins"], self.bot.state["pump_watch_coins"], self.bot.state["open_positions"] = self.saved
        self.bot._pump_spike_tracker.clear(); self.bot._executing_symbols.clear()
    def feed(self, ticks):
        from unittest.mock import patch
        for t, p in ticks:
            with patch("time.time", return_value=float(t)):
                self.bot._ws_pump_spike_check("AAAUSDT", p, None, None)
    def test_slow_grind_pullback_does_not_short(self):
        # +12% over 10 minutes (≈1.2%/min), then a 1% dip → not a blow-off top.
        ticks = [(i * 10, 100 + i * 0.2) for i in range(61)]          # 100 → 112
        ticks += [(611, 111.4), (612, 110.8), (613, 110.6)]
        self.feed(ticks)
        self.assertEqual(self.triggers, [])
    def test_fast_spike_then_fast_drop_shorts(self):
        ticks = [(i * 10, 100.0 + i * 0.05) for i in range(60)]       # slow base to ~103
        ticks += [(600 + i, 103.0 + i * 0.9) for i in range(11)]       # +9% in 10 s
        ticks += [(611, 111.5), (612, 110.9), (613, 110.6)]            # drop fast
        self.feed(ticks)
        self.assertEqual(self.triggers, ["AAAUSDT"])


class ImmediateShortTest(unittest.TestCase):
    def test_market_when_price_already_below_entry(self):
        from pump_entry_coordinator import decide_short_entry
        d = decide_short_entry(current_price=0.01481, planned_entry=0.0152364, market_when_below=True)
        self.assertEqual((d.action, d.price), ("MARKET", 0.01481))
        d = decide_short_entry(current_price=0.01481, planned_entry=0.0152364)
        self.assertEqual(d.action, "LIMIT")                      # old behaviour still available
        d = decide_short_entry(current_price=0.0130, planned_entry=0.0152364, market_when_below=True)
        self.assertEqual(d.action, "REJECT")                     # fell >5%: too late, skip


if __name__ == "__main__":
    unittest.main()
