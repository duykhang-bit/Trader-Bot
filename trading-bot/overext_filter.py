"""Lọc quá đà cho lệnh mới AutoPilot: không SHORT khi giá đã rơi sâu, không LONG khi giá đã bơm xa.

block_masks(h, l, c, kind, **p) -> (block_long, block_short): hai mảng bool cùng độ dài với c.
Nhân quả (nến i chỉ dùng dữ liệu <= i). Nến khởi động / dữ liệu chưa xác định không bao giờ chặn.
Cùng một module cho research (autopilot_v8_overext_research.py) và live, để backtest và live không lệch.

  ema_dist(n, k)    : long (c - EMA_n)/ATR > k, short (EMA_n - c)/ATR > k
  rsi(lo)           : long RSI14 > 100 - lo, short RSI14 < lo
  move(n, k)        : m = c/c[i-n] - 1; long m > k, short -m > k
  extreme(n, k)     : short (c - min(low, n))/ATR < k; long (max(high, n) - c)/ATR < k
  pullback(n, L, p) : chặn khi trong L nến gần nhất chưa nến nào chạm dải EMA_n +/- p*ATR
"""
from __future__ import annotations

import numpy as np
import strategy_lab as lab


def _atr(h, l, c):
    return np.maximum(lab.atr(h, l, c), 1e-12)


def extreme_distances(h, l, c, n):
    """Return causal close distances from rolling high/low in ATR units."""
    h, l, c = (np.asarray(x, float) for x in (h, l, c))
    a = _atr(h, l, c)
    return (lab.rolling_max(h, n) - c) / a, (c - lab.rolling_min(l, n)) / a


def block_masks(h, l, c, kind, **p):
    h, l, c = (np.asarray(x, float) for x in (h, l, c))
    if kind == "ema_dist":
        e, a = lab.ema(c, p["n"]), _atr(h, l, c)
        return (c - e) / a > p["k"], (e - c) / a > p["k"]
    if kind == "rsi":
        r = lab.rsi(c, 14)
        bl, bs = r > 100 - p["lo"], r < p["lo"]
        bl[:1] = bs[:1] = False  # nến đầu chưa có biến động: RSI chưa xác định
        return bl, bs
    if kind == "move":
        n, k = p["n"], p["k"]
        m = np.full(len(c), np.nan)
        m[n:] = c[n:] / c[:-n] - 1
        bl, bs = m > k, -m > k
        bl[:n] = bs[:n] = False
        return bl, bs
    if kind == "extreme":
        long_distance, short_distance = extreme_distances(h, l, c, p["n"])
        return long_distance < p["k"], short_distance < p["k"]
    if kind == "pullback":
        e, a, L = lab.ema(c, p["n"]), _atr(h, l, c), p["L"]
        touch_s, touch_l = h >= e - p["p"] * a, l <= e + p["p"] * a
        out = []
        for t in (touch_l, touch_s):
            cs = np.concatenate(([0], np.cumsum(t)))
            hits = np.zeros(len(c), int)
            hits[L - 1:] = cs[L:] - cs[:len(c) - L + 1]
            blk = hits == 0
            blk[:L - 1] = False
            out.append(blk)
        return out[0], out[1]
    raise ValueError(f"unknown overextension filter kind: {kind}")
