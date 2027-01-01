"""Regression: a failed order-list read must not trigger duplicate SL/TP."""
import unittest

import auto_sltp


class FakeEx:
    def __init__(self, algo=None, algo_error=False, orders_error=False):
        self.algo = algo or []
        self.algo_error = algo_error
        self.orders_error = orders_error

    def _get(self, path, params=None, signed=False):
        if path == "/fapi/v2/positionRisk":
            return [{"symbol": "XAUUSDT", "positionAmt": "-0.015", "entryPrice": "3658", "markPrice": "3650"}]
        if path == "/fapi/v1/openOrders":
            if self.orders_error:
                raise RuntimeError("400 Bad Request")
            return []
        if path == "/fapi/v1/openAlgoOrders":
            if self.algo_error:
                raise RuntimeError("400 Bad Request")
            return self.algo
        raise AssertionError(path)


SL_TP = [{"symbol": "XAUUSDT", "orderType": "STOP_MARKET", "triggerPrice": "3895"},
         {"symbol": "XAUUSDT", "orderType": "TAKE_PROFIT_MARKET", "triggerPrice": "3567"}]


class AutoSltpDetectionTests(unittest.TestCase):
    def test_algo_read_failure_is_not_unprotected(self):
        self.assertEqual(auto_sltp.get_positions_without_sltp(FakeEx(algo_error=True)), [])

    def test_orders_read_failure_is_not_unprotected(self):
        self.assertEqual(auto_sltp.get_positions_without_sltp(FakeEx(orders_error=True)), [])

    def test_existing_sl_tp_detected(self):
        self.assertEqual(auto_sltp.get_positions_without_sltp(FakeEx(algo=SL_TP)), [])

    def test_really_missing_sl_tp_still_detected(self):
        res = auto_sltp.get_positions_without_sltp(FakeEx(algo=[]))
        self.assertEqual([p["symbol"] for p in res], ["XAUUSDT"])


if __name__ == "__main__":
    unittest.main()


class MissingLegOnlyTest(unittest.TestCase):
    def _run(self, place_sl, place_tp):
        import auto_sltp
        from unittest import mock
        calls = []
        ex = mock.Mock()
        ex.get_ticker_price.return_value = 100.0
        ex.place_stop_loss_order.side_effect = lambda *a: calls.append(("SL",) + a)
        ex.place_take_profit_order.side_effect = lambda *a: calls.append(("TP",) + a)
        sug = {"sl": 104.0, "tp": 92.0, "sl_pct": 4, "tp_pct": 8, "rr": 2, "method": "t", "details": "t"}
        with mock.patch.object(auto_sltp, "suggest_sltp", return_value=sug, create=True), \
             mock.patch.object(auto_sltp, "analyze_sltp", return_value=sug, create=True):
            try:
                auto_sltp.auto_set_sltp(ex, "APTUSDT", "SHORT", 100.0, 1.0, place_sl=place_sl, place_tp=place_tp)
            except Exception:
                pass
        return [c[0] for c in calls]

    def test_existing_sl_is_not_duplicated(self):
        legs = self._run(place_sl=False, place_tp=True)
        self.assertNotIn("SL", legs)

    def test_existing_tp_is_not_duplicated(self):
        legs = self._run(place_sl=True, place_tp=False)
        self.assertNotIn("TP", legs)


class AutoSltpRaceAndPolicyTests(unittest.TestCase):
    def setUp(self):
        import os
        import tempfile
        import exit_controls
        self.tmp = tempfile.TemporaryDirectory()
        exit_controls.configure_store(os.path.join(self.tmp.name, "exit.json"))

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _suggestion():
        return {"sl": 95.0, "tp": 110.0, "sl_pct": 5, "tp_pct": 10,
                "rr": 2, "method": "test", "details": "historical fixture"}

    def test_1000pepe_time_close_then_stale_snapshot_places_no_leg(self):
        from unittest import mock
        from exchange import BinanceFutures
        closer = BinanceFutures.__new__(BinanceFutures)
        closer._post = mock.Mock(return_value={"orderId": 65676617117})
        closer.place_market_order(
            "1000PEPEUSDT", "SELL", 1000, reduce_only=True,
            source="strategy_time_exit", reason="TIME_8H",
        )
        self.assertEqual(closer._post.call_args.args[1]["reduceOnly"], "true")
        import exit_controls
        owned = exit_controls._store.find("1000PEPEUSDT", order_id="65676617117")
        self.assertEqual((owned["source"], owned["reason"]),
                         ("strategy_time_exit", "TIME_8H"))

        exchange = mock.Mock()
        exchange.get_ticker_price.return_value = 1.0
        exchange._get.return_value = [{"symbol": "1000PEPEUSDT", "positionAmt": "0"}]
        with mock.patch.object(auto_sltp, "suggest_sltp", return_value=self._suggestion()):
            result = auto_sltp.auto_set_sltp(
                exchange, "1000PEPEUSDT", "LONG", 1.0, 1000,
                place_sl=False, place_tp=True,
            )
        self.assertTrue(result["stale_flat"])
        exchange.place_stop_loss_order.assert_not_called()
        exchange.place_take_profit_order.assert_not_called()

    def test_tp_only_reconciles_to_final_tp_without_sl(self):
        import exit_controls
        exit_controls.set_tp_only_exit("XUSDT", True)

        class Fake:
            def __init__(self):
                self.deleted = []
                self.sl = []
                self.tp = []
            def get_ticker_price(self, symbol): return 100.0
            def _get(self, path, params=None, signed=False):
                if path.endswith("positionRisk"):
                    return [{"symbol": "XUSDT", "positionAmt": "2"}]
                if path.endswith("openOrders"):
                    return [{"symbol": "XUSDT", "orderId": 3, "type": "STOP_MARKET",
                             "reduceOnly": True}]
                return []
            def _delete(self, endpoint, params): self.deleted.append((endpoint, params))
            def place_stop_loss_order(self, *args, **kwargs): self.sl.append((args, kwargs))
            def place_take_profit_order(self, *args, **kwargs):
                self.tp.append((args, kwargs)); return {"algoId": 4}

        exchange = Fake()
        from unittest import mock
        with mock.patch.object(auto_sltp, "suggest_sltp", return_value=self._suggestion()):
            result = auto_sltp.auto_set_sltp(exchange, "XUSDT", "LONG", 100, 2)
        self.assertTrue(result["ok"])
        self.assertEqual(exchange.sl, [])
        self.assertEqual(exchange.tp[0][0][2], 2.0)
        self.assertEqual(exchange.tp[0][1]["source"], "final_tp")
        self.assertEqual(exchange.deleted[0][1]["orderId"], 3)
