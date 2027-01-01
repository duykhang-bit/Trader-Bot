import json
import os
import tempfile
import threading
import types
import unittest
from unittest import mock

import exit_controls as ec
from exchange import BinanceFutures


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "exit-controls.json")
        ec.configure_store(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_policy_is_legacy_behavior_and_false_removes_override(self):
        self.assertEqual(ec.get_policy("adausdt"), {"tp_only_exit": False})
        ec.set_tp_only_exit("ADAUSDT", True)
        self.assertTrue(ec.is_tp_only("adausdt"))
        self.assertFalse(os.path.exists(self.path + ".tmp"))
        with open(self.path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["policies"]["ADAUSDT"], {"tp_only_exit": True})
        ec.set_tp_only_exit("ADAUSDT", False)
        self.assertFalse(ec.is_tp_only("ADAUSDT"))
        self.assertEqual(ec.ExitControlStore(self.path).policies(), {})

    def test_policy_persistence_failure_rolls_back_runtime_state(self):
        with mock.patch.object(
            ec._store, "_persist_locked", side_effect=OSError("disk full")
        ):
            with self.assertRaisesRegex(OSError, "disk full"):
                ec.set_tp_only_exit("ADAUSDT", True)
        self.assertFalse(ec.is_tp_only("ADAUSDT"))

    def test_existing_corrupt_or_invalid_policy_state_fails_closed(self):
        invalid_states = (
            "{not-json",
            json.dumps({
                "version": 1,
                "policies": {"XUSDT": {"tp_only_exit": "yes"}},
                "accepted_exits": [],
            }),
        )
        for index, payload in enumerate(invalid_states):
            path = os.path.join(self.tmp.name, f"invalid-{index}.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(payload)
            with self.subTest(index=index):
                with self.assertRaises((ValueError, json.JSONDecodeError)):
                    ec.ExitControlStore(path)

    def test_tp_only_blocks_every_early_exit_but_allows_final_tp_and_manual(self):
        ec.set_tp_only_exit("XUSDT", True)
        blocked = [
            "copy_leader_request", "strategy_time_exit", "autopilot_exit",
            "max_loss", "pump_exit", "profit_lock", "trailing", "partial_tp",
            "generic_stop", "emergency_exit", "strategy_exit",
        ]
        for source in blocked:
            with self.subTest(source=source):
                self.assertFalse(ec.authorize_bot_exit("XUSDT", source))
        self.assertFalse(ec.authorize_bot_exit("XUSDT", "bot_sl", conditional_kind="stop_loss"))
        self.assertFalse(ec.authorize_bot_exit("XUSDT", "final_tp", conditional_kind="market"))
        self.assertTrue(ec.authorize_bot_exit("XUSDT", "final_tp", conditional_kind="take_profit"))
        self.assertTrue(ec.authorize_bot_exit("XUSDT", "manual_web"))
        self.assertTrue(ec.authorize_bot_exit("XUSDT", "liquidation"))
        self.assertTrue(ec.authorize_bot_exit("LEGACYUSDT", "max_loss"))

    def _exchange(self):
        exchange = BinanceFutures.__new__(BinanceFutures)
        exchange._tick_cache = {}
        exchange._round_price = lambda price, symbol="", round_up=False: price
        exchange._post = mock.Mock(return_value={"orderId": 77})
        return exchange

    def test_exchange_denies_market_close_skips_sl_and_tags_allowed_close(self):
        ec.set_tp_only_exit("XUSDT", True)
        exchange = self._exchange()
        with self.assertRaises(PermissionError):
            exchange.place_market_order("XUSDT", "SELL", 2, reduce_only=True,
                                        source="max_loss")
        self.assertFalse(exchange._post.called)
        skipped = exchange.place_stop_loss_order("XUSDT", "SELL", 2, 90,
                                                  source="bot_sl")
        self.assertFalse(skipped)
        exchange.place_market_order("XUSDT", "SELL", 2, reduce_only=True,
                                    source="manual_web", reason="button")
        params = exchange._post.call_args.args[1]
        self.assertTrue(params["newClientOrderId"].startswith("webclose_"))
        owned = ec._store.find("XUSDT", order_id="77")
        self.assertEqual(owned["source"], "manual_web")


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        ec.configure_store(os.path.join(self.tmp.name, "state.json"))
        ec.set_tp_only_exit("XUSDT", True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_keeps_only_exact_full_final_tp_and_preserves_entry(self):
        class Fake:
            def __init__(self):
                self.deleted = []
                self.placed = []
            def _get(self, path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    return [{"symbol": "XUSDT", "positionAmt": "3"}]
                if path.endswith("openOrders"):
                    return [
                        {"symbol": "XUSDT", "orderId": 1, "type": "LIMIT", "reduceOnly": False},
                        {"symbol": "XUSDT", "orderId": 2, "type": "STOP_MARKET", "reduceOnly": True},
                    ]
                return {"orders": [
                    {"symbol": "XUSDT", "algoId": 3, "orderType": "TAKE_PROFIT_MARKET",
                     "triggerPrice": "120", "quantity": "1", "side": "SELL", "reduceOnly": True},
                    {"symbol": "XUSDT", "algoId": 4, "orderType": "TAKE_PROFIT_MARKET",
                     "triggerPrice": "120", "quantity": "3", "side": "SELL", "reduceOnly": True},
                ]}
            def _delete(self, endpoint, params):
                self.deleted.append((endpoint, params))
            def place_take_profit_order(self, *args, **kwargs):
                self.placed.append((args, kwargs))
                return {"algoId": 9}
        exchange = Fake()
        result = ec.reconcile_tp_only_exits(exchange, "XUSDT", "LONG", 3, 120)
        self.assertTrue(result["ok"])
        self.assertFalse(result["placed"])
        self.assertEqual({tuple(sorted(params.items())) for _, params in exchange.deleted}, {
            (("orderId", 2), ("symbol", "XUSDT")),
            (("algoId", 3), ("symbol", "XUSDT")),
        })
        self.assertEqual(exchange.placed, [])

    def test_flat_recheck_places_nothing(self):
        exchange = mock.Mock()
        exchange._get.return_value = [{"symbol": "XUSDT", "positionAmt": "0"}]
        result = ec.reconcile_tp_only_exits(exchange, "XUSDT", "LONG", 3, 120)
        self.assertTrue(result["flat"])
        exchange.place_take_profit_order.assert_not_called()

    def test_exchange_close_before_cancellation_aborts_without_deleting(self):
        class Fake:
            def __init__(self):
                self.position_reads = iter((3, 0))
                self.deleted = []
                self.place_take_profit_order = mock.Mock()
            def _get(self, path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    amount = next(self.position_reads)
                    return [{"symbol": "XUSDT", "positionAmt": str(amount)}]
                if path.endswith("openOrders"):
                    return [{"symbol": "XUSDT", "orderId": 2, "type": "STOP_MARKET",
                             "reduceOnly": True}]
                return []
            def _delete(self, endpoint, params):
                self.deleted.append((endpoint, params))
        exchange = Fake()
        result = ec.reconcile_tp_only_exits(exchange, "XUSDT", "LONG", 3, 120)
        self.assertTrue(result["flat"])
        self.assertEqual(exchange.deleted, [])
        exchange.place_take_profit_order.assert_not_called()

    def test_flat_cleanup_rejects_position_opened_during_cancellation(self):
        class Fake:
            def __init__(self):
                self.position_reads = iter((0, 0, 0, 1))
                self.deleted = []
            def _get(self, path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    amount = next(self.position_reads)
                    return [{"symbol": "XUSDT", "positionAmt": str(amount)}]
                if path.endswith("openOrders"):
                    return [{
                        "symbol": "XUSDT", "orderId": 2,
                        "type": "STOP_MARKET", "reduceOnly": True,
                    }]
                return []
            def _delete(self, endpoint, params):
                self.deleted.append((endpoint, params))
        exchange = Fake()
        result = ec.reconcile_flat_tp_only_exits(exchange, "XUSDT")
        self.assertFalse(result["ok"])
        self.assertFalse(result["flat"])
        self.assertEqual(result["cancelled"], 1)
        self.assertIn("position opened", result["error"])
        self.assertEqual(exchange.deleted, [
            ("/fapi/v1/order", {"symbol": "XUSDT", "orderId": 2}),
        ])

    def test_partial_fill_before_placement_resizes_final_tp(self):
        class Fake:
            def __init__(self):
                self.position_reads = iter((3, 3, 2, 2))
                self.deleted = []
                self.placed = []
            def _get(self, path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    amount = next(self.position_reads)
                    return [{"symbol": "XUSDT", "positionAmt": str(amount)}]
                if path.endswith("openOrders"):
                    return [{"symbol": "XUSDT", "orderId": 2, "type": "STOP_MARKET",
                             "reduceOnly": True}]
                return []
            def _delete(self, endpoint, params):
                self.deleted.append((endpoint, params))
            def place_take_profit_order(self, *args, **kwargs):
                self.placed.append((args, kwargs))
                return {"algoId": 9}
        exchange = Fake()
        result = ec.reconcile_tp_only_exits(exchange, "XUSDT", "LONG", 3, 120)
        self.assertTrue(result["ok"])
        self.assertEqual(result["qty"], 2)
        self.assertEqual(exchange.placed[0][0][2], 2)

    def test_replacement_failure_preserves_every_existing_exit(self):
        class Fake:
            def __init__(self):
                self.deleted = []
            def _get(self, path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    return [{"symbol": "XUSDT", "positionAmt": "3"}]
                if path.endswith("openOrders"):
                    return [{
                        "symbol": "XUSDT", "orderId": 2,
                        "type": "STOP_MARKET", "reduceOnly": True,
                    }]
                return {"orders": [{
                    "symbol": "XUSDT", "algoId": 3,
                    "orderType": "TAKE_PROFIT_MARKET",
                    "triggerPrice": "110", "quantity": "1",
                    "side": "SELL", "reduceOnly": True,
                }]}
            def _delete(self, endpoint, params):
                self.deleted.append((endpoint, params))
            def place_take_profit_order(self, *args, **kwargs):
                raise RuntimeError("Binance rejected replacement")
        exchange = Fake()
        result = ec.reconcile_tp_only_exits(exchange, "XUSDT", "LONG", 3, 120)
        self.assertFalse(result["ok"])
        self.assertEqual(result["cancelled"], 0)
        self.assertEqual(exchange.deleted, [])

    def test_flat_after_replacement_acceptance_cancels_only_replacement(self):
        self._assert_replacement_race_cleanup(0)

    def test_partial_fill_after_replacement_acceptance_cancels_only_replacement(self):
        self._assert_replacement_race_cleanup(2)

    def _assert_replacement_race_cleanup(self, final_amount):
        class Fake:
            def __init__(self):
                self.position_reads = iter((3, 3, 3, final_amount))
                self.deleted = []
            def _get(self, path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    amount = next(self.position_reads)
                    return [{"symbol": "XUSDT", "positionAmt": str(amount)}]
                if path.endswith("openOrders"):
                    return [{
                        "symbol": "XUSDT", "orderId": 2,
                        "type": "STOP_MARKET", "reduceOnly": True,
                    }]
                return {"orders": [{
                    "symbol": "XUSDT", "algoId": 3,
                    "orderType": "TAKE_PROFIT_MARKET",
                    "triggerPrice": "110", "quantity": "1",
                    "side": "SELL", "reduceOnly": True,
                }]}
            def _delete(self, endpoint, params):
                self.deleted.append((endpoint, params))
            def place_take_profit_order(self, *args, **kwargs):
                return {"algoId": 9, "status": "NEW"}
        exchange = Fake()
        result = ec.reconcile_tp_only_exits(exchange, "XUSDT", "LONG", 3, 120)
        self.assertFalse(result["ok"])
        self.assertTrue(result["replacement_cancelled"])
        self.assertEqual(exchange.deleted, [
            ("/fapi/v1/algoOrder", {"symbol": "XUSDT", "algoId": 9}),
        ])


class IncompatibleEntryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        ec.configure_store(os.path.join(self.tmp.name, "state.json"))
        ec.set_tp_only_exit("XUSDT", True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_telegram_quick_trade_and_classic_grid_reject_before_order(self):
        from grid_strategy import GridBot
        from telegram_commands import TelegramCommandHandler

        quick = types.SimpleNamespace(
            send=mock.Mock(),
            _get_exchange=mock.Mock(side_effect=AssertionError("exchange touched")),
        )
        TelegramCommandHandler._quick_trade_now(quick, "XUSDT", "LONG")
        quick._get_exchange.assert_not_called()
        self.assertIn("chỉ đóng bằng TP", quick.send.call_args.args[0])

        exchange = mock.Mock()
        notifier = types.SimpleNamespace(
            telegram=types.SimpleNamespace(send=mock.Mock())
        )
        grid = GridBot("XUSDT", 90, 110, 10, 100, exchange, notifier)
        with self.assertRaisesRegex(ValueError, "TP-only"):
            grid.setup(100)
        exchange._post.assert_not_called()

    def test_grid_copy_rejects_tp_only_before_service_or_exchange_state(self):
        from grid_copy import GridCopyService
        service = GridCopyService.__new__(GridCopyService)
        result = service._start_grid(
            symbol="XUSDT", lower=90, upper=110, grids=20,
            margin_usdt=20, leverage=5,
        )
        self.assertFalse(result["ok"])
        self.assertIn("chỉ đóng bằng TP", result["error"])

    def _telegram_handler(self, *, tracker=None):
        from telegram_commands import TelegramCommandHandler
        managed_limit = mock.Mock(return_value={"status": "NEW", "orderId": 11})
        managed_market = mock.Mock(return_value={
            "status": "FILLED", "orderId": 12, "price": 100,
            "tp_only_protected": True,
        })
        state = {
            "liq_tracker": tracker,
            "_submit_managed_limit": managed_limit,
            "_submit_tp_only_managed_market": managed_market,
        }
        handler = TelegramCommandHandler(
            "token", "chat", state, threading.RLock(), [],
            types.SimpleNamespace(LEVERAGE=5, MAX_ORDER_USDT=10),
        )
        exchange = types.SimpleNamespace(
            set_leverage=mock.Mock(return_value=5),
            get_ticker_price=mock.Mock(return_value=100),
            get_klines=mock.Mock(side_effect=RuntimeError("use ATR fallback")),
            place_limit_order=mock.Mock(), place_market_order=mock.Mock(),
            place_stop_loss_order=mock.Mock(), place_take_profit_order=mock.Mock(),
        )
        handler._get_exchange = mock.Mock(return_value=exchange)
        handler.send = mock.Mock()
        return handler, exchange, managed_limit, managed_market

    def _run_telegram_callback(self, handler, *, activate_during_analysis=False):
        entry = {
            "entry_price": 100, "current_price": 100, "sl": 95, "tp": 110,
            "use_limit": False, "method": "test", "confluence_score": 2,
        }
        def find_entry(*args, **kwargs):
            if activate_during_analysis:
                ec.set_tp_only_exit("XUSDT", True)
            return entry
        with mock.patch("smart_entry.find_optimal_entry", side_effect=find_entry), \
                mock.patch("qty_utils.calc_qty_precise", return_value=(1.0, {})), \
                mock.patch("telegram_commands.time.sleep", return_value=None):
            handler._execute_trade_from_callback("LONG", 95, 110, "XUSDT")

    def test_telegram_confirmed_market_uses_managed_final_tp_boundary(self):
        handler, exchange, managed_limit, managed_market = self._telegram_handler()
        self._run_telegram_callback(handler)
        managed_market.assert_called_once()
        managed_limit.assert_not_called()
        exchange.place_market_order.assert_not_called()
        self.assertTrue(any("MANUAL" in call.args[0] for call in handler.send.call_args_list))

    def test_telegram_confirmed_limit_is_durably_managed_until_fill(self):
        tracker = types.SimpleNamespace(
            is_connected=lambda: True,
            get_strongest_liq_below=lambda *args, **kwargs: 99,
            get_strongest_liq_above=lambda *args, **kwargs: 110,
        )
        handler, exchange, managed_limit, managed_market = self._telegram_handler(
            tracker=tracker
        )
        self._run_telegram_callback(handler)
        managed_limit.assert_called_once()
        self.assertEqual(managed_limit.call_args.args[7], "telegram_confirmed_trade")
        managed_market.assert_not_called()
        exchange.place_limit_order.assert_not_called()
        exchange.place_take_profit_order.assert_not_called()

    def test_telegram_market_activation_race_uses_managed_boundary(self):
        ec.set_tp_only_exit("XUSDT", False)
        handler, exchange, managed_limit, managed_market = self._telegram_handler()
        self._run_telegram_callback(handler, activate_during_analysis=True)
        managed_market.assert_called_once()
        managed_limit.assert_not_called()
        exchange.place_market_order.assert_not_called()

    def test_telegram_limit_activation_race_uses_managed_boundary(self):
        ec.set_tp_only_exit("XUSDT", False)
        tracker = types.SimpleNamespace(
            is_connected=lambda: True,
            get_strongest_liq_below=lambda *args, **kwargs: 99,
            get_strongest_liq_above=lambda *args, **kwargs: 110,
        )
        handler, exchange, managed_limit, managed_market = self._telegram_handler(
            tracker=tracker
        )
        self._run_telegram_callback(handler, activate_during_analysis=True)
        managed_limit.assert_called_once()
        managed_market.assert_not_called()
        exchange.place_limit_order.assert_not_called()

    def test_telegram_ambiguous_limit_error_never_falls_back_to_market(self):
        tracker = types.SimpleNamespace(
            is_connected=lambda: True,
            get_strongest_liq_below=lambda *args, **kwargs: 99,
            get_strongest_liq_above=lambda *args, **kwargs: 110,
        )
        handler, exchange, managed_limit, managed_market = self._telegram_handler(
            tracker=tracker
        )
        managed_limit.side_effect = RuntimeError("accepted outcome ambiguous")
        self._run_telegram_callback(handler)
        managed_limit.assert_called_once()
        managed_market.assert_not_called()
        exchange.place_market_order.assert_not_called()
        messages = [call.args[0] for call in handler.send.call_args_list]
        self.assertFalse(any("MANUAL" in message for message in messages))
        self.assertTrue(any("Lỗi đặt lệnh" in message for message in messages))

    def test_telegram_confirmed_tp_failure_never_reports_success(self):
        handler, exchange, managed_limit, managed_market = self._telegram_handler()
        managed_market.side_effect = RuntimeError("final TP rejected")
        self._run_telegram_callback(handler)
        managed_market.assert_called_once()
        exchange.place_market_order.assert_not_called()
        messages = [call.args[0] for call in handler.send.call_args_list]
        self.assertFalse(any("MANUAL" in message for message in messages))
        self.assertTrue(any("Lỗi đặt lệnh" in message for message in messages))


class AttributionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        ec.configure_store(os.path.join(self.tmp.name, "state.json"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_distinct_sources_are_evidence_backed_and_loss_is_not_sl_evidence(self):
        cases = [
            ("unknown", {"type": "STOP_MARKET", "clientOrderId": ""}, []),
            ("unknown", {"type": "TAKE_PROFIT_MARKET", "clientOrderId": ""}, []),
            ("manual_ios", {"type": "MARKET", "clientOrderId": "ios_abc"}, []),
            ("liquidation", {}, [{"incomeType": "INSURANCE_CLEAR"}]),
            ("unknown", {"type": "MARKET", "clientOrderId": "external_x"}, []),
        ]
        for expected, order, income in cases:
            with self.subTest(expected=expected, order_type=order.get("type")):
                order = {"orderId": 1, **order}
                got = ec.resolve_close_source(None, "XUSDT", fills=[{"orderId": 1, "time": 2}],
                                              orders=[order], income=income)
                self.assertEqual(got["source"], expected)
        owned_cases = (
            ("bot_sl", {"orderId": "sl", "type": "STOP_MARKET"}),
            ("final_tp", {"orderId": "tp", "type": "TAKE_PROFIT_MARKET"}),
            ("copy_leader_request", {"orderId": "copy", "type": "MARKET"}),
            ("strategy_time_exit", {"orderId": "time", "type": "MARKET"}),
        )
        for source, order in owned_cases:
            ec.register_accepted_exit("XUSDT", source, order)
            got = ec.resolve_close_source(
                None, "XUSDT", fills=[{"orderId": order["orderId"], "time": 2}],
                orders=[order], income=[]
            )
            self.assertEqual(got["source"], source)
        # A negative realized PnL field alone must remain unknown.
        got = ec.resolve_close_source(None, "XUSDT",
                                      fills=[{"orderId": 9, "time": 2, "realizedPnl": "-9"}],
                                      orders=[{"orderId": 9, "type": "MARKET"}], income=[])
        self.assertEqual(got["source"], "unknown")

    def test_trade_history_preserves_close_source_and_reason(self):
        import trade_history
        path = os.path.join(self.tmp.name, "history.json")
        rows = [{"symbol": "XUSDT", "status": "CLOSED",
                 "close_source": "manual_ios",
                 "close_reason": "Manual/iOS exchange action"}]
        with mock.patch.object(trade_history, "HISTORY_FILE", path):
            self.assertTrue(trade_history.save_history(rows))
            self.assertEqual(trade_history.load_history(), rows)


class ManualCloseTests(unittest.TestCase):
    def test_closeall_tags_manual_source_and_preserves_pending_entries(self):
        from telegram_commands import TelegramCommandHandler
        class Exchange:
            def __init__(self):
                self.closed = []
                self.deleted = []
                self.cancel_all_orders = mock.Mock()
            def _get(self, path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    return [
                        {"symbol": "XUSDT", "positionAmt": "2"},
                        {"symbol": "YUSDT", "positionAmt": "-3"},
                    ]
                if path.endswith("openOrders"):
                    symbol = (params or {}).get("symbol")
                    return [
                        {"symbol": symbol, "orderId": f"entry-{symbol}",
                         "reduceOnly": False},
                        {"symbol": symbol, "orderId": f"exit-{symbol}",
                         "reduceOnly": True},
                    ]
                if path.endswith("openAlgoOrders"):
                    return []
                return []
            def _delete(self, endpoint, params):
                self.deleted.append((endpoint, params))
            def place_market_order(self, symbol, side, qty, **kwargs):
                self.closed.append((symbol, side, qty, kwargs))
                return {"orderId": len(self.closed)}
        state = {"protected_pending_order_coins": []}
        handler = TelegramCommandHandler(
            "token", "chat", state, threading.RLock(), [],
            types.SimpleNamespace(),
        )
        exchange = Exchange()
        handler._get_exchange = lambda: exchange
        result = handler.handle("/closeall")
        self.assertIn("Đã đóng 2 lệnh", result)
        self.assertEqual([row[0] for row in exchange.closed], ["XUSDT", "YUSDT"])
        self.assertTrue(all(row[3]["source"] == "manual" for row in exchange.closed))
        exchange.cancel_all_orders.assert_not_called()
        self.assertEqual(
            {params["orderId"] for _, params in exchange.deleted},
            {"exit-XUSDT", "exit-YUSDT"},
        )


if __name__ == "__main__":
    unittest.main()
