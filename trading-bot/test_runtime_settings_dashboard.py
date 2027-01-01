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
                # Toggling the policy must never read or mutate exchange orders.
                web._exchange = types.SimpleNamespace()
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
                    self.assertIn("bật lại", updated["warning"])
                    web._state["grids"] = {"EXITUSDT": object()}
                    grid = client.post("/api/coins/exit-policy", json={
                        "symbol": "EXITUSDT", "tp_only_exit": True
                    })
                    self.assertEqual(grid.status_code, 409)
                    self.assertFalse(exit_controls.is_tp_only("EXITUSDT"))
            finally:
                web._state, web._lock, web._config, web._exchange = (
                    old_state, old_lock, old_config, old_exchange
                )









    @staticmethod
    def _capture_error(errors, callback, *args):
        try:
            callback(*args)
        except Exception as exc:
            errors.append(exc)




if __name__ == "__main__":
    unittest.main()
