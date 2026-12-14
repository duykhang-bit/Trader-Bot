"""baseline_concentrated: only top-K active coins, weight N/K, no lookahead."""
import unittest

import numpy as np
import pandas as pd

from autoresearch import cli
from autoresearch.strategies import (CURRENT_BEST_UNIVERSE, STRATEGY_REGISTRY, _baseline_concentrated_targets,
                                     _baseline_targets, CURRENT_BEST_PARAMETERS)


def frames(n=600, seed=1):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="4h", tz="UTC")
    out = {}
    for k, s in enumerate(CURRENT_BEST_UNIVERSE):
        drift = 0.0005 + 0.0004 * k
        close = 100 * np.exp(np.cumsum(drift + rng.normal(0, 0.01, n)))
        out[s] = pd.DataFrame({"open": close, "high": close * 1.01, "low": close * 0.99,
                               "close": close, "volume": 1.0}, index=idx)
    return out


P = {**CURRENT_BEST_PARAMETERS, "top_k": 3, "rank_lookback": 42, "rebalance_bars": 6}


class ConcentratedTests(unittest.TestCase):
    def test_registered_and_round5_specs(self):
        self.assertIn("baseline_concentrated", STRATEGY_REGISTRY)
        rows = cli._hypotheses_for("round5")
        self.assertEqual([r["experiment_id"] for r in rows], ["EXP-301", "EXP-302", "EXP-303", "EXP-304"])

    def test_at_most_k_coins_each_weight_n_over_k_and_only_active(self):
        f = frames()
        t = _baseline_concentrated_targets(f, CURRENT_BEST_UNIVERSE, P)
        base = _baseline_targets(f, CURRENT_BEST_UNIVERSE, CURRENT_BEST_PARAMETERS)
        m = np.vstack([t[s]["target"].to_numpy() for s in CURRENT_BEST_UNIVERSE])
        b = np.vstack([base[s]["target"].to_numpy() for s in CURRENT_BEST_UNIVERSE])
        n = len(CURRENT_BEST_UNIVERSE)
        self.assertTrue(((m > 0).sum(axis=0) <= 3).all())
        self.assertTrue(np.allclose(m[m > 0], n / 3))
        self.assertTrue((m.sum(axis=0) <= n + 1e-9).all())
        self.assertFalse(((m > 0) & (b == 0)).any())          # never holds a coin the baseline is out of
        self.assertTrue((m > 0).any())

    def test_no_lookahead(self):
        f = frames()
        full = _baseline_concentrated_targets(f, CURRENT_BEST_UNIVERSE, P)
        cut = 450
        short = _baseline_concentrated_targets({s: d.iloc[:cut] for s, d in f.items()}, CURRENT_BEST_UNIVERSE, P)
        for s in CURRENT_BEST_UNIVERSE:
            np.testing.assert_array_equal(full[s]["target"].to_numpy()[:cut], short[s]["target"].to_numpy())


if __name__ == "__main__":
    unittest.main()
