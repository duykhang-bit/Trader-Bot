import unittest
from unittest.mock import patch


class _Telegram:
    def __init__(self):
        self.messages = []

    def send(self, message, **kwargs):
        self.messages.append(message)


class _Notifier:
    def __init__(self):
        self.telegram = _Telegram()


class _Exchange:
    def __init__(self):
        self.sl_calls = []
        self.tp_calls = []

    def set_leverage(self, symbol, leverage):
        return leverage

    def get_total_equity(self):
        return 100.0

    def place_stop_loss_order(self, symbol, side, qty, price):
        self.sl_calls.append((symbol, side, qty, price))
        return {"status": "NEW"}

    def place_take_profit_order(self, symbol, side, qty, price):
        self.tp_calls.append((symbol, side, qty, price))
        return {"status": "NEW"}


def _short_info():
    # SNXX case: planned SHORT entry 2.0507, planned SL 2.1293 (3.83%).
    return {
        "signal": "SHORT", "side": "SELL", "close_side": "BUY",
        "entry_price": 2.050685, "sl": 2.129273, "tp": 1.736329,
        "rr": 4.0, "score": 93.0, "ts": 0.0,
    }


class ArmedChaseGuardTests(unittest.TestCase):
    def setUp(self):
        import bot
        self.bot = bot

    def test_touch_near_entry_is_allowed(self):
        self.assertEqual(self.bot._armed_chase_reason(_short_info(), 2.055), "")

    def test_late_fill_deep_toward_sl_is_rejected(self):
        # Real late fill 2.099 = 62% of the entry→SL distance.
        self.assertTrue(self.bot._armed_chase_reason(_short_info(), 2.099))

    def test_long_falling_knife_is_rejected(self):
        info = {"signal": "LONG", "entry_price": 100.0, "sl": 96.0}
        self.assertEqual(self.bot._armed_chase_reason(info, 99.5), "")
        self.assertTrue(self.bot._armed_chase_reason(info, 97.5))


class ArmedWsExecuteTests(unittest.TestCase):
    """The WS path must read exchange/notifier from shared state (no NameError)."""

    def setUp(self):
        import bot
        self.bot = bot
        self.exchange = _Exchange()
        self.notifier = _Notifier()
        self.saved = {k: bot.state.get(k) for k in (
            "_exchange", "_notifier", "running", "paused",
            "armed_entries", "open_positions",
        )}
        with bot.lock:
            bot.state["_exchange"] = self.exchange
            bot.state["_notifier"] = self.notifier
            bot.state["running"] = True
            bot.state["paused"] = False
            bot.state["open_positions"] = []

    def tearDown(self):
        with self.bot.lock:
            for key, value in self.saved.items():
                self.bot.state[key] = value

    def _run(self, trigger_price):
        bot = self.bot
        info = _short_info()
        with bot.lock:
            bot.state["armed_entries"] = {"SNXXUSDT": dict(info)}
        placed = []
        with patch.object(bot, "_armed_is_expired", return_value=False), \
             patch.object(bot, "_revalidate_armed_setup", return_value=(True, "ok")), \
             patch.object(bot, "_recalculate_armed_risk", return_value=(2.13, 1.74, 4.0)), \
             patch.object(bot, "calc_qty", return_value=6.64), \
             patch.object(bot, "_cache_entry"), \
             patch.object(bot, "_append_trade"), \
             patch.object(bot.time, "sleep"), \
             patch.object(bot, "_place_entry_order_safely",
                          side_effect=lambda *a, **k: placed.append((a, k)) or {"orderId": 1}):
            bot._armed_execute("SNXXUSDT", info, trigger_price)
        return placed

    def test_ws_trigger_near_entry_places_market_and_sl(self):
        placed = self._run(2.052)
        self.assertEqual(len(placed), 1)
        self.assertEqual(self.exchange.sl_calls, [("SNXXUSDT", "BUY", 6.64, 2.13)])
        self.assertNotIn("SNXXUSDT", self.bot.state["armed_entries"])

    def test_ws_trigger_after_zone_broken_does_not_enter(self):
        placed = self._run(2.099)
        self.assertEqual(placed, [])
        self.assertEqual(self.exchange.sl_calls, [])
        self.assertNotIn("SNXXUSDT", self.bot.state["armed_entries"])


if __name__ == "__main__":
    unittest.main()
