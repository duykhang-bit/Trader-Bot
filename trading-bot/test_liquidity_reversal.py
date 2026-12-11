import unittest

import pandas as pd

from liquidity_reversal import confirm_liquidity_sweep


def candles(last):
    base = [{"open": 105, "high": 106, "low": 104, "close": 105,
             "volume": 100} for _ in range(21)]
    base.extend(last)
    return pd.DataFrame(base)


CLUSTER = {"cluster_low": 99, "cluster_high": 101}


class LiquiditySweepConfirmationTests(unittest.TestCase):
    def test_approaching_zone_is_not_an_entry(self):
        df = candles([{"open": 104, "high": 104.5, "low": 101.2,
                       "close": 102, "volume": 180}])
        result = confirm_liquidity_sweep(df, CLUSTER, "LONG")
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["reason"], "zone_not_swept_and_reclaimed")

    def test_long_requires_full_sweep_reclaim_wick_and_volume(self):
        df = candles([{"open": 100, "high": 103, "low": 98.5,
                       "close": 102, "volume": 180}])
        result = confirm_liquidity_sweep(df, CLUSTER, "LONG")
        self.assertTrue(result["confirmed"])
        self.assertGreaterEqual(result["wick_ratio"], 0.25)
        self.assertGreaterEqual(result["volume_ratio"], 1.10)

    def test_short_requires_full_sweep_and_reclaim(self):
        df = candles([{"open": 100.5, "high": 102, "low": 97.5,
                       "close": 98, "volume": 180}])
        result = confirm_liquidity_sweep(df, CLUSTER, "SHORT")
        self.assertTrue(result["confirmed"])

    def test_rejects_low_volume_sweep(self):
        df = candles([{"open": 100, "high": 103, "low": 98.5,
                       "close": 102, "volume": 90}])
        result = confirm_liquidity_sweep(df, CLUSTER, "LONG")
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["reason"], "weak_sweep_volume")

    def test_rejects_unclosed_or_insufficient_history(self):
        result = confirm_liquidity_sweep(pd.DataFrame(), CLUSTER, "LONG")
        self.assertFalse(result["confirmed"])


if __name__ == "__main__":
    unittest.main()
