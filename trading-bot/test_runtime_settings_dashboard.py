import os
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from unittest.mock import patch


class RuntimeSettingsTests(unittest.TestCase):
    def test_entry_offset_2_5_percent_and_toggles_round_trip(self):
        import runtime_settings

        with tempfile.TemporaryDirectory() as directory:
            sidecar = os.path.join(directory, "runtime_settings.json")
            module = types.SimpleNamespace()
            with patch.object(runtime_settings, "PATH", sidecar):
                saved = runtime_settings.save_updates({
                    "ENTRY_OFFSET_ENABLED": True,
                    "ENTRY_OFFSET_PCT": 0.025,
                    "PUMP_AUTO_SHORT": False,
                    "PUMP_AUTO_SHORT_SOFT": True,
                    "PUMP_TOP_MIN_SCORE": 77,
                    "PUMP_NHE_AUTO_SHORT": False,
                })
                runtime_settings.apply(module)
            self.assertEqual(saved["ENTRY_OFFSET_PCT"], 0.025)
            self.assertEqual(module.ENTRY_OFFSET_PCT, 0.025)
            self.assertFalse(module.PUMP_AUTO_SHORT)
            self.assertTrue(module.PUMP_AUTO_SHORT_SOFT)
            self.assertEqual(module.PUMP_TOP_MIN_SCORE, 77)


class PumpDashboardProjectionTests(unittest.TestCase):
    def test_newer_alert_is_used_without_old_signal_fields(self):
        import web_dashboard as web

        now = time.time()
        web._lock = threading.RLock()
        web._config = types.SimpleNamespace(
            LIVE_BASE_URL="https://example.invalid",
            PUMP_AUTO_SHORT=False,
            PUMP_AUTO_SHORT_SOFT=False,
            PUMP_TOP_MIN_SCORE=60,
            PUMP_SIGNAL_COOLDOWN_S=5,
        )
        web._state = {
            "pump_watch_coins": ["AAAUSDT"],
            "prices": {"AAAUSDT": 101.0},
            "pump_scan_status": {},
            "pump_signals": [{
                "symbol": "AAAUSDT", "timestamp": now - 20,
                "entry_price": 100.0, "pump_pct": 20.0, "score": 90,
                "is_pump_top": True, "rsi": 80, "volume_ratio": 8,
                "sl_price": 120, "tp1_price": 90, "signals": ["old"],
            }],
            "pump_alerts": {"AAAUSDT": {
                "ts": now - 1, "price": 101.0, "pump_pct": 7.0,
                "score": 44, "rsi": 61, "vol_ratio": 2.0,
                "reason": "new alert",
            }},
        }
        web._api_pump_state_inner._ticker_cache = {}
        web._api_pump_state_inner._ticker_ts = now
        web._api_pump_state_inner._ticker_try_ts = now
        with web.app.test_request_context("/api/pump"):
            payload = web._api_pump_state_inner().get_json()
        row = payload["coins"][0]
        self.assertEqual(row["event_source"], "alert")
        self.assertEqual(row["score"], 44)
        self.assertEqual(row["entry"], 101.0)
        self.assertEqual(row["sl"], 0)
        self.assertEqual(row["signals"], ["new alert"])


class TradeHistoryFileEndpointTests(unittest.TestCase):
    def test_reads_history_file_without_name_error(self):
        import json
        import trade_history
        import web_dashboard as web
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "trade_history.json")
            with open(path, "w") as f:
                json.dump([{"symbol": "AAAUSDT"}], f)
            web.app.config["TESTING"] = True
            client = web.app.test_client()
            with client.session_transaction() as session:
                session["authenticated"] = True
            with patch.object(trade_history, "HISTORY_FILE", path):
                body = client.get("/api/trade_history_file").get_json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["count"], 1)
class AutoPilotV2DashboardTests(unittest.TestCase):
    def test_real_enable_confirmation_reaches_service(self):
        import web_dashboard as web

        class Service:
            def __init__(self):
                self.calls = []

            def set_config(self, **kwargs):
                self.calls.append(kwargs)
                if kwargs.get("enabled") and not kwargs.get("confirm"):
                    return {"ok": False, "error": "confirmation required"}
                return {"ok": True}

        service = Service()
        old_state, old_lock = web._state, web._lock
        try:
            web._state = {"_autopilot_v2_service": service}
            web._lock = threading.RLock()
            web.app.config["TESTING"] = True
            client = web.app.test_client()
            with client.session_transaction() as session:
                session["authenticated"] = True
            denied = client.post("/api/autopilot-v2/config", json={"enabled": True})
            allowed = client.post("/api/autopilot-v2/config", json={"enabled": True, "confirm": True})
        finally:
            web._state, web._lock = old_state, old_lock

        self.assertEqual(denied.status_code, 400)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual([c["confirm"] for c in service.calls], [False, True])


class ExitPolicyDashboardTests(unittest.TestCase):
    def test_add_and_update_validate_and_persist_tp_only(self):
        import exit_controls
        import scanner
        import web_dashboard as web
        with tempfile.TemporaryDirectory() as directory:
            exit_controls.configure_store(os.path.join(directory, "exit.json"))
            old_state, old_lock, old_config, old_exchange = (
                web._state, web._lock, web._config, web._exchange
            )
            try:
                web._state = {"_watchlist": []}
                web._lock = threading.RLock()
                web._config = types.SimpleNamespace(FIXED_COINS=[])
                def exchange_state(path, params=None, signed=False):
                    if path.endswith("positionRisk"):
                        return [{"symbol": "EXITUSDT", "positionAmt": "0"}]
                    if path.endswith("openOrders") or path.endswith("openAlgoOrders"):
                        return []
                    raise AssertionError(path)
                web._exchange = types.SimpleNamespace(_get=exchange_state)
                web.app.config["TESTING"] = True
                client = web.app.test_client()
                with client.session_transaction() as session:
                    session["authenticated"] = True
                with patch.object(web, "_save_coins_to_config"), \
                     patch.object(scanner, "WATCHLIST", []):
                    bad = client.post("/api/coins/add", json={
                        "symbol": "EXITUSDT", "tp_only_exit": "yes"
                    })
                    self.assertEqual(bad.status_code, 400)
                    added = client.post("/api/coins/add", json={
                        "symbol": "EXITUSDT", "tp_only_exit": True
                    }).get_json()
                    self.assertTrue(added["ok"])
                    self.assertTrue(exit_controls.is_tp_only("EXITUSDT"))
                    updated = client.post("/api/coins/exit-policy", json={
                        "symbol": "EXITUSDT", "tp_only_exit": False
                    }).get_json()
                    self.assertTrue(updated["ok"])
                    self.assertFalse(exit_controls.is_tp_only("EXITUSDT"))
                    self.assertIn("Normal bot exits", updated["warning"])
            finally:
                web._state, web._lock, web._config, web._exchange = (
                    old_state, old_lock, old_config, old_exchange
                )

    def test_tp_only_add_fails_closed_and_duplicate_has_no_exchange_side_effect(self):
        import exit_controls
        import web_dashboard as web
        with tempfile.TemporaryDirectory() as directory:
            exit_controls.configure_store(os.path.join(directory, "exit.json"))
            old_state, old_lock, old_config, old_exchange = (
                web._state, web._lock, web._config, web._exchange
            )
            try:
                web._state = {"_watchlist": []}
                web._lock = threading.RLock()
                web._config = types.SimpleNamespace(FIXED_COINS=[])
                web._exchange = None
                web.app.config["TESTING"] = True
                client = web.app.test_client()
                with client.session_transaction() as session:
                    session["authenticated"] = True
                unavailable = client.post("/api/coins/add", json={
                    "symbol": "EXITUSDT", "tp_only_exit": True,
                })
                self.assertEqual(unavailable.status_code, 409)
                self.assertFalse(unavailable.get_json()["ok"])
                self.assertFalse(exit_controls.is_tp_only("EXITUSDT"))

                exchange = mock.Mock()
                web._exchange = exchange
                web._state["_watchlist"] = ["EXITUSDT"]
                duplicate = client.post("/api/coins/add", json={
                    "symbol": "EXITUSDT", "tp_only_exit": True,
                })
                self.assertFalse(duplicate.get_json()["ok"])
                exchange._get.assert_not_called()
                exchange._delete.assert_not_called()
                exchange.place_take_profit_order.assert_not_called()
            finally:
                web._state, web._lock, web._config, web._exchange = (
                    old_state, old_lock, old_config, old_exchange
                )

    def test_web_quick_trade_rejects_tp_only_before_exchange_calls(self):
        import exit_controls
        import web_dashboard as web
        with tempfile.TemporaryDirectory() as directory:
            exit_controls.configure_store(os.path.join(directory, "exit.json"))
            exit_controls.set_tp_only_exit("QUICKUSDT", True)
            old_state, old_lock, old_config, old_exchange = (
                web._state, web._lock, web._config, web._exchange
            )
            try:
                web._state = {"_watchlist": ["QUICKUSDT"]}
                web._lock = threading.RLock()
                web._config = types.SimpleNamespace()
                web._exchange = mock.Mock()
                web.app.config["TESTING"] = True
                client = web.app.test_client()
                with client.session_transaction() as session:
                    session["authenticated"] = True
                response = client.post("/api/quick_trade", json={
                    "symbol": "QUICKUSDT", "side": "LONG",
                })
                self.assertEqual(response.status_code, 409)
                self.assertFalse(response.get_json()["ok"])
                web._exchange.get_ticker_price.assert_not_called()
                web._exchange.place_market_order.assert_not_called()
            finally:
                web._state, web._lock, web._config, web._exchange = (
                    old_state, old_lock, old_config, old_exchange
                )

    def test_web_quick_trade_rechecks_policy_at_submit_boundary(self):
        import exit_controls
        import web_dashboard as web
        with tempfile.TemporaryDirectory() as directory:
            exit_controls.configure_store(os.path.join(directory, "exit.json"))
            old_state, old_lock, old_config, old_exchange = (
                web._state, web._lock, web._config, web._exchange
            )
            try:
                exchange = mock.Mock()
                def activate_then_price(symbol):
                    exit_controls.set_tp_only_exit(symbol, True)
                    return 100
                exchange.get_ticker_price.side_effect = activate_then_price
                exchange.set_leverage.return_value = 5
                exchange.get_account_balance.return_value = 100
                web._state = {"_watchlist": ["QUICKUSDT"]}
                web._lock = threading.RLock()
                web._config = types.SimpleNamespace(MAX_ORDER_USDT=10, LEVERAGE=5)
                web._exchange = exchange
                web.app.config["TESTING"] = True
                client = web.app.test_client()
                with client.session_transaction() as session:
                    session["authenticated"] = True
                with mock.patch("qty_utils.calc_qty_precise", return_value=(1.0, {})):
                    response = client.post("/api/quick_trade", json={
                        "symbol": "QUICKUSDT", "side": "LONG",
                    })
                self.assertEqual(response.status_code, 409)
                self.assertFalse(response.get_json()["ok"])
                exchange.place_market_order.assert_not_called()
            finally:
                web._state, web._lock, web._config, web._exchange = (
                    old_state, old_lock, old_config, old_exchange
                )

    def test_enable_rejects_live_position_without_final_tp_and_preserves_policy(self):
        import exit_controls
        import web_dashboard as web
        class Exchange:
            def __init__(self, with_tp=False):
                self.with_tp = with_tp
                self.deleted = []
            def _get(self, path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    return [{"symbol": "EXITUSDT", "positionAmt": "2"}]
                if path.endswith("openOrders"):
                    return []
                if path.endswith("openAlgoOrders"):
                    if not self.with_tp:
                        return []
                    return [{
                        "symbol": "EXITUSDT", "algoId": 7,
                        "orderType": "TAKE_PROFIT_MARKET", "triggerPrice": "120",
                        "quantity": "2", "side": "SELL", "reduceOnly": True,
                    }]
                return []
            def _delete(self, endpoint, params):
                self.deleted.append((endpoint, params))
            place_take_profit_order = mock.Mock()
        with tempfile.TemporaryDirectory() as directory:
            exit_controls.configure_store(os.path.join(directory, "exit.json"))
            old_state, old_lock, old_exchange = web._state, web._lock, web._exchange
            try:
                web._state = {"_watchlist": ["EXITUSDT"], "trade_log": []}
                web._lock = threading.RLock()
                web.app.config["TESTING"] = True
                client = web.app.test_client()
                with client.session_transaction() as session:
                    session["authenticated"] = True
                web._exchange = Exchange(with_tp=False)
                denied = client.post("/api/coins/exit-policy", json={
                    "symbol": "EXITUSDT", "tp_only_exit": True,
                })
                self.assertEqual(denied.status_code, 409)
                self.assertFalse(exit_controls.is_tp_only("EXITUSDT"))
                web._exchange = Exchange(with_tp=True)
                allowed = client.post("/api/coins/exit-policy", json={
                    "symbol": "EXITUSDT", "tp_only_exit": True,
                })
                self.assertEqual(allowed.status_code, 200)
                self.assertTrue(exit_controls.is_tp_only("EXITUSDT"))
                web._exchange.place_take_profit_order.assert_not_called()
            finally:
                web._state, web._lock, web._exchange = (
                    old_state, old_lock, old_exchange
                )

    def test_activation_publishes_policy_before_automated_stop_can_resume(self):
        import exit_controls
        import web_dashboard as web
        from exchange import BinanceFutures
        with tempfile.TemporaryDirectory() as directory:
            exit_controls.configure_store(os.path.join(directory, "exit.json"))
            exchange = BinanceFutures.__new__(BinanceFutures)
            exchange._tick_cache = {"LOCKUSDT": 0.1}
            exchange._post = mock.Mock(return_value={"algoId": 99})
            def get_state(path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    return [{"symbol": "LOCKUSDT", "positionAmt": "2"}]
                if path.endswith("openOrders"):
                    return []
                if path.endswith("openAlgoOrders"):
                    return {"orders": [{
                        "symbol": "LOCKUSDT", "algoId": 7,
                        "orderType": "TAKE_PROFIT_MARKET",
                        "triggerPrice": "120", "quantity": "2",
                        "side": "SELL", "reduceOnly": True,
                    }]}
                raise AssertionError(path)
            exchange._get = get_state
            old_state, old_lock, old_exchange = web._state, web._lock, web._exchange
            entered_persist = threading.Event()
            release_persist = threading.Event()
            stop_done = threading.Event()
            activation = []
            stop_result = []
            original_persist = exit_controls._store._persist_locked
            def blocked_persist():
                entered_persist.set()
                self.assertTrue(release_persist.wait(2))
                original_persist()
            try:
                web._state = {"_watchlist": ["LOCKUSDT"], "trade_log": []}
                web._lock = threading.RLock()
                web._exchange = exchange
                with mock.patch.object(
                    exit_controls._store, "_persist_locked",
                    side_effect=blocked_persist,
                ):
                    activation_thread = threading.Thread(
                        target=lambda: activation.append(
                            web._apply_tp_only_policy("LOCKUSDT", True)
                        )
                    )
                    activation_thread.start()
                    self.assertTrue(entered_persist.wait(2))
                    def place_stop():
                        stop_result.append(exchange.place_stop_loss_order(
                            "LOCKUSDT", "SELL", 2, 90,
                        ))
                        stop_done.set()
                    stop_thread = threading.Thread(target=place_stop)
                    stop_thread.start()
                    self.assertFalse(stop_done.wait(0.1))
                    exchange._post.assert_not_called()
                    release_persist.set()
                    activation_thread.join(2)
                    stop_thread.join(2)
                self.assertFalse(activation_thread.is_alive())
                self.assertFalse(stop_thread.is_alive())
                self.assertTrue(activation[0][0]["tp_only_exit"])
                self.assertEqual(stop_result, [{}])
                exchange._post.assert_not_called()
            finally:
                release_persist.set()
                web._state, web._lock, web._exchange = (
                    old_state, old_lock, old_exchange
                )

    def test_activation_publishes_policy_before_automated_tp_can_resume(self):
        import exit_controls
        import web_dashboard as web
        from exchange import BinanceFutures
        with tempfile.TemporaryDirectory() as directory:
            exit_controls.configure_store(os.path.join(directory, "exit.json"))
            exchange = BinanceFutures.__new__(BinanceFutures)
            exchange._tick_cache = {"LOCKUSDT": 0.1}
            exchange._post = mock.Mock(return_value={"algoId": 99})
            def get_state(path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    return [{"symbol": "LOCKUSDT", "positionAmt": "2"}]
                if path.endswith("openOrders"):
                    return []
                if path.endswith("openAlgoOrders"):
                    return {"orders": [{
                        "symbol": "LOCKUSDT", "algoId": 7,
                        "orderType": "TAKE_PROFIT_MARKET",
                        "triggerPrice": "120", "quantity": "2",
                        "side": "SELL", "reduceOnly": True,
                    }]}
                raise AssertionError(path)
            exchange._get = get_state
            old_state, old_lock, old_exchange = web._state, web._lock, web._exchange
            entered_persist = threading.Event()
            release_persist = threading.Event()
            tp_done = threading.Event()
            activation = []
            tp_result = []
            original_persist = exit_controls._store._persist_locked
            def blocked_persist():
                entered_persist.set()
                self.assertTrue(release_persist.wait(2))
                original_persist()
            try:
                web._state = {"_watchlist": ["LOCKUSDT"], "trade_log": []}
                web._lock = threading.RLock()
                web._exchange = exchange
                with mock.patch.object(
                    exit_controls._store, "_persist_locked",
                    side_effect=blocked_persist,
                ):
                    activation_thread = threading.Thread(
                        target=lambda: activation.append(
                            web._apply_tp_only_policy("LOCKUSDT", True)
                        )
                    )
                    activation_thread.start()
                    self.assertTrue(entered_persist.wait(2))
                    def place_tp():
                        tp_result.append(exchange.place_take_profit_order(
                            "LOCKUSDT", "SELL", 2, 120,
                        ))
                        tp_done.set()
                    tp_thread = threading.Thread(target=place_tp)
                    tp_thread.start()
                    self.assertFalse(tp_done.wait(0.1))
                    exchange._post.assert_not_called()
                    release_persist.set()
                    activation_thread.join(2)
                    tp_thread.join(2)
                self.assertFalse(activation_thread.is_alive())
                self.assertFalse(tp_thread.is_alive())
                self.assertTrue(activation[0][0]["tp_only_exit"])
                self.assertEqual(tp_result[0]["algoId"], 7)
                exchange._post.assert_not_called()
            finally:
                release_persist.set()
                web._state, web._lock, web._exchange = (
                    old_state, old_lock, old_exchange
                )

    def test_classic_grid_setup_serializes_with_tp_only_activation(self):
        import exit_controls
        import web_dashboard as web
        from grid_strategy import GridBot

        entered_submit = threading.Event()
        release_submit = threading.Event()

        class Exchange:
            def __init__(self):
                self.orders = []
            def _post(self, path, params):
                if not self.orders:
                    entered_submit.set()
                    self.assert_released()
                order = dict(params, orderId=len(self.orders) + 1)
                self.orders.append(order)
                return order
            def assert_released(self):
                if not release_submit.wait(2):
                    raise AssertionError("submit was not released")
            def _get(self, path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    return [{"symbol": "GRIDUSDT", "positionAmt": "0"}]
                if path.endswith("openOrders"):
                    return list(self.orders)
                if path.endswith("openAlgoOrders"):
                    return []
                raise AssertionError(path)

        with tempfile.TemporaryDirectory() as directory:
            exit_controls.configure_store(os.path.join(directory, "exit.json"))
            old_state, old_lock, old_exchange = web._state, web._lock, web._exchange
            exchange = Exchange()
            notifier = types.SimpleNamespace(
                telegram=types.SimpleNamespace(send=mock.Mock())
            )
            grid = GridBot("GRIDUSDT", 90, 110, 10, 100, exchange, notifier)
            setup_errors, activation = [], []
            activation_done = threading.Event()
            try:
                web._state = {"_watchlist": ["GRIDUSDT"], "trade_log": [], "grids": {}}
                web._lock = threading.RLock()
                web._exchange = exchange
                setup_thread = threading.Thread(
                    target=lambda: self._capture_error(setup_errors, grid.setup, 100)
                )
                setup_thread.start()
                self.assertTrue(entered_submit.wait(2))
                activation_thread = threading.Thread(target=lambda: (
                    activation.append(web._apply_tp_only_policy("GRIDUSDT", True)),
                    activation_done.set(),
                ))
                activation_thread.start()
                self.assertFalse(activation_done.wait(0.1))
                release_submit.set()
                setup_thread.join(2)
                activation_thread.join(2)
                self.assertFalse(setup_thread.is_alive())
                self.assertFalse(activation_thread.is_alive())
                self.assertEqual(setup_errors, [])
                self.assertEqual(len(exchange.orders), 10)
                self.assertIsNone(activation[0][0])
                self.assertIn("pending", activation[0][1]["error"].lower())
                self.assertFalse(exit_controls.is_tp_only("GRIDUSDT"))
            finally:
                release_submit.set()
                web._state, web._lock, web._exchange = (
                    old_state, old_lock, old_exchange
                )

    def test_classic_grid_replacement_serializes_with_tp_only_activation(self):
        import exit_controls
        import web_dashboard as web
        from grid_strategy import GridBot

        entered_submit = threading.Event()
        release_submit = threading.Event()

        class Exchange:
            def __init__(self):
                self.orders = []
            def get_ticker_price(self, symbol):
                return 95
            def _post(self, path, params):
                entered_submit.set()
                if not release_submit.wait(2):
                    raise AssertionError("replacement was not released")
                order = dict(params, orderId=1)
                self.orders.append(order)
                return order
            def _get(self, path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    return [{"symbol": "GRIDUSDT", "positionAmt": "0"}]
                if path.endswith("openOrders"):
                    return list(self.orders)
                if path.endswith("openAlgoOrders"):
                    return []
                raise AssertionError(path)

        with tempfile.TemporaryDirectory() as directory:
            exit_controls.configure_store(os.path.join(directory, "exit.json"))
            old_state, old_lock, old_exchange = web._state, web._lock, web._exchange
            exchange = Exchange()
            notifier = types.SimpleNamespace(
                telegram=types.SimpleNamespace(send=mock.Mock())
            )
            grid = GridBot("GRIDUSDT", 90, 110, 10, 100, exchange, notifier)
            replacement_errors, activation = [], []
            activation_done = threading.Event()
            try:
                web._state = {
                    "_watchlist": ["GRIDUSDT"], "trade_log": [],
                    "grids": {"GRIDUSDT": grid},
                }
                web._lock = threading.RLock()
                web._exchange = exchange
                replacement_thread = threading.Thread(
                    target=lambda: self._capture_error(
                        replacement_errors, grid._on_order_filled, 90
                    )
                )
                replacement_thread.start()
                self.assertTrue(entered_submit.wait(2))
                activation_thread = threading.Thread(target=lambda: (
                    activation.append(web._apply_tp_only_policy("GRIDUSDT", True)),
                    activation_done.set(),
                ))
                activation_thread.start()
                self.assertFalse(activation_done.wait(0.1))
                release_submit.set()
                replacement_thread.join(2)
                activation_thread.join(2)
                self.assertFalse(replacement_thread.is_alive())
                self.assertFalse(activation_thread.is_alive())
                self.assertEqual(replacement_errors, [])
                self.assertEqual(len(exchange.orders), 1)
                self.assertIsNone(activation[0][0])
                self.assertIn("classic Grid", activation[0][1]["error"])
                self.assertFalse(exit_controls.is_tp_only("GRIDUSDT"))
            finally:
                release_submit.set()
                web._state, web._lock, web._exchange = (
                    old_state, old_lock, old_exchange
                )

    @staticmethod
    def _capture_error(errors, callback, *args):
        try:
            callback(*args)
        except Exception as exc:
            errors.append(exc)

    def test_enable_while_flat_cleans_conditional_exits_from_both_apis(self):
        import exit_controls
        import web_dashboard as web

        class Exchange:
            def __init__(self):
                self.deleted = []
            def _get(self, path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    return [{"symbol": "FLATUSDT", "positionAmt": "0"}]
                if path.endswith("openOrders"):
                    return [
                        {"symbol": "FLATUSDT", "orderId": 2,
                         "type": "STOP_MARKET", "reduceOnly": True},
                    ]
                if path.endswith("openAlgoOrders"):
                    return {"orders": [
                        {"symbol": "FLATUSDT", "algoId": 3,
                         "orderType": "TRAILING_STOP_MARKET", "reduceOnly": True},
                        {"symbol": "OTHERUSDT", "algoId": 4,
                         "orderType": "TAKE_PROFIT_MARKET", "reduceOnly": True},
                    ]}
                raise AssertionError(path)
            def _delete(self, endpoint, params):
                self.deleted.append((endpoint, params))

        with tempfile.TemporaryDirectory() as directory:
            exit_controls.configure_store(os.path.join(directory, "exit.json"))
            old_state, old_lock, old_exchange = web._state, web._lock, web._exchange
            try:
                web._state = {"_watchlist": ["FLATUSDT"], "trade_log": []}
                web._lock = threading.RLock()
                web._exchange = Exchange()
                web.app.config["TESTING"] = True
                client = web.app.test_client()
                with client.session_transaction() as session:
                    session["authenticated"] = True
                response = client.post("/api/coins/exit-policy", json={
                    "symbol": "FLATUSDT", "tp_only_exit": True,
                })
                self.assertEqual(response.status_code, 200)
                self.assertTrue(exit_controls.is_tp_only("FLATUSDT"))
                self.assertEqual(web._exchange.deleted, [
                    ("/fapi/v1/order", {"symbol": "FLATUSDT", "orderId": 2}),
                    ("/fapi/v1/algoOrder", {"symbol": "FLATUSDT", "algoId": 3}),
                ])
            finally:
                web._state, web._lock, web._exchange = (
                    old_state, old_lock, old_exchange
                )
    def test_flat_activation_rejects_active_grid_and_unmanaged_entry(self):
        import exit_controls
        import web_dashboard as web

        class Exchange:
            def __init__(self, pending=None):
                self.pending = list(pending or [])
                self.deleted = []
            def _get(self, path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    return [{"symbol": "FLATUSDT", "positionAmt": "0"}]
                if path.endswith("openOrders"):
                    return self.pending
                if path.endswith("openAlgoOrders"):
                    return []
                raise AssertionError(path)
            def _delete(self, endpoint, params):
                self.deleted.append((endpoint, params))

        with tempfile.TemporaryDirectory() as directory:
            exit_controls.configure_store(os.path.join(directory, "exit.json"))
            old_state, old_lock, old_exchange = web._state, web._lock, web._exchange
            try:
                web._lock = threading.RLock()
                web.app.config["TESTING"] = True
                client = web.app.test_client()
                with client.session_transaction() as session:
                    session["authenticated"] = True

                web._state = {
                    "_watchlist": ["FLATUSDT"], "trade_log": [],
                    "grid_copy_symbols": {"FLATUSDT"},
                }
                web._exchange = Exchange()
                active_grid = client.post("/api/coins/exit-policy", json={
                    "symbol": "FLATUSDT", "tp_only_exit": True,
                })
                self.assertEqual(active_grid.status_code, 409)
                self.assertIn("Grid Copy", active_grid.get_json()["msg"])
                self.assertFalse(exit_controls.is_tp_only("FLATUSDT"))
                self.assertEqual(web._exchange.deleted, [])

                web._state = {"_watchlist": ["FLATUSDT"], "trade_log": []}
                web._exchange = Exchange([{
                    "symbol": "FLATUSDT", "orderId": 41,
                    "clientOrderId": "legacy_limit", "type": "LIMIT",
                    "side": "BUY", "origQty": "2", "reduceOnly": False,
                }])
                unmanaged = client.post("/api/coins/exit-policy", json={
                    "symbol": "FLATUSDT", "tp_only_exit": True,
                })
                self.assertEqual(unmanaged.status_code, 409)
                self.assertIn("Unmanaged pending", unmanaged.get_json()["msg"])
                self.assertFalse(exit_controls.is_tp_only("FLATUSDT"))
                self.assertEqual(web._exchange.deleted, [])
            finally:
                web._state, web._lock, web._exchange = (
                    old_state, old_lock, old_exchange
                )

    def test_flat_activation_allows_durably_managed_entry_with_final_tp(self):
        import exit_controls
        import web_dashboard as web

        class Exchange:
            def __init__(self):
                self.deleted = []
            def _get(self, path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    return [{"symbol": "FLATUSDT", "positionAmt": "0"}]
                if path.endswith("openOrders"):
                    return [{
                        "symbol": "FLATUSDT", "orderId": 42,
                        "clientOrderId": "managed_limit", "type": "LIMIT",
                        "side": "BUY", "origQty": "2", "reduceOnly": False,
                    }]
                if path.endswith("openAlgoOrders"):
                    return []
                raise AssertionError(path)
            def _delete(self, endpoint, params):
                self.deleted.append((endpoint, params))

        with tempfile.TemporaryDirectory() as directory:
            exit_controls.configure_store(os.path.join(directory, "exit.json"))
            old_state, old_lock, old_exchange = web._state, web._lock, web._exchange
            try:
                web._state = {
                    "_watchlist": ["FLATUSDT"], "trade_log": [],
                    "pending_smart_orders": {"managed_limit": {
                        "symbol": "FLATUSDT", "side": "LONG",
                        "client_order_id": "managed_limit", "qty": 2,
                        "sl": 90, "tp": 120, "timestamp": 1,
                        "strategy": "test",
                    }},
                }
                web._lock = threading.RLock()
                web._exchange = Exchange()
                web.app.config["TESTING"] = True
                client = web.app.test_client()
                with client.session_transaction() as session:
                    session["authenticated"] = True
                response = client.post("/api/coins/exit-policy", json={
                    "symbol": "FLATUSDT", "tp_only_exit": True,
                })
                self.assertEqual(response.status_code, 200)
                self.assertTrue(exit_controls.is_tp_only("FLATUSDT"))
                self.assertEqual(web._exchange.deleted, [])
            finally:
                web._state, web._lock, web._exchange = (
                    old_state, old_lock, old_exchange
                )


if __name__ == "__main__":
    unittest.main()
