import os
import tempfile
import threading
import time
import types
import unittest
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
if __name__ == "__main__":
    unittest.main()
