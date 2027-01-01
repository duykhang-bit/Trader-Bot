"""bot.py wiring for the BAB sleeve: BAB symbols are outside the shared MAX_OPEN_POSITIONS."""
import unittest
from unittest.mock import patch


class CapExchange:
    def __init__(self, live):
        self.live = dict(live)          # symbol -> amt
        self.market_calls = []

    def _get(self, endpoint, params=None, signed=False, **kwargs):
        if endpoint == "/fapi/v2/positionRisk":
            sym = (params or {}).get("symbol")
            return [{"symbol": s, "positionAmt": str(a)} for s, a in self.live.items()
                    if sym is None or s == sym] or ([{"symbol": sym, "positionAmt": "0"}] if sym else [])
        if endpoint == "/fapi/v1/openOrders":
            return []
        raise AssertionError(endpoint)

    def place_market_order(self, symbol, side, qty, **kwargs):
        self.market_calls.append(symbol)
        return {"orderId": 1}


class BabCapTests(unittest.TestCase):
    def setUp(self):
        import bot
        self.bot = bot
        with bot.lock:
            self.saved = {k: bot.state.get(k) for k in ("_exchange", "running", "paused", "bab_symbols",
                                                         "open_positions", "_autopilot_service",
                                                         "_autopilot_v2_service")}
            bot.state.update(_exchange=None, running=True, paused=False)

    def tearDown(self):
        with self.bot.lock:
            self.bot.state.update(self.saved)

    def gate(self, ex, symbol):
        return self.bot._place_entry_order_safely(ex, symbol, "BUY", 1.0)

    def test_bab_symbols_do_not_block_other_producers(self):
        bot = self.bot
        bot.state["bab_symbols"] = {"B1USDT", "B2USDT"}
        ex = CapExchange({"B1USDT": 1, "B2USDT": -1, "V1USDT": 1})
        with patch.object(bot.config, "MAX_OPEN_POSITIONS", 2):
            self.assertTrue(self.gate(ex, "NEWUSDT"))          # only V1 counts: 1 < 2
            ex.live["V2USDT"] = 1
            self.assertFalse(self.gate(ex, "NEW2USDT"))        # V1+V2 = 2: full
        self.assertEqual(ex.market_calls, ["NEWUSDT"])

    def test_bab_entry_not_blocked_by_full_shared_cap(self):
        bot = self.bot
        bot.state["bab_symbols"] = {"B1USDT"}                  # registered before entry_fn
        ex = CapExchange({"V1USDT": 1, "V2USDT": 1})
        with patch.object(bot.config, "MAX_OPEN_POSITIONS", 2):
            self.assertTrue(self.gate(ex, "B1USDT"))
        self.assertEqual(ex.market_calls, ["B1USDT"])

    def test_bab_symbol_held_by_other_feature_still_refused(self):
        bot = self.bot
        bot.state["bab_symbols"] = {"B1USDT"}
        ex = CapExchange({"B1USDT": 1})
        self.assertFalse(self.gate(ex, "B1USDT"))

    def test_v2_submit_guard_is_independent_of_v1_and_bab(self):
        bot = self.bot

        class V2:
            enabled = False

            def entry_enabled(self):
                return self.enabled

        service = V2()
        bot.state["_autopilot_v2_service"] = service
        bot.state["_autopilot_service"] = object()
        bot.state["bab_symbols"] = {"B1USDT"}
        self.assertFalse(bot._autopilot_v2_entry_enabled())
        service.enabled = True
        self.assertTrue(bot._autopilot_v2_entry_enabled())
        bot.state["paused"] = True
        self.assertFalse(bot._autopilot_v2_entry_enabled())

    def test_n_capped_open_excludes_bab(self):
        bot = self.bot
        bot.state["bab_symbols"] = {"B1USDT"}
        bot.state["open_positions"] = [{"symbol": "B1USDT", "positionAmt": "1"},
                                       {"symbol": "V1USDT", "positionAmt": "1"}]
        self.assertEqual(bot._n_capped_open(), 1)


if __name__ == "__main__":
    unittest.main()
