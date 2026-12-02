import os
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import exchange as exchange_mod
import intraday_paper
from exchange import BinanceFutures


class FakeResp:
    def __init__(self, status, payload=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.text = ""

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class ExchangeRateLimitTests(unittest.TestCase):
    def setUp(self):
        BinanceFutures._rl_until = 0.0
        self.ex = BinanceFutures("k", "s", testnet=True)

    def tearDown(self):
        BinanceFutures._rl_until = 0.0

    def test_signed_retry_is_resigned_after_rate_limit(self):
        seen = []

        def request(method, url, params=None, timeout=None):
            seen.append(dict(params))
            return FakeResp(429, headers={"Retry-After": "1"}) if len(seen) == 1 else FakeResp(200, {"ok": 1})

        clock = [1000.0]
        with mock.patch.object(self.ex.session, "request", side_effect=request), \
             mock.patch.object(exchange_mod.time, "time", side_effect=lambda: clock[0]), \
             mock.patch.object(exchange_mod.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)):
            self.assertEqual(self.ex._get("/x", {"a": 1}, signed=True), {"ok": 1})
        self.assertEqual(len(seen), 2)
        self.assertGreater(seen[1]["timestamp"], seen[0]["timestamp"])
        self.assertNotIn("signature", {"a": 1})

    def test_rate_limit_is_shared_across_instances(self):
        other = BinanceFutures("k", "s", testnet=True)
        sleeps = []
        with mock.patch.object(self.ex.session, "request", return_value=FakeResp(418, headers={"Retry-After": "90"})), \
             mock.patch.object(exchange_mod.time, "sleep", side_effect=sleeps.append):
            self.assertIsNone(self.ex._get("/x", retries=1))
        with mock.patch.object(other.session, "request", return_value=FakeResp(200, {"ok": 1})), \
             mock.patch.object(exchange_mod.time, "sleep", side_effect=sleeps.append):
            self.assertEqual(other._get("/y"), {"ok": 1})
        self.assertTrue(sleeps and sleeps[-1] > 80)


def kl(open_ms, high, low, close, minutes=5):
    return [open_ms, close, high, low, close, 0, open_ms + minutes * 60_000 - 1]


class FakeExchange:
    def __init__(self, broken=()):
        self.broken = set(broken)
        self.calls = []

    def get_mark_price(self, symbol):
        self.calls.append(("mark", symbol))
        return 100.0

    def get_klines(self, symbol, interval, limit=200):
        self.calls.append((interval, symbol))
        if symbol in self.broken:
            return None
        now_ms = int(NOW * 1000)
        step = 300_000 if interval == "5m" else 4 * 3600_000
        start = now_ms - limit * step
        return [kl(start + i * step, 101, 99, 100, 5 if interval == "5m" else 240) for i in range(limit)]


NOW = datetime(2026, 12, 2, 15, 0, 30, tzinfo=timezone.utc).timestamp()


class IntradayWorkerTests(unittest.TestCase):
    def make(self, ex, now):
        tmp = tempfile.mkdtemp()
        patcher = mock.patch.object(intraday_paper, "PERSISTENCE_FILE", os.path.join(tmp, "j.json"))
        patcher.start()
        self.addCleanup(patcher.stop)
        cfg = SimpleNamespace(INTRADAY_PAPER_ENABLED=True, INTRADAY_PAPER_SYMBOLS=["BTCUSDT", "ETHUSDT"])
        svc = intraday_paper.IntradayPaperService(cfg, ex, now_fn=lambda: now)
        svc._data["symbols"] = ["BTCUSDT", "ETHUSDT"]
        svc._data["selector"]["last_scan"] = now  # no auto scan thread
        return svc

    def run_one_pass(self, svc):
        def stop_after(*_a, **_k):
            svc._stop.set()
            return True
        with mock.patch.object(svc._wake, "wait", side_effect=stop_after):
            svc._worker()

    def test_none_klines_on_one_coin_does_not_skip_others(self):
        ex = FakeExchange(broken={"BTCUSDT"})
        svc = self.make(ex, NOW)
        self.run_one_pass(svc)
        self.assertIn(("5m", "ETHUSDT"), ex.calls)
        self.assertIn(("4h", "ETHUSDT"), ex.calls)
        errors = svc._data["errors"]
        self.assertEqual(errors[-1]["symbol"], "BTCUSDT")
        self.assertIn("rate limit", errors[-1]["error"])
        self.assertIn("ETHUSDT", svc._data["status"])

    def test_idle_outside_window_makes_no_api_calls(self):
        ex = FakeExchange()
        idle = datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc).timestamp()
        svc = self.make(ex, idle)
        self.run_one_pass(svc)
        self.assertEqual(ex.calls, [])
        self.assertEqual(svc._data["status"]["ETHUSDT"]["state"], "WINDOW_CLOSED")


if __name__ == "__main__":
    unittest.main()


class IntradayRealSelectionTests(unittest.TestCase):
    def make(self):
        tmp = tempfile.mkdtemp()
        patcher = mock.patch.object(intraday_paper, "PERSISTENCE_FILE", os.path.join(tmp, "j.json"))
        patcher.start()
        self.addCleanup(patcher.stop)
        cfg = SimpleNamespace(INTRADAY_PAPER_ENABLED=True)
        return intraday_paper.IntradayPaperService(cfg, FakeExchange(), now_fn=lambda: NOW)

    def test_passing_coins_go_real_and_survive_restart(self):
        svc = self.make()
        with svc._lock:
            svc._data["candidates"]["NEARUSDT"] = {"eligible": True, "source": "auto_90d_retest"}
            svc._data["candidates"]["SSVUSDT"] = {"eligible": True, "source": "auto_90d_fixed"}
            svc._sync_real_symbols_locked()
            svc._persist_locked()
        self.assertEqual(svc._data["real_symbols"], ["ETHUSDT", "LINKUSDT", "NEARUSDT"])
        again = intraday_paper.IntradayPaperService(SimpleNamespace(INTRADAY_PAPER_ENABLED=True), FakeExchange(), now_fn=lambda: NOW)
        self.assertIn("NEARUSDT", again._data["real_symbols"])
        self.assertNotIn("SSVUSDT", again._data["real_symbols"])

    def test_user_off_sticks_and_failed_scan_drops_out(self):
        svc = self.make()
        with svc._lock:
            svc._data["candidates"]["NEARUSDT"] = {"eligible": True, "source": "auto_90d_retest"}
            svc._sync_real_symbols_locked()
        self.assertTrue(svc.set_real_symbol("NEARUSDT", False)["ok"])
        with svc._lock:
            svc._sync_real_symbols_locked()
        self.assertNotIn("NEARUSDT", svc._data["real_symbols"])
        self.assertTrue(svc.set_real_symbol("NEARUSDT", True)["ok"])
        self.assertIn("NEARUSDT", svc._data["real_symbols"])
        with svc._lock:
            svc._data["candidates"]["NEARUSDT"] = {"eligible": False, "source": "auto_90d_retest"}
            svc._sync_real_symbols_locked()
        self.assertNotIn("NEARUSDT", svc._data["real_symbols"])
        self.assertFalse(svc.set_real_symbol("SSVUSDT", True)["ok"])


class ScanHeadroomTests(unittest.TestCase):
    def test_scan_waits_while_ip_weight_is_high(self):
        class Ex(FakeExchange):
            used_weight_1m = 1500
            used_weight_at = NOW
            _rl_until = 0.0
        tmp = tempfile.mkdtemp()
        with mock.patch.object(intraday_paper, "PERSISTENCE_FILE", os.path.join(tmp, "j.json")):
            svc = intraday_paper.IntradayPaperService(SimpleNamespace(), Ex(), now_fn=lambda: NOW)
            sleeps = []
            def sleep(sec):
                sleeps.append(sec)
                if len(sleeps) == 3:
                    Ex.used_weight_1m = 300
            svc._sleep = sleep
            svc._wait_for_api_headroom()
        self.assertEqual(len(sleeps), 3)
