#!/usr/bin/env python3
"""
Test full flow: gửi Telegram confirm → bấm nút → vào lệnh thật
"""
import sys, os
sys.path.insert(0, os.path.dirname(__file__))

try:
    import config
except ModuleNotFoundError:  # Unit-test checkout contains config.example.py only.
    config = None
from exchange import BinanceFutures
from indicators import calculate_atr
from notifier import Notifier
import pandas as pd

def klines_to_df(klines):
    df = pd.DataFrame(klines, columns=[
        "open_time","open","high","low","close","volume",
        "close_time","quote_volume","trades",
        "taker_buy_base","taker_buy_quote","ignore"
    ])
    for col in ["open","high","low","close","volume"]:
        df[col] = df[col].astype(float)
    return df

def main():
    ex = BinanceFutures(config.API_KEY, config.API_SECRET, config.USE_TESTNET)
    notifier = Notifier()

    # Lấy giá thật
    klines = ex.get_klines(config.SYMBOL, "15m", limit=50)
    df = klines_to_df(klines)
    price = df["close"].iloc[-1]
    atr   = calculate_atr(df["high"], df["low"], df["close"]).iloc[-1]
    balance = ex.get_account_balance()

    sl = round(price - atr * 1.5, 1)
    tp = round(price + atr * 3.0, 1)
    qty = 0.001  # min lot BTC

    print(f"Giá hiện tại: ${price:,.2f}")
    print(f"SL: ${sl:,.2f} | TP: ${tp:,.2f}")
    print("Đang gửi Telegram xin xác nhận...")

    # Gửi confirm lên Telegram
    confirmed = notifier.request_confirm(
        signal="LONG",
        symbol=config.SYMBOL,
        price=price,
        sl=sl,
        tp=tp,
        balance=balance,
        reason="Test full flow"
    )

    if not confirmed:
        print("❌ Không xác nhận — không vào lệnh.")
        return

    # Vào lệnh thật
    print(f"✅ Đã xác nhận! Đang vào lệnh LONG {qty} BTC...")
    ex.set_leverage(config.SYMBOL, config.LEVERAGE)
    ex.place_market_order(config.SYMBOL, "BUY", qty)
    ex.place_stop_loss_order(config.SYMBOL, "SELL", qty, sl)
    ex.place_take_profit_order(config.SYMBOL, "SELL", qty, tp)

    print(f"✅ LONG {qty} BTC @ ~${price:,.2f}")
    print(f"✅ SL: ${sl:,.2f} | TP: ${tp:,.2f}")

    # Gửi thông báo đã vào lệnh
    notifier.notify_signal("LONG", config.SYMBOL, price, sl, tp, balance, "Test flow OK")
    print("\nXem lệnh tại: https://demo.binance.com/en/futures/BTCUSDT")

class ExitPolicyFullFlowTests(__import__("unittest").TestCase):
    def test_normal_symbol_keeps_sl_tp_and_tp_only_keeps_only_final_tp(self):
        import tempfile
        import exit_controls
        from unittest import mock
        with tempfile.TemporaryDirectory() as directory:
            exit_controls.configure_store(os.path.join(directory, "exit.json"))
            ex = BinanceFutures.__new__(BinanceFutures)
            ex._tick_cache = {}
            ex._round_price = lambda price, symbol="", round_up=False: price
            ex._post = mock.Mock(side_effect=[{"algoId": 1}, {"algoId": 2}, {"algoId": 3}])
            ex._get = mock.Mock(side_effect=lambda path, params=None, signed=False: (
                [{"symbol": "ONLYUSDT", "positionAmt": "1"}]
                if path.endswith("positionRisk") else []
            ))
            ex._delete = mock.Mock()
            normal_sl = ex.place_stop_loss_order("NORMALUSDT", "SELL", 1, 90)
            normal_tp = ex.place_take_profit_order("NORMALUSDT", "SELL", 1, 110)
            self.assertEqual((normal_sl["algoId"], normal_tp["algoId"]), (1, 2))
            exit_controls.set_tp_only_exit("ONLYUSDT", True)
            skipped = ex.place_stop_loss_order("ONLYUSDT", "SELL", 1, 90)
            final_tp = ex.place_take_profit_order("ONLYUSDT", "SELL", 1, 110)
            self.assertTrue(skipped["skipped"])
            self.assertEqual(final_tp["algoId"], 3)
            self.assertEqual(ex._post.call_count, 3)


if __name__ == "__main__":
    main()
