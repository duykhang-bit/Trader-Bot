import threading
import unittest
from unittest.mock import patch


class Telegram:
    def __init__(self):
        self.messages = []

    def send(self, message, **kwargs):
        self.messages.append(message)


class Notifier:
    def __init__(self):
        self.telegram = Telegram()


class ManagedExchange:
    def __init__(self, position=0.0, order_status="PARTIALLY_FILLED", executed=0.4):
        self.position = position
        self.order_status = order_status
        self.executed = executed
        self.deleted = []
        self.sl_calls = []
        self.tp_calls = []
        self.market_calls = []
        self.limit_calls = []
        self.fail_sl = False

    def _get(self, endpoint, params=None, signed=False, **kwargs):
        if endpoint == "/fapi/v1/order":
            return {
                "symbol": "AAAUSDT", "orderId": 7,
                "status": self.order_status,
                "executedQty": str(self.executed),
            }
        if endpoint == "/fapi/v2/positionRisk":
            return [{"symbol": "AAAUSDT", "positionAmt": str(self.position)}]
        if endpoint == "/fapi/v1/openOrders":
            return []
        raise AssertionError(endpoint)

    def _delete(self, endpoint, params=None, **kwargs):
        self.deleted.append(dict(params or {}))
        self.order_status = "CANCELED"
        return {"status": "CANCELED", "executedQty": str(self.executed)}

    def place_stop_loss_order(self, symbol, side, qty, price):
        self.sl_calls.append((symbol, side, qty, price))
        if self.fail_sl:
            raise RuntimeError("SL unavailable")
        return {"status": "NEW", "orderId": 90}

    def place_take_profit_order(self, symbol, side, qty, price):
        self.tp_calls.append((symbol, side, qty, price))
        return {"status": "NEW", "orderId": 91}

    def place_limit_order(self, symbol, side, qty, price, **kwargs):
        self.limit_calls.append((symbol, side, qty, price, kwargs))
        return {
            "status": "NEW", "orderId": 92, "price": str(price),
            "clientOrderId": kwargs.get("client_order_id", ""),
        }
    def place_market_order(self, symbol, side, qty, reduce_only=False, **kwargs):
        self.market_calls.append((symbol, side, qty, reduce_only))
        self.position = 0.0
        return {"status": "FILLED"}


class ManagedEntryLifecycleTests(unittest.TestCase):
    def setUp(self):
        import bot
        self.bot = bot
        self.notifier = Notifier()
        self.record = {
            "symbol": "AAAUSDT", "side": "LONG",
            "client_order_id": "scan_owned123", "order_id": 7,
            "qty": 1.0, "sl": 95.0, "tp": 110.0,
            "timestamp": 100.0, "strategy": "scanner_liquidity",
        }
        self.saved = []
        self.save_patch = patch.object(
            bot, "_save_managed_entries",
            side_effect=lambda records: self.saved.append(dict(records)),
        )
        self.sleep_patch = patch.object(bot.time, "sleep", return_value=None)
        self.save_mock = self.save_patch.start()
        self.sleep_patch.start()
        with bot.lock:
            bot.state["pending_smart_orders"] = {"scan_owned123": dict(self.record)}
            bot.state["_sltp_cooldown"] = {}
            bot.state["open_positions"] = []

    def tearDown(self):
        self.save_patch.stop()
        self.sleep_patch.stop()

    def test_tp_only_managed_fill_places_only_full_final_tp(self):
        import exit_controls
        class Exchange(ManagedExchange):
            def _get(self, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v1/openAlgoOrders":
                    return []
                return super()._get(endpoint, params, signed, **kwargs)
            def place_take_profit_order(self, symbol, side, qty, price, **kwargs):
                self.tp_calls.append((symbol, side, qty, price, kwargs))
                return {"status": "NEW", "algoId": 91}
        exchange = Exchange(position=0.4, order_status="FILLED", executed=0.4)
        exit_controls.set_tp_only_exit("AAAUSDT", True)
        try:
            ok = self.bot._protect_managed_fill(
                exchange, self.notifier, "scan_owned123", self.record,
                {"status": "FILLED", "executedQty": "0.4"},
            )
        finally:
            exit_controls.set_tp_only_exit("AAAUSDT", False)
        self.assertTrue(ok)
        self.assertEqual(exchange.sl_calls, [])
        self.assertEqual(exchange.tp_calls[0][:4], (
            "AAAUSDT", "SELL", 0.4, 110.0,
        ))
        self.assertNotIn("scan_owned123", self.bot.state["pending_smart_orders"])

    def test_tp_only_telegram_limit_fill_uses_same_final_tp_invariant(self):
        import exit_controls
        record = dict(self.record)
        record.update({
            "client_order_id": "telemanual_owned",
            "strategy": "telegram_confirmed_trade",
        })
        with self.bot.lock:
            self.bot.state["pending_smart_orders"] = {
                "telemanual_owned": record,
            }

        class Exchange(ManagedExchange):
            def _get(self, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v1/openAlgoOrders":
                    return []
                return super()._get(endpoint, params, signed, **kwargs)
            def place_take_profit_order(self, symbol, side, qty, price, **kwargs):
                self.tp_calls.append((symbol, side, qty, price, kwargs))
                return {"status": "NEW", "algoId": 93}

        exchange = Exchange(position=0.4, order_status="FILLED", executed=0.4)
        exit_controls.set_tp_only_exit("AAAUSDT", True)
        try:
            ok = self.bot._protect_managed_fill(
                exchange, self.notifier, "telemanual_owned", record,
                {"status": "FILLED", "executedQty": "0.4"},
            )
        finally:
            exit_controls.set_tp_only_exit("AAAUSDT", False)
        self.assertTrue(ok)
        self.assertEqual(exchange.sl_calls, [])
        self.assertEqual(exchange.tp_calls[0][:4], (
            "AAAUSDT", "SELL", 0.4, 110.0,
        ))
        self.assertNotIn("telemanual_owned", self.bot.state["pending_smart_orders"])

    def test_tp_only_telegram_market_tp_failure_remains_owned(self):
        import exit_controls
        bot = self.bot

        class Exchange:
            def __init__(self):
                self.position = 0.0
            def _get(self, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v2/positionRisk":
                    return [{"symbol": "AAAUSDT", "positionAmt": str(self.position)}]
                if endpoint in ("/fapi/v1/openOrders", "/fapi/v1/openAlgoOrders"):
                    return []
                raise AssertionError(endpoint)
            def place_market_order(self, symbol, side, qty, **kwargs):
                self.position = float(qty)
                return {"status": "FILLED", "orderId": 44, "executedQty": str(qty)}
            def place_take_profit_order(self, *args, **kwargs):
                raise RuntimeError("final TP rejected")

        exchange = Exchange()
        with bot.lock:
            old_exchange = bot.state.get("_exchange")
            bot.state["_exchange"] = None
            bot.state["pending_smart_orders"] = {}
        exit_controls.set_tp_only_exit("AAAUSDT", True)
        try:
            with self.assertRaises(bot.TPOnlyProtectionError):
                bot._submit_tp_only_managed_market(
                    exchange, "AAAUSDT", "BUY", 0.4, 95, 110,
                    "telegram_confirmed_trade",
                )
            key, owned = next(iter(bot.state["pending_smart_orders"].items()))
            self.assertTrue(key.startswith(bot.TELEGRAM_CLIENT_PREFIX))
            self.assertEqual(owned["order_id"], 44)
            self.assertEqual(owned["tp"], 110)
            self.assertTrue(owned["tp_only"])
        finally:
            exit_controls.set_tp_only_exit("AAAUSDT", False)
            with bot.lock:
                bot.state["_exchange"] = old_exchange
                bot.state["pending_smart_orders"] = {}

    def test_accepted_limit_persist_failure_retains_owned_order_without_resubmit(self):
        bot = self.bot
        exchange = ManagedExchange(position=0.0, order_status="NEW", executed=0.0)
        attempts = []
        def persist(records):
            attempts.append({key: dict(value) for key, value in records.items()})
            if len(attempts) == 2:
                raise OSError("disk full after exchange acceptance")
        self.save_mock.side_effect = persist
        with bot.lock:
            old_exchange = bot.state.get("_exchange")
            bot.state["_exchange"] = None
            bot.state["pending_smart_orders"] = {}
        try:
            result = bot._submit_managed_limit(
                exchange, "AAAUSDT", "BUY", 1.0, 100.0,
                95.0, 110.0, "telegram_confirmed_trade",
                prefix=bot.TELEGRAM_CLIENT_PREFIX,
            )
            self.assertEqual(result["orderId"], 92)
            self.assertEqual(len(exchange.limit_calls), 1)
            self.assertEqual(exchange.market_calls, [])
            key, owned = next(iter(bot.state["pending_smart_orders"].items()))
            self.assertTrue(key.startswith(bot.TELEGRAM_CLIENT_PREFIX))
            self.assertEqual(owned["order_id"], 92)
            self.assertEqual(len(attempts), 2)
            self.assertIsNone(next(iter(attempts[0].values()))["order_id"])
        finally:
            with bot.lock:
                bot.state["_exchange"] = old_exchange
                bot.state["pending_smart_orders"] = {}

    def test_partially_filled_terminal_limit_never_falls_back_to_market(self):
        bot = self.bot
        class Exchange(ManagedExchange):
            def place_limit_order(self, symbol, side, qty, price, **kwargs):
                self.limit_calls.append((symbol, side, qty, price, kwargs))
                return {
                    "status": "CANCELED", "orderId": 93,
                    "executedQty": "0.4", "price": str(price),
                    "clientOrderId": kwargs.get("client_order_id", ""),
                }
        exchange = Exchange(position=0.0, order_status="CANCELED", executed=0.4)
        with bot.lock:
            old_exchange = bot.state.get("_exchange")
            bot.state["_exchange"] = None
            bot.state["pending_smart_orders"] = {}
        try:
            result = bot._submit_managed_limit(
                exchange, "AAAUSDT", "BUY", 1.0, 100.0,
                95.0, 110.0, "telegram_confirmed_trade",
                prefix=bot.TELEGRAM_CLIENT_PREFIX,
            )
            self.assertEqual(result["status"], "CANCELED")
            self.assertEqual(result["executedQty"], "0.4")
            self.assertEqual(len(exchange.limit_calls), 1)
            self.assertEqual(exchange.market_calls, [])
            self.assertEqual(len(bot.state["pending_smart_orders"]), 1)
        finally:
            with bot.lock:
                bot.state["_exchange"] = old_exchange
                bot.state["pending_smart_orders"] = {}

    def test_scanner_partial_fill_cancels_remainder_and_protects_live_qty(self):
        exchange = ManagedExchange(position=0.4)
        ok = self.bot._protect_managed_fill(
            exchange, self.notifier, "scan_owned123", self.record,
            {"status": "PARTIALLY_FILLED", "executedQty": "0.4"},
        )
        self.assertTrue(ok)
        self.assertEqual(exchange.deleted, [{"symbol": "AAAUSDT", "orderId": 7}])
        self.assertEqual(exchange.sl_calls, [("AAAUSDT", "SELL", 0.4, 95.0)])
        self.assertEqual(exchange.tp_calls, [("AAAUSDT", "SELL", 0.4, 110.0)])
        self.assertNotIn("scan_owned123", self.bot.state["pending_smart_orders"])
        self.assertIn("AAAUSDT", self.bot.state["_sltp_cooldown"])

    def test_scanner_sl_failure_emergency_flattens_without_cooldown(self):
        exchange = ManagedExchange(position=0.4)
        exchange.fail_sl = True
        ok = self.bot._protect_managed_fill(
            exchange, self.notifier, "scan_owned123", self.record,
            {"status": "FILLED", "executedQty": "0.4"},
        )
        self.assertFalse(ok)
        self.assertEqual(len(exchange.sl_calls), 3)
        self.assertEqual(exchange.tp_calls, [])
        self.assertEqual(exchange.market_calls, [("AAAUSDT", "SELL", 0.4, True)])
        self.assertNotIn("AAAUSDT", self.bot.state["_sltp_cooldown"])
        self.assertNotIn("scan_owned123", self.bot.state["pending_smart_orders"])

    def test_restart_reconciles_owned_partial_fill(self):
        exchange = ManagedExchange(position=0.4)
        active = self.bot._reconcile_managed_entries_on_startup(exchange, self.notifier)
        self.assertEqual(active, 0)
        self.assertEqual(exchange.sl_calls[0][2], 0.4)
        self.assertNotIn("scan_owned123", self.bot.state["pending_smart_orders"])

    def test_split_cancellation_is_not_misclassified_as_fill(self):
        split = dict(self.record)
        split.update({
            "client_order_id": "splitliq_owned", "strategy": "split_liq_leg1"
        })
        with self.bot.lock:
            self.bot.state["pending_smart_orders"] = {"splitliq_owned": split}
        exchange = ManagedExchange(position=0.0, order_status="CANCELED", executed=0.0)
        active = self.bot._reconcile_managed_entries_on_startup(exchange, self.notifier)
        self.assertEqual(active, 0)
        self.assertEqual(exchange.sl_calls, [])
        self.assertEqual(exchange.market_calls, [])
        self.assertNotIn("splitliq_owned", self.bot.state["pending_smart_orders"])

    def test_split_first_leg_partial_fill_is_protected_immediately(self):
        split = dict(self.record)
        split.update({
            "client_order_id": "splitliq_partial",
            "strategy": "split_liq_leg1",
        })
        with self.bot.lock:
            self.bot.state["pending_smart_orders"] = {
                "splitliq_partial": split
            }
        exchange = ManagedExchange(position=0.4)
        ok = self.bot._protect_managed_fill(
            exchange, self.notifier, "splitliq_partial", split,
            {"status": "PARTIALLY_FILLED", "executedQty": "0.4"},
        )
        self.assertTrue(ok)
        self.assertEqual(exchange.deleted[0], {
            "symbol": "AAAUSDT", "orderId": 7,
        })
        self.assertEqual(exchange.sl_calls, [
            ("AAAUSDT", "SELL", 0.4, 95.0),
        ])
        self.assertEqual(exchange.tp_calls, [
            ("AAAUSDT", "SELL", 0.4, 110.0),
        ])

    def test_split_second_leg_can_submit_at_full_symbol_capacity(self):
        bot = self.bot
        exchange = ManagedExchange(position=0.4)
        with bot.lock:
            old_exchange = bot.state.get("_exchange")
            old_running = bot.state.get("running")
            old_paused = bot.state.get("paused")
            bot.state["_exchange"] = None
            bot.state["running"] = True
            bot.state["paused"] = False
        try:
            with patch.object(bot.config, "MAX_OPEN_POSITIONS", 1):
                placed = bot._submit_managed_limit(
                    exchange, "AAAUSDT", "BUY", 0.6, 90.0,
                    85.0, 110.0, strategy="split_liq_leg2",
                    prefix=bot.SPLIT_LIQ_CLIENT_PREFIX,
                    allow_existing_symbol=True,
                )
            self.assertTrue(placed)
            self.assertEqual(len(exchange.limit_calls), 1)
        finally:
            with bot.lock:
                bot.state["_exchange"] = old_exchange
                bot.state["running"] = old_running
                bot.state["paused"] = old_paused

    def test_terminal_second_leg_is_removed_not_marked_filled(self):
        from types import SimpleNamespace

        bot = self.bot
        split = SimpleNamespace(filled1=True, filled2=False)
        with bot.lock:
            bot.state["split_positions"] = {"AAAUSDT": split}
            bot.state["pending_smart_orders"] = {
                "splitliq_terminal": {
                    **self.record,
                    "client_order_id": "splitliq_terminal",
                    "strategy": "split_liq_leg2",
                }
            }
        bot._drop_terminal_split_leg2(
            "AAAUSDT", "splitliq_terminal", "CANCELED"
        )
        self.assertFalse(split.filled2)
        self.assertNotIn("AAAUSDT", bot.state["split_positions"])
        self.assertNotIn(
            "splitliq_terminal", bot.state["pending_smart_orders"]
        )


class PauseContinuityTests(unittest.TestCase):
    def test_pause_keeps_lifetime_running_and_protection_can_continue(self):
        import bot
        import web_dashboard as web

        pending = {"scan_owned": {"symbol": "AAAUSDT"}}
        state = {
            "running": True, "paused": False,
            "pending_smart_orders": pending,
            "_entry_submit_lock": threading.Lock(),
        }
        web._state = state
        web._lock = threading.RLock()
        web.app.config["TESTING"] = True
        client = web.app.test_client()
        with client.session_transaction() as session:
            session["authenticated"] = True
        response = client.post("/api/toggle", json={})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(state["running"])
        self.assertTrue(state["paused"])
        self.assertIs(state["pending_smart_orders"], pending)

        exchange = ManagedExchange(position=0.4)
        notifier = Notifier()
        record = {
            "symbol": "AAAUSDT", "side": "LONG",
            "client_order_id": "scan_owned", "order_id": 7,
            "qty": 1.0, "sl": 95.0, "tp": 110.0,
            "timestamp": 100.0, "strategy": "scanner_liquidity",
        }
        with bot.lock:
            bot.state["pending_smart_orders"] = {"scan_owned": record}
            bot.state["_sltp_cooldown"] = {}
        with patch.object(bot, "_save_managed_entries"), patch.object(bot.time, "sleep"):
            self.assertTrue(bot._protect_managed_fill(
                exchange, notifier, "scan_owned", record,
                {"status": "PARTIALLY_FILLED", "executedQty": "0.4"},
            ))
        self.assertEqual(len(exchange.sl_calls), 1)

    def test_pause_during_entry_preflight_blocks_final_submission(self):
        import bot

        class RaceExchange:
            def __init__(self):
                self.limit_calls = []
            def _get(self, endpoint, params=None, signed=False, **kwargs):
                if endpoint == "/fapi/v2/positionRisk":
                    with bot.lock:
                        bot.state["paused"] = True
                    return []
                if endpoint == "/fapi/v1/openOrders":
                    return []
                raise AssertionError(endpoint)
            def place_limit_order(self, symbol, side, qty, price, **kwargs):
                self.limit_calls.append((symbol, side, qty, price))
                return {"status": "NEW"}

        exchange = RaceExchange()
        with bot.lock:
            old_exchange = bot.state.get("_exchange")
            old_running = bot.state.get("running")
            old_paused = bot.state.get("paused")
            bot.state["_exchange"] = exchange
            bot.state["running"] = True
            bot.state["paused"] = False
        try:
            result = bot._place_entry_order_safely(
                exchange, "AAAUSDT", "BUY", 1.0,
                order_type="LIMIT", price=100.0,
            )
            self.assertFalse(result)
            self.assertEqual(exchange.limit_calls, [])
        finally:
            with bot.lock:
                bot.state["_exchange"] = old_exchange
                bot.state["running"] = old_running
                bot.state["paused"] = old_paused


if __name__ == "__main__":
    unittest.main()
