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
