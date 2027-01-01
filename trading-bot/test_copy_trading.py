"""Unit tests for copy_trading.CopyTradingService mirroring logic (no network)."""
import os
import tempfile
import unittest

import copy_trading as ct


def pos_payload(*rows):
    data = [{"symbol": s, "positionAmount": str(a), "entryPrice": str(e),
             "leverage": lev, "positionSide": side} for s, a, e, lev, side in rows]
    data.append({"symbol": "ZZZUSDT", "positionAmount": "0", "entryPrice": "0",
                 "leverage": 1, "positionSide": "BOTH"})
    return {"code": "000000", "data": data}


class FakeHttp:
    def __init__(self):
        self.positions = pos_payload()
        self.fail = False
        self.position_show = True

    def __call__(self, url, body=None, timeout=20):
        if self.fail:
            raise OSError("network down")
        if url.startswith(ct.DETAIL_URL):
            return {"data": {"nickname": "Leader", "positionShow": self.position_show}}
        if url.startswith(ct.POSITIONS_URL):
            return self.positions
        raise AssertionError(url)


class CopyTradingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.http = FakeHttp()
        self.opened, self.closed = [], []
        self.live = {}
        self.trading = True

        def open_cb(signal):
            self.opened.append(signal)
            self.live[signal["symbol"]] = {"positionAmt": "1" if signal["side"] == "LONG" else "-1",
                                           "markPrice": "1", "unRealizedProfit": "0"}
            return {"ok": True, "entry": 1.0, "qty": 1, "sl": 0.97,
                    "leverage": signal["leverage"], "client_order_id": f"copy_{len(self.opened)}"}

        def close_cb(item):
            self.closed.append(item["symbol"])
            self.live.pop(item["symbol"], None)
            return {"ok": True, "exit": 1.0}

        self.svc = ct.CopyTradingService(
            None, None, open_callback=open_cb, close_callback=close_cb,
            position_callback=lambda s: self.live.get(s),
            is_trading_enabled=lambda: self.trading, http_json=self.http,
            persistence_file=os.path.join(self.tmp, "c.json"))
        self.svc.toggle(True)

    def test_existing_positions_are_not_copied(self):
        self.http.positions = pos_payload(("ETHUSDT", 5, 2000, 20, "LONG"))
        self.assertTrue(self.svc.follow("123", True)["ok"])
        self.svc.poll_once()
        self.assertEqual(self.opened, [])

    def test_new_position_opens_with_capped_leverage_and_closes_after_two_polls(self):
        self.svc.follow("123", True)
        self.http.positions = pos_payload(("SOLUSDT", 10, 70, 25, "BOTH"))
        self.svc.poll_once()
        self.assertEqual(len(self.opened), 1)
        self.assertEqual(self.opened[0]["side"], "LONG")
        self.assertEqual(self.opened[0]["leverage"], 5)  # user max_leverage=5, not leader's 25x
        self.svc.poll_once()  # still open at leader -> no duplicate
        self.assertEqual(len(self.opened), 1)
        self.http.positions = pos_payload()
        self.svc.poll_once()
        self.assertEqual(self.closed, [])  # needs 2 confirmations
        self.svc.poll_once()
        self.assertEqual(self.closed, ["SOLUSDT"])

    def test_fetch_failure_never_closes(self):
        self.svc.follow("123", True)
        self.http.positions = pos_payload(("SOLUSDT", -10, 70, 3, "BOTH"))
        self.svc.poll_once()
        self.assertEqual(self.opened[0]["side"], "SHORT")
        self.http.fail = True
        for _ in range(5):
            self.svc.poll_once()
        self.assertEqual(self.closed, [])
        self.http.positions = {"code": "999", "data": None}
        self.http.fail = False
        for _ in range(5):
            self.svc.poll_once()
        self.assertEqual(self.closed, [])

    def test_disabled_or_paused_skips_and_does_not_retry_same_position(self):
        self.svc.follow("123", True)
        self.trading = False
        self.http.positions = pos_payload(("SOLUSDT", 10, 70, 3, "LONG"))
        self.svc.poll_once()
        self.trading = True
        self.svc.poll_once()
        self.assertEqual(self.opened, [])

    def test_reopen_after_close_is_copied_again(self):
        self.svc.follow("123", True)
        self.http.positions = pos_payload(("SOLUSDT", 10, 70, 3, "LONG"))
        self.svc.poll_once()
        self.http.positions = pos_payload()
        self.svc.poll_once(); self.svc.poll_once()
        self.http.positions = pos_payload(("SOLUSDT", 10, 71, 3, "LONG"))
        self.svc.poll_once()
        self.assertEqual(len(self.opened), 2)

    def test_sl_hit_on_binance_marks_closed(self):
        self.svc.follow("123", True)
        self.http.positions = pos_payload(("SOLUSDT", 10, 70, 3, "LONG"))
        self.svc.poll_once()
        self.live.pop("SOLUSDT")
        self.svc.poll_once()
        snap = self.svc.snapshot()
        self.assertEqual(snap["copies"], {})
        self.assertEqual(len(snap["closed"]), 1)
        self.assertEqual(len(self.opened), 1)  # leader still open -> not re-entered

    def test_max_copies_limit(self):
        self.svc.update_settings(2, 5, 3, 1)
        self.svc.follow("123", True)
        self.http.positions = pos_payload(("SOLUSDT", 10, 70, 3, "LONG"), ("ETHUSDT", 1, 2000, 3, "LONG"))
        self.svc.poll_once()
        self.assertEqual(len(self.opened), 1)

    def test_hidden_positions_cannot_be_followed(self):
        self.http.position_show = False
        self.assertFalse(self.svc.follow("123", True)["ok"])

    def test_closed_copy_gets_binance_net_pnl_and_stats(self):
        clock = [1_000_000.0]
        self.svc._now = lambda: clock[0]
        calls = []

        def pnl_cb(symbol, start_ms, end_ms):
            calls.append((symbol, start_ms, end_ms))
            return {"ok": True, "realized": 1.5, "fee": -0.1, "records": 3}

        self.svc.pnl_callback = pnl_cb
        self.svc.follow("123", True)
        self.http.positions = pos_payload(("SOLUSDT", 10, 70, 3, "LONG"))
        self.svc.poll_once()
        self.http.positions = pos_payload()
        self.svc.poll_once(); self.svc.poll_once()
        self.svc._settle_closed()
        self.assertEqual(calls, [])  # waits 15s for Binance to book income
        self.assertEqual(self.svc.snapshot()["stats"]["pending"], 1)
        clock[0] += 20
        self.svc._settle_closed()
        snap = self.svc.snapshot()
        self.assertAlmostEqual(snap["closed"][0]["net_pnl"], 1.4)
        stats = snap["stats"]
        self.assertEqual((stats["trades"], stats["wins"], stats["pending"]), (1, 1, 0))
        self.assertAlmostEqual(stats["today"], 1.4)
        self.assertAlmostEqual(stats["net"], 1.4)
        self.assertAlmostEqual(stats["by_leader"]["Leader"]["net"], 1.4)
        self.svc._settle_closed()
        self.assertEqual(len(calls), 1)  # settled once only

    def test_unfollow_stops_new_but_still_closes_open_copy_with_leader(self):
        self.svc.follow("123", True)
        self.http.positions = pos_payload(("SOLUSDT", 10, 70, 3, "LONG"))
        self.svc.poll_once()
        self.svc.follow("123", False)
        self.assertIn("123", self.svc.snapshot()["following"])
        self.http.positions = pos_payload(("SOLUSDT", 10, 70, 3, "LONG"), ("ETHUSDT", 1, 2000, 3, "LONG"))
        self.svc.poll_once()
        self.assertEqual(len(self.opened), 1)  # no new copy after unfollow
        self.http.positions = pos_payload(("ETHUSDT", 1, 2000, 3, "LONG"))
        self.svc.poll_once(); self.svc.poll_once()
        self.assertEqual(self.closed, ["SOLUSDT"])
        self.assertNotIn("123", self.svc.snapshot()["following"])  # removed once flat

    def test_unfollow_without_open_copies_removes_immediately(self):
        self.svc.follow("123", True)
        self.svc.follow("123", False)
        self.assertNotIn("123", self.svc.snapshot()["following"])

    def test_manual_close(self):
        self.svc.follow("123", True)
        self.http.positions = pos_payload(("SOLUSDT", 10, 70, 3, "LONG"))
        self.svc.poll_once()
        cid = next(iter(self.svc.snapshot()["copies"]))
        self.assertTrue(self.svc.manual_close(cid)["ok"])
        self.assertEqual(self.closed, ["SOLUSDT"])
        self.assertEqual(self.svc.snapshot()["closed"][-1]["close_reason"], "Đóng tay trên web")
        self.svc.poll_once()
        self.assertEqual(len(self.opened), 1)  # leader still open -> not re-entered

    def test_settings_validation(self):
        self.assertFalse(self.svc.update_settings(2, 50, 3, 3)["ok"])
        self.assertFalse(self.svc.update_settings(2, 5, 0, 3)["ok"])
        self.assertTrue(self.svc.update_settings(3, 3, 2, 2)["ok"])
        self.assertTrue(self.svc.update_settings(2, 15, 4, 3)["ok"])
        self.assertFalse(self.svc.update_settings(2, 51, 1, 3)["ok"])
        self.assertFalse(self.svc.update_settings(2, 20, 4, 3)["ok"])  # SL 4% > liq-safe 3.5%
        self.assertTrue(self.svc.update_settings(2, 20, 3.5, 3)["ok"])

    def _follow_many(self, n):
        for i in range(n):
            self.assertTrue(self.svc.follow(str(100 + i), True)["ok"])

    def test_poll_reports_pending_close_and_recheck_only_polls_that_leader(self):
        self._follow_many(3)
        calls = []
        real = self.http
        def spy(url, body=None, timeout=20):
            calls.append(url)
            return real(url, body, timeout)
        self.svc._http = spy
        # Only leader 101 opens a new position.
        self.http.positions = pos_payload()
        self.svc.poll_once()
        positions = {"100": pos_payload(), "101": pos_payload(("SOLUSDT", 10, 70, 5, "BOTH")),
                     "102": pos_payload()}
        self.svc._http = lambda url, body=None, timeout=20: (
            calls.append(url), positions[url.rsplit("=", 1)[1]])[1]
        res = self.svc.poll_once()
        self.assertEqual(res["leaders"], 3)
        self.assertEqual(len(self.opened), 1)
        positions["101"] = pos_payload()
        res = self.svc.poll_once()
        self.assertEqual(res["pending_close"], ["101"])
        self.assertEqual(self.closed, [])
        calls.clear()
        res = self.svc.poll_once(pids=res["pending_close"], reconcile=False)
        self.assertEqual(calls, [ct.POSITIONS_URL + "101"])
        self.assertEqual(self.closed, ["SOLUSDT"])
        self.assertEqual(res["pending_close"], [])

    def test_request_gap_is_rate_cap(self):
        self._follow_many(9)
        self.assertEqual(self.svc._request_gap(), 1.0 / ct.MAX_LEADER_RPS)

    def test_rate_limit_pauses_polling(self):
        import urllib.error
        self._follow_many(2)
        def limited(url, body=None, timeout=20):
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", None, None)
        self.svc._http = limited
        self.svc.poll_once()
        self.assertGreaterEqual(self.svc._request_gap(), ct.RATE_LIMIT_PAUSE - 1)

    def test_binance_json_rate_limit_slows_down_then_recovers(self):
        self._follow_many(2)
        limited = {"code": "90801003", "message": "Too many requests. Please use WebSocket for updates.",
                   "data": None, "success": False}
        clock = [1000.0]
        self.svc._now = lambda: clock[0]
        self.svc._http = lambda url, body=None, timeout=20: limited
        self.svc.poll_once()
        self.assertGreaterEqual(self.svc._request_gap(), ct.RATE_LIMIT_PAUSE)
        self.assertIn("giới hạn", self.svc.snapshot()["following"]["100"]["error"])
        clock[0] += ct.RATE_LIMIT_PAUSE + 1
        self.assertEqual(self.svc._request_gap(), 1.0 / ct.MAX_LEADER_RPS * ct.SCALE_UP)
        self.svc._http = self.http
        for _ in range(100):
            self.svc.poll_once()
        self.assertEqual(self.svc._request_gap(), 1.0 / ct.MAX_LEADER_RPS)
        self.assertEqual(self.svc.snapshot()["following"]["100"]["error"], "")

    def test_rate_limit_never_closes_open_copy(self):
        self.svc.follow("123", True)
        self.http.positions = pos_payload(("SOLUSDT", 10, 70, 5, "BOTH"))
        self.svc.poll_once()
        self.svc._http = lambda url, body=None, timeout=20: {"code": "90801003", "data": None}
        for _ in range(5):
            self.svc.poll_once()
        self.assertEqual(self.closed, [])

    def test_all_failures_back_off_then_recover(self):
        self._follow_many(2)
        self.http.fail = True
        self.svc.poll_once()
        self.assertEqual(self.svc._request_gap(), 1.0 / ct.MAX_LEADER_RPS * 2)
        for _ in range(10):
            self.svc.poll_once()
        self.assertEqual(self.svc._request_gap(), ct.MAX_BACKOFF)
        self.http.fail = False
        self.svc.poll_once()
        self.assertEqual(self.svc._request_gap(), 1.0 / ct.MAX_LEADER_RPS)

    # ---- priority scheduler ----
    def _sched(self, n, clock):
        self.svc._now = lambda: clock[0]
        self._follow_many(n)
        with self.svc._lock:
            for info in self.svc._data["following"].values():
                info["since"] = clock[0] - 2 * ct.NEW_LEADER_GRACE   # not "new"
                info["last_poll"] = clock[0]

    def _simulate(self, clock, seconds):
        counts = {}
        for _ in range(int(seconds * ct.MAX_LEADER_RPS)):
            clock[0] += 1.0 / ct.MAX_LEADER_RPS
            pid = self.svc._next_leader()
            counts[pid] = counts.get(pid, 0) + 1
            self.svc._poll_leaders([pid])
        return counts

    def test_active_leader_polled_about_five_times_more(self):
        clock = [10_000_000.0]
        self._sched(9, clock)
        with self.svc._lock:
            self.svc._data["following"]["100"]["activity"] = [clock[0] - 3600] * ct.ACTIVE_OPENS
        counts = self._simulate(clock, 900)
        self.assertEqual(sum(counts.values()), 900)          # budget unchanged: 1 req/s
        quiet = [counts[str(100 + i)] for i in range(1, 9)]
        self.assertTrue(all(q > 0 for q in quiet))             # nobody starves
        ratio = counts["100"] / (sum(quiet) / len(quiet))
        self.assertGreater(ratio, 4.0)
        self.assertLess(ratio, 6.0)
        preview = self.svc.schedule_preview()
        self.assertAlmostEqual(preview["100"], 13 / 5, places=1)
        self.assertAlmostEqual(preview["101"], 13.0, places=1)

    def test_new_open_counts_as_activity(self):
        clock = [10_000_000.0]
        self._sched(1, clock)
        self.svc._poll_leaders(["100"])
        self.http.positions = pos_payload(("SOLUSDT", 10, 70, 5, "BOTH"), ("ETHUSDT", 1, 2000, 5, "LONG"))
        self.svc._poll_leaders(["100"])
        self.assertEqual(len(self.svc.snapshot()["following"]["100"]["activity"]), 2)
        self.svc._poll_leaders(["100"])   # same positions again → no new activity
        self.assertEqual(len(self.svc.snapshot()["following"]["100"]["activity"]), 2)

    def test_leader_with_open_copy_gets_max_weight_and_close_recheck_first(self):
        clock = [10_000_000.0]
        self._sched(3, clock)
        positions = {"100": pos_payload(), "101": pos_payload(), "102": pos_payload()}
        self.svc._http = lambda url, body=None, timeout=20: positions[url.rsplit("=", 1)[1]]
        positions["102"] = pos_payload(("SOLUSDT", 10, 70, 5, "BOTH"))
        self.svc._poll_leaders(["102"])
        self.assertEqual(len(self.opened), 1)
        with self.svc._lock:
            self.assertEqual(self.svc._leader_weight_locked("102", self.svc._data["following"]["102"], clock[0]),
                             ct.WEIGHT_MAX)
        positions["102"] = pos_payload()
        self.svc._poll_leaders(["102"])           # seen missing once
        clock[0] += 0.5
        self.assertNotEqual(self.svc._next_leader(), "102")   # recheck waits CLOSE_RECHECK_DELAY
        clock[0] += ct.CLOSE_RECHECK_DELAY
        self.assertEqual(self.svc._next_leader(), "102")      # then jumps the queue
        self.svc._poll_leaders(["102"])
        self.assertEqual(self.closed, ["SOLUSDT"])

    def test_new_follow_starts_mid_priority(self):
        clock = [10_000_000.0]
        self.svc._now = lambda: clock[0]
        self._follow_many(1)
        with self.svc._lock:
            w = self.svc._leader_weight_locked("100", self.svc._data["following"]["100"], clock[0])
        self.assertEqual(w, ct.WEIGHT_NEW)


    def test_leverage_is_user_setting_not_leader(self):
        self.svc.update_settings(2, 15, 4, 3)
        self.svc.follow("123", True)
        self.http.positions = pos_payload(("SOLUSDT", 10, 70, 3, "BOTH"))  # leader 3x
        self.svc.poll_once()
        self.assertEqual(self.opened[0]["leverage"], 15)
        self.assertEqual(self.opened[0]["margin_usdt"], 2.0)

    def test_auto_exit_enabled_suppresses_confirmed_leader_close(self):
        self.assertTrue(self.svc.update_settings(2, 5, 3, 3, True)["ok"])
        self.svc.follow("123", True)
        self.http.positions = pos_payload(("SOLUSDT", 10, 70, 5, "BOTH"))
        self.svc.poll_once()
        self.http.positions = pos_payload()
        self.svc.poll_once(); self.svc.poll_once()
        self.assertEqual(self.closed, [])
        self.assertEqual(len(self.svc.snapshot()["copies"]), 1)
        self.assertTrue(any(e["kind"] == "leader_close_suppressed"
                            for e in self.svc.snapshot()["events"]))

    def test_suppression_still_reconciles_a_genuinely_flat_follower(self):
        self.svc.update_settings(2, 5, 3, 3, True)
        self.svc.close_source_callback = lambda item: {
            "source": "bot_sl", "reason": "Bot stop loss"
        }
        self.svc.follow("123", True)
        self.http.positions = pos_payload(("SOLUSDT", 10, 70, 5, "BOTH"))
        self.svc.poll_once()
        self.live.pop("SOLUSDT")
        self.svc.poll_once()
        closed = self.svc.snapshot()["closed"][-1]
        self.assertEqual(closed["close_source"], "bot_sl")
        self.assertEqual(closed["close_reason"], "Bot stop loss")

    def test_missing_auto_exit_setting_migrates_to_false(self):
        path = os.path.join(self.tmp, "legacy.json")
        with open(path, "w", encoding="utf-8") as handle:
            import json
            json.dump({"enabled": True, "leaders": []}, handle)
        svc = ct.CopyTradingService(None, None, persistence_file=path)
        self.assertFalse(svc.snapshot()["auto_exit_enabled"])


if __name__ == "__main__":
    unittest.main()
