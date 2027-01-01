"""Unit tests for overext_filter.block_masks (synthetic arrays, no data files)."""
import unittest

import numpy as np

import overext_filter as of
import strategy_lab as lab


def trend(step, n=120):
    c = 100.0 * (1 + step) ** np.arange(n)
    return c * 1.005, c * 0.995, c


def walk(n=600, seed=7):
    rng = np.random.default_rng(seed)
    c = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.02, n)))
    return c * (1 + np.abs(rng.normal(0, 0.01, n))), c * (1 - np.abs(rng.normal(0, 0.01, n))), c


CASES = [{"kind": "ema_dist", "n": 20, "k": 2.0}, {"kind": "rsi", "lo": 30}, {"kind": "extreme", "n": 6, "k": 0.5}]


class BlockMasksTest(unittest.TestCase):
    def test_decline_blocks_short_rise_blocks_long(self):
        for cfg in CASES:
            with self.subTest(cfg=cfg):
                bl, bs = of.block_masks(*trend(-0.02), **cfg)
                self.assertTrue(bs[-1])
                self.assertFalse(bl[-1])
                bl, bs = of.block_masks(*trend(0.02), **cfg)
                self.assertTrue(bl[-1])
                self.assertFalse(bs[-1])

    def test_flat_noise_blocks_nothing(self):
        rng = np.random.default_rng(1)
        c = 100 + rng.normal(0, 0.3, 400)
        bl, bs = of.block_masks(c + 0.5, c - 0.5, c, "ema_dist", n=20, k=2.0)
        self.assertFalse(bl.any())
        self.assertFalse(bs.any())

    def test_move_after_drop_and_warmup(self):
        c = np.concatenate([np.full(20, 100.0), np.linspace(100, 90, 7)[1:], np.full(10, 90.0)])
        bl, bs = of.block_masks(c * 1.001, c * 0.999, c, "move", n=6, k=0.05)
        self.assertTrue(bs[25])
        self.assertFalse(bs[:20].any())
        self.assertFalse(bl.any())
        bl, bs = of.block_masks(*trend(-0.03, 30), kind="move", n=6, k=0.05)
        self.assertFalse(bs[:6].any() or bl[:6].any())
        self.assertTrue(bs[6])

    def test_rsi_first_bar_never_blocks(self):
        bl, bs = of.block_masks(*trend(-0.02), kind="rsi", lo=30)
        self.assertFalse(bl[0] or bs[0])

    def test_pullback(self):
        c = np.concatenate([np.full(40, 100.0), 100.0 * 0.98 ** np.arange(1, 61)])
        h, l = c * 1.005, c * 0.995
        bl, bs = of.block_masks(h, l, c, "pullback", n=20, L=3, p=0.5)
        e, a = lab.ema(c, 20), np.maximum(lab.atr(h, l, c), 1e-12)
        touch = h >= e - 0.5 * a
        self.assertFalse(bs[:2].any())
        for i in range(2, len(c)):
            self.assertEqual(bool(bs[i]), not touch[i - 2: i + 1].any(), i)
        self.assertFalse(bs[40])
        self.assertTrue(bs[-1])
        self.assertFalse(bl.any())

    def test_mirror_symmetry(self):
        h, l, c = walk()
        K = 2 * h.max()
        for cfg in CASES + [{"kind": "pullback", "n": 20, "L": 3, "p": 0.5}]:
            with self.subTest(cfg=cfg):
                bl, bs = of.block_masks(h, l, c, **cfg)
                ml, ms = of.block_masks(K - l, K - h, K - c, **cfg)
                self.assertTrue(bl.any() and bs.any())
                np.testing.assert_array_equal(bl, ms)
                np.testing.assert_array_equal(bs, ml)

    def test_extreme_distances_match_extreme_masks(self):
        h, l, c = trend(-0.02)
        long_distance, short_distance = of.extreme_distances(h, l, c, 6)
        block_long, block_short = of.block_masks(h, l, c, "extreme", n=6, k=0.5)
        np.testing.assert_array_equal(block_long, long_distance < 0.5)
        np.testing.assert_array_equal(block_short, short_distance < 0.5)

    def test_unknown_kind_raises(self):
        h, l, c = trend(0.01)
        with self.assertRaises(ValueError):
            of.block_masks(h, l, c, "nope")


if __name__ == "__main__":
    unittest.main()
