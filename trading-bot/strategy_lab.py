#!/usr/bin/env python3
"""Strategy Lab: walk-forward backtest of candidate auto-trading strategies.

Data   : Binance USDT-M futures klines from data.binance.vision (public archive).
Costs  : taker fee 0.05% + slippage 0.02% per side (0.14% round trip).
Method : parameters are chosen on the TRAIN window only, then the chosen
         parameters are evaluated once on the untouched TEST window.
Output : reports/strategy_lab.json (read by the /pro dashboard).

Run    : py strategy_lab.py            (downloads + caches data in data/klines)
         py strategy_lab.py --offline  (use cached data only)

Funding payments ARE modeled (data.binance.vision fundingRate archive):
longs pay positive funding, shorts receive it. Research only, not a promise.
"""
from __future__ import annotations

import argparse
import io
import itertools
import json
import sys
import time
import warnings
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data" / "klines"
REPORT_PATH = ROOT / "reports" / "strategy_lab.json"

SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
           "DOGEUSDT", "LINKUSDT", "AVAXUSDT", "ADAUSDT", "LTCUSDT")
INTERVAL = "1h"
FIRST_MONTH = (2023, 1)
LAST_MONTH = (2026, 11)
SPLIT = datetime(2025, 7, 1, tzinfo=timezone.utc)   # train < SPLIT <= test
COST_PER_SIDE = 0.0005 + 0.0002
CARRY_CAPITAL_PER_NOTIONAL = 1.5   # $1 spot + ~$0.5 perp margin per $1 hedged
BARS_PER_YEAR = {"1h": 24 * 365, "4h": 6 * 365, "1d": 365}


# ───────────────────────────── data ─────────────────────────────
def _months():
    y, m = FIRST_MONTH
    while (y, m) <= LAST_MONTH:
        yield y, m
        m += 1
        if m == 13:
            y, m = y + 1, 1


def _http_get(url: str) -> bytes | None:
    import requests
    try:
        r = requests.get(url, timeout=30)
    except requests.exceptions.SSLError:
        # Corporate proxies re-sign TLS. This is read-only public market data,
        # so fall back to an unverified fetch and say so.
        warnings.filterwarnings("ignore")
        print("  [warn] TLS verify failed (proxy?) -> unverified fetch for public data", flush=True)
        r = requests.get(url, timeout=30, verify=False)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.content


def load_symbol(sym: str, offline: bool) -> np.ndarray:
    """Return array [open_time_ms, open, high, low, close, volume] (1h)."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cache = DATA_DIR / f"{sym}-{INTERVAL}.npy"
    if cache.exists():
        arr = np.load(cache)
        if offline or arr[-1, 0] >= datetime(*LAST_MONTH, 28, tzinfo=timezone.utc).timestamp() * 1000:
            return arr
    if offline:
        raise SystemExit(f"No cached data for {sym}; run without --offline")
    rows = []
    for y, m in _months():
        url = (f"https://data.binance.vision/data/futures/um/monthly/klines/"
               f"{sym}/{INTERVAL}/{sym}-{INTERVAL}-{y}-{m:02d}.zip")
        blob = _http_get(url)
        if blob is None:
            continue
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            text = z.read(z.namelist()[0]).decode()
        for line in text.splitlines():
            if not line or not line[0].isdigit():
                continue  # header row in newer files
            p = line.split(",")
            rows.append([float(p[0]), float(p[1]), float(p[2]), float(p[3]), float(p[4]), float(p[5])])
    arr = np.array(rows, dtype=float)
    arr = arr[np.argsort(arr[:, 0])]
    _, idx = np.unique(arr[:, 0], return_index=True)
    arr = arr[idx]
    np.save(cache, arr)
    return arr


def load_funding(sym: str, offline: bool) -> np.ndarray:
    """Return array [funding_time_ms, rate] from the monthly archive."""
    cache = DATA_DIR / f"{sym}-funding.npy"
    if cache.exists():
        arr = np.load(cache)
        if offline or len(arr) and arr[-1, 0] >= datetime(*LAST_MONTH, 28, tzinfo=timezone.utc).timestamp() * 1000:
            return arr
    if offline:
        return np.zeros((0, 2))
    rows = []
    for y, m in _months():
        url = (f"https://data.binance.vision/data/futures/um/monthly/fundingRate/"
               f"{sym}/{sym}-fundingRate-{y}-{m:02d}.zip")
        blob = _http_get(url)
        if blob is None:
            continue
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            text = z.read(z.namelist()[0]).decode()
        for line in text.splitlines():
            if not line or not line[0].isdigit():
                continue
            p = line.split(",")
            rows.append([float(p[0]), float(p[-1])])
    arr = np.array(rows, dtype=float) if rows else np.zeros((0, 2))
    np.save(cache, arr)
    return arr


def attach_funding(k: np.ndarray, f: np.ndarray) -> np.ndarray:
    """Add column 6 = funding rate settled during each 1h bar (0 otherwise)."""
    col = np.zeros(len(k))
    if len(f):
        hour = (f[:, 0] // 3_600_000) * 3_600_000
        idx = np.searchsorted(k[:, 0], hour)
        ok = (idx < len(k)) & (k[np.minimum(idx, len(k) - 1), 0] == hour)
        np.add.at(col, idx[ok], f[ok, 1])
    return np.column_stack([k[:, :6], col])


def resample(a: np.ndarray, n: int) -> np.ndarray:
    k = len(a) // n * n
    z = a[:k].reshape(-1, n, a.shape[1])
    cols = [z[:, 0, 0], z[:, 0, 1], z[:, :, 2].max(1),
            z[:, :, 3].min(1), z[:, -1, 4], z[:, :, 5].sum(1)]
    if a.shape[1] > 6:
        cols.append(z[:, :, 6].sum(1))
    return np.column_stack(cols)


# ─────────────────────────── indicators ───────────────────────────
def ema(x, n):
    out = np.empty_like(x)
    a = 2 / (n + 1)
    out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def sma(x, n):
    c = np.cumsum(np.insert(x, 0, 0.0))
    out = np.full_like(x, np.nan)
    out[n - 1:] = (c[n:] - c[:-n]) / n
    return out


def rsi(c, n):
    d = np.diff(c, prepend=c[0])
    up = ema(np.maximum(d, 0), 2 * n - 1)
    dn = ema(np.maximum(-d, 0), 2 * n - 1)
    return 100 - 100 / (1 + up / np.maximum(dn, 1e-12))


def atr(h, l, c, n=14):
    pc = np.roll(c, 1)
    pc[0] = c[0]
    tr = np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))
    return ema(tr, 2 * n - 1)


def rolling_max(x, n):
    from numpy.lib.stride_tricks import sliding_window_view
    out = np.full_like(x, np.nan)
    out[n - 1:] = sliding_window_view(x, n).max(1)
    return out


def rolling_min(x, n):
    from numpy.lib.stride_tricks import sliding_window_view
    out = np.full_like(x, np.nan)
    out[n - 1:] = sliding_window_view(x, n).min(1)
    return out


def adx(h, l, c, n=14):
    up = np.diff(h, prepend=h[0])
    dn = -np.diff(l, prepend=l[0])
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    ndm = np.where((dn > up) & (dn > 0), dn, 0.0)
    a = atr(h, l, c, n)
    pdi = 100 * ema(pdm, 2 * n - 1) / np.maximum(a, 1e-12)
    ndi = 100 * ema(ndm, 2 * n - 1) / np.maximum(a, 1e-12)
    dx = 100 * abs(pdi - ndi) / np.maximum(pdi + ndi, 1e-12)
    return ema(dx, 2 * n - 1)


# ─────────────────────────── strategies ───────────────────────────
# Each returns a position array (-1/0/+1) where pos[i] is held from the
# close of bar i to the close of bar i+1 (decision uses data <= bar i).

def strat_donchian(b, entry=55, exit_=20, atr_mult=3.0, long_only=False):
    """Turtle-style breakout with ATR trailing stop and EMA200 regime filter."""
    h, l, c = b[:, 2], b[:, 3], b[:, 4]
    hi, lo = rolling_max(h, entry), rolling_min(l, entry)
    xhi, xlo = rolling_max(h, exit_), rolling_min(l, exit_)
    a, reg = atr(h, l, c), ema(c, 200)
    pos = np.zeros(len(c))
    p, stop = 0, 0.0
    for i in range(entry + 1, len(c)):
        if p == 1:
            stop = max(stop, c[i] - atr_mult * a[i])
            if c[i] < stop or c[i] < xlo[i - 1]:
                p = 0
        elif p == -1:
            stop = min(stop, c[i] + atr_mult * a[i])
            if c[i] > stop or c[i] > xhi[i - 1]:
                p = 0
        if p == 0:
            if c[i] > hi[i - 1] and c[i] > reg[i]:
                p, stop = 1, c[i] - atr_mult * a[i]
            elif not long_only and c[i] < lo[i - 1] and c[i] < reg[i]:
                p, stop = -1, c[i] + atr_mult * a[i]
        pos[i] = p
    return pos


def strat_ema_adx(b, fast=20, slow=100, adx_min=20, long_only=False):
    """EMA trend with ADX strength filter."""
    h, l, c = b[:, 2], b[:, 3], b[:, 4]
    f, s, x = ema(c, fast), ema(c, slow), adx(h, l, c)
    trend = np.where(f > s, 1, -1)
    pos = np.where(x > adx_min, trend, 0).astype(float)
    if long_only:
        pos = np.maximum(pos, 0)
    pos[:slow] = 0
    return pos


def strat_supertrend(b, n=10, mult=3.0, long_only=False):
    h, l, c = b[:, 2], b[:, 3], b[:, 4]
    a = atr(h, l, c, n)
    mid = (h + l) / 2
    up, dn = mid - mult * a, mid + mult * a
    fu, fd = up.copy(), dn.copy()
    d = np.ones(len(c))
    for i in range(1, len(c)):
        fu[i] = max(up[i], fu[i - 1]) if c[i - 1] > fu[i - 1] else up[i]
        fd[i] = min(dn[i], fd[i - 1]) if c[i - 1] < fd[i - 1] else dn[i]
        if c[i] > fd[i - 1]:
            d[i] = 1
        elif c[i] < fu[i - 1]:
            d[i] = -1
        else:
            d[i] = d[i - 1]
    pos = np.maximum(d, 0) if long_only else d
    pos[:50] = 0
    return pos


def strat_rsi2(b, entry=10, exit_sma=5, regime=200, stop_atr=3.0, max_bars=48):
    """Connors RSI(2) pullback: buy dips only inside an uptrend (high win rate)."""
    h, l, c = b[:, 2], b[:, 3], b[:, 4]
    r, s, reg, a = rsi(c, 2), sma(c, exit_sma), sma(c, regime), atr(h, l, c)
    pos = np.zeros(len(c))
    p, stop, held = 0, 0.0, 0
    for i in range(regime, len(c)):
        if p == 1:
            held += 1
            if c[i] > s[i] or c[i] < stop or held >= max_bars:
                p = 0
        if p == 0 and c[i] > reg[i] and r[i] < entry:
            p, stop, held = 1, c[i] - stop_atr * a[i], 0
        pos[i] = p
    return pos


def strat_rsi2_rr(b, entry=10, regime=200, stop_atr=1.5, rr=1.5, max_bars=48, slope_bars=24):
    """RSI(2) pullback with a fixed reward:risk exit so winners >= losers.

    Fix for "lệnh thua to hơn lệnh thắng": stop = stop_atr*ATR, target =
    rr * stop distance, and only buy when the 200-bar SMA is itself rising.
    """
    h, l, c = b[:, 2], b[:, 3], b[:, 4]
    r, reg, a = rsi(c, 2), sma(c, regime), atr(h, l, c)
    pos = np.zeros(len(c))
    p, stop, tgt, held = 0, 0.0, 0.0, 0
    for i in range(regime + slope_bars, len(c)):
        if p == 1:
            held += 1
            if c[i] <= stop or c[i] >= tgt or held >= max_bars:
                p = 0
        rising = reg[i] > reg[i - slope_bars]
        if p == 0 and rising and c[i] > reg[i] and r[i] < entry:
            d = stop_atr * a[i]
            p, stop, tgt, held = 1, c[i] - d, c[i] + rr * d, 0
        pos[i] = p
    return pos


def strat_bb_revert(b, n=20, k=2.5, regime=200, stop_atr=3.0, max_bars=48):
    """Bollinger band fade in the direction of the long-term trend."""
    h, l, c = b[:, 2], b[:, 3], b[:, 4]
    m = sma(c, n)
    sd = np.full_like(c, np.nan)
    from numpy.lib.stride_tricks import sliding_window_view
    sd[n - 1:] = sliding_window_view(c, n).std(1)
    reg, a = sma(c, regime), atr(h, l, c)
    pos = np.zeros(len(c))
    p, stop, held = 0, 0.0, 0
    for i in range(regime, len(c)):
        if p != 0:
            held += 1
            back = c[i] >= m[i] if p == 1 else c[i] <= m[i]
            stopped = c[i] < stop if p == 1 else c[i] > stop
            if back or stopped or held >= max_bars:
                p = 0
        if p == 0:
            if c[i] > reg[i] and c[i] < m[i] - k * sd[i]:
                p, stop, held = 1, c[i] - stop_atr * a[i], 0
            elif c[i] < reg[i] and c[i] > m[i] + k * sd[i]:
                p, stop, held = -1, c[i] + stop_atr * a[i], 0
        pos[i] = p
    return pos


def strat_tsmom(b, lookback=30, long_only=False):
    """Daily time-series momentum: sign of the trailing N-day return."""
    c = b[:, 4]
    r = np.zeros(len(c))
    r[lookback:] = c[lookback:] / c[:-lookback] - 1
    pos = np.sign(r)
    if long_only:
        pos = np.maximum(pos, 0)
    pos[:lookback] = 0
    return pos


def strat_ma_filter(b, n=200, long_only=True):
    """Paul Tudor Jones' rule: be long only above the N-day moving average."""
    c = b[:, 4]
    m = sma(c, n)
    pos = np.where(c > m, 1.0, 0.0 if long_only else -1.0)
    pos[:n] = 0
    return pos


def strat_trend_ensemble(b, lookbacks=(20, 60, 120), vol_target=0.6, long_only=True):
    """CTA-style: average of several momentum signals, sized to a volatility target."""
    c = b[:, 4]
    ret = np.zeros(len(c))
    ret[1:] = c[1:] / c[:-1] - 1
    sig = np.zeros(len(c))
    for n in lookbacks:
        s = np.zeros(len(c))
        s[n:] = np.sign(c[n:] / c[:-n] - 1)
        sig += s / len(lookbacks)
    if long_only:
        sig = np.maximum(sig, 0)
    vol = np.full(len(c), np.nan)
    from numpy.lib.stride_tricks import sliding_window_view
    vol[29:] = sliding_window_view(ret, 30).std(1) * np.sqrt(365)
    size = np.clip(vol_target / np.maximum(vol, 1e-9), 0, 1.0)
    pos = np.round(sig * size * 4) / 4        # quarter steps limit churn
    pos[:max(lookbacks)] = 0
    return np.nan_to_num(pos)


def strat_ema_adx_btc(b, btc=None, fast=10, slow=100, adx_min=20, btc_ma=50):
    """EMA+ADX long-only, but alts may only be long while BTC is above its MA."""
    pos = strat_ema_adx(b, fast=fast, slow=slow, adx_min=adx_min, long_only=True)
    if btc is not None:
        bc = btc[:, 4]
        ok = bc > ema(bc, btc_ma)
        n = min(len(pos), len(ok))
        pos[-n:] = pos[-n:] * ok[-n:]
    return pos


STRATEGIES = {
    "donchian_4h": dict(
        label="Donchian Breakout + ATR trail (4h)", tf="4h", fn=strat_donchian, kind="trend",
        grid=dict(entry=[20, 40, 55], exit_=[10, 20], atr_mult=[2.5, 3.5], long_only=[False, True])),
    "ema_adx_4h": dict(
        label="EMA trend + ADX filter (4h)", tf="4h", fn=strat_ema_adx, kind="trend",
        grid=dict(fast=[10, 20, 50], slow=[100, 200], adx_min=[15, 20, 25], long_only=[False, True])),
    "supertrend_4h": dict(
        label="Supertrend (4h)", tf="4h", fn=strat_supertrend, kind="trend",
        grid=dict(n=[10, 14], mult=[2.0, 3.0, 4.0], long_only=[False, True])),
    "tsmom_1d": dict(
        label="Time-series Momentum (1d)", tf="1d", fn=strat_tsmom, kind="trend",
        grid=dict(lookback=[10, 20, 30, 60, 90], long_only=[False, True])),
    "ma_filter_1d": dict(
        label="Long trên MA ngày (Paul Tudor Jones)", tf="1d", fn=strat_ma_filter, kind="trend",
        grid=dict(n=[50, 100, 200], long_only=[True])),
    "trend_ensemble_1d": dict(
        label="Trend ensemble + vol target (kiểu quỹ CTA)", tf="1d", fn=strat_trend_ensemble, kind="trend",
        grid=dict(lookbacks=[(10, 30, 90), (20, 60, 120)], vol_target=[0.4, 0.8], long_only=[True, False])),
    "ema_adx_btc_4h": dict(
        label="EMA+ADX + bộ lọc BTC (4h)", tf="4h", fn=strat_ema_adx_btc, kind="trend", needs_btc=True,
        grid=dict(fast=[10, 20], slow=[100], adx_min=[20], btc_ma=[50, 200])),
    "rsi2_1h": dict(
        label="RSI(2) pullback in uptrend (1h)", tf="1h", fn=strat_rsi2, kind="mean_reversion",
        grid=dict(entry=[5, 10], exit_sma=[5, 10], regime=[200], stop_atr=[3.0, 5.0], max_bars=[24, 48])),
    "rsi2_rr_1h": dict(
        label="RSI(2) pullback + fixed R:R exit (1h)", tf="1h", fn=strat_rsi2_rr, kind="mean_reversion",
        grid=dict(entry=[5, 10], regime=[200], stop_atr=[1.5, 2.5], rr=[1.0, 1.5, 2.0], max_bars=[48])),
    "bb_revert_1h": dict(
        label="Bollinger fade with trend filter (1h)", tf="1h", fn=strat_bb_revert, kind="mean_reversion",
        grid=dict(n=[20], k=[2.0, 2.5, 3.0], regime=[200, 400], stop_atr=[3.0, 5.0], max_bars=[24, 48])),
}


# ─────────────────────────── evaluation ───────────────────────────
def simulate(b, pos):
    """Bar returns net of costs, plus per-trade returns."""
    c = b[:, 4]
    ret = np.zeros(len(c))
    ret[1:] = c[1:] / c[:-1] - 1
    held = np.zeros(len(c))
    held[1:] = pos[:-1]
    turnover = np.abs(np.diff(pos, prepend=0))
    bar = held * ret - np.roll(turnover, 1) * COST_PER_SIDE
    if b.shape[1] > 6:
        bar -= held * b[:, 6]          # long pays +funding, short receives it
    bar[0] = 0
    # trades: maximal runs of constant non-zero position
    trades, cur, start = [], 1.0, None
    for i in range(len(pos)):
        p_prev = pos[i - 1] if i else 0
        if start is not None:
            cur *= 1 + p_prev * ret[i]
        if pos[i] != p_prev:
            if start is not None:
                trades.append((int(b[i, 0]), cur * (1 - COST_PER_SIDE) ** 2 - 1))
                start = None
            if pos[i] != 0:
                start, cur = i, 1.0
    return bar, trades


def metrics(bar, trades, tf):
    eq = np.cumprod(1 + bar)
    years = len(bar) / BARS_PER_YEAR[tf]
    tr = np.array([t[1] for t in trades]) if trades else np.zeros(0)
    gains, losses = tr[tr > 0].sum(), -tr[tr < 0].sum()
    sd = bar.std()
    return dict(
        total_return_pct=round((eq[-1] - 1) * 100, 2),
        cagr_pct=round((eq[-1] ** (1 / years) - 1) * 100, 2) if years > 0 and eq[-1] > 0 else -100.0,
        max_drawdown_pct=round(float((1 - eq / np.maximum.accumulate(eq)).max()) * 100, 2),
        sharpe=round(float(bar.mean() / sd * np.sqrt(BARS_PER_YEAR[tf])), 2) if sd > 0 else 0.0,
        trades=int(len(tr)),
        win_rate_pct=round(float((tr > 0).mean()) * 100, 2) if len(tr) else 0.0,
        profit_factor=round(float(gains / losses), 2) if losses > 0 else (99.0 if gains > 0 else 0.0),
        avg_trade_pct=round(float(tr.mean()) * 100, 3) if len(tr) else 0.0,
        avg_win_pct=round(float(tr[tr > 0].mean()) * 100, 3) if (tr > 0).any() else 0.0,
        avg_loss_pct=round(float(tr[tr < 0].mean()) * 100, 3) if (tr < 0).any() else 0.0,
    )


def portfolio(per_symbol_bars, per_symbol_trades, tf):
    """Equal capital per symbol, rebalanced every bar (1x leverage overall)."""
    n = min(len(x) for x in per_symbol_bars)
    stack = np.vstack([x[-n:] for x in per_symbol_bars])
    bar = stack.mean(0)
    trades = sorted(itertools.chain.from_iterable(per_symbol_trades))
    m = metrics(bar, trades, tf)
    eq = np.cumprod(1 + bar)
    return m, eq


def split_bars(b):
    cut = SPLIT.timestamp() * 1000
    k = int(np.searchsorted(b[:, 0], cut))
    return k


def run_strategy(key, spec, data):
    tf = spec["tf"]
    frames = {}
    for sym, raw in data.items():
        frames[sym] = raw if tf == "1h" else resample(raw, 4 if tf == "4h" else 24)
    names = list(spec["grid"])
    extra = {"btc": frames["BTCUSDT"]} if spec.get("needs_btc") else {}
    best = None
    for combo in itertools.product(*spec["grid"].values()):
        params = dict(zip(names, combo))
        tr_bars, tr_trades = [], []
        for sym, b in frames.items():
            k = split_bars(b)
            pos = spec["fn"](b, **params, **extra)
            bar, trades = simulate(b[:k], pos[:k])
            tr_bars.append(bar)
            tr_trades.append(trades)
        m, _ = portfolio(tr_bars, tr_trades, tf)
        score = m["sharpe"] if m["trades"] >= 30 else -9
        if best is None or score > best[0]:
            best = (score, params, m)
    _, params, train_m = best

    te_bars, te_trades, per_sym = [], [], {}
    for sym, b in frames.items():
        k = split_bars(b)
        pos = spec["fn"](b, **params, **extra)   # indicators warm up on train data
        bar, trades = simulate(b[k - 1:], pos[k - 1:])
        te_bars.append(bar)
        te_trades.append(trades)
        per_sym[sym] = metrics(bar, trades, tf)
    test_m, eq = portfolio(te_bars, te_trades, tf)
    ts = frames[next(iter(frames))][:, 0]
    k = split_bars(frames[next(iter(frames))])
    times = ts[k - 1:][-len(eq):]
    step = max(1, len(eq) // 200)
    curve = [{"t": datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%d"),
              "equity": round(float(e) * 100, 2)} for t, e in zip(times[::step], eq[::step])]
    return dict(
        key=key, label=spec["label"], timeframe=tf, kind=spec["kind"],
        params={k2: (list(v) if isinstance(v, tuple) else v) for k2, v in params.items()},
        train=train_m, test=test_m, per_symbol_test=per_sym,
        symbols_profitable_test=sum(1 for v in per_sym.values() if v["total_return_pct"] > 0),
        equity_curve_test=curve,
    )


def _daily(data):
    return {s: resample(b, 24) for s, b in data.items()}


def xsec_positions(D, lookback, top, long_short):
    """Weekly rank by trailing return; long the top N (and short the bottom N)."""
    syms = list(D)
    n = min(len(D[s]) for s in syms)
    C = np.vstack([D[s][-n:, 4] for s in syms])
    P = np.zeros_like(C)
    w = None
    for i in range(lookback, n):
        if w is None or i % 7 == 0:
            r = C[:, i] / C[:, i - lookback] - 1
            order = np.argsort(r)
            w = np.zeros(len(syms))
            w[order[-top:]] = 1.0
            if long_short:
                w[order[:top]] = -1.0
        P[:, i] = w
    return syms, n, P


def run_xsec(data):
    """Cross-sectional momentum (Liu & Tsyvinski style) on the 10-coin universe."""
    D = _daily(data)
    grid = [(lb, top, ls) for lb in (7, 14, 30, 60) for top in (2, 3) for ls in (False, True)]

    def evaluate(lb, top, ls, part):
        syms, n, P = xsec_positions(D, lb, top, ls)
        k = split_bars(D[syms[0]][-n:])
        lo, hi = (0, k) if part == "train" else (k - 1, n)
        bars, trades = [], []
        for j, s in enumerate(syms):
            bar, tr = simulate(D[s][-n:][lo:hi], P[j, lo:hi])
            bars.append(bar * len(syms) / (top * (2 if ls else 1)))   # capital only on held legs
            trades.append(tr)
        return portfolio(bars, trades, "1d")

    best = max(grid, key=lambda g: evaluate(*g, "train")[0]["sharpe"])
    train_m, _ = evaluate(*best, "train")
    test_m, eq = evaluate(*best, "test")
    return _pack("xsec_mom_1d", "Cross-sectional momentum (xếp hạng coin mạnh nhất)", "1d", "momentum",
                 dict(lookback=best[0], top=best[1], long_short=best[2]), train_m, test_m, eq, D)


def run_funding_carry(data):
    """Delta-neutral cash-and-carry: long spot + short perp while funding is rich.

    Price risk cancels; P&L = funding received - 4 legs of trading costs on
    every entry/exit. This is what market-neutral desks run."""
    D = _daily(data)
    grid = [(thr, lb) for thr in (0.0001, 0.0002, 0.0003) for lb in (3, 7)]

    def evaluate(thr, lb, part):
        bars, trades = [], []
        for s, b in D.items():
            f = b[:, 6]
            avg = np.convolve(f, np.ones(lb) / lb, mode="full")[:len(f)]
            pos = (avg > thr * 3).astype(float)        # 3 settlements per day
            held = np.zeros(len(f)); held[1:] = pos[:-1]
            turn = np.abs(np.diff(pos, prepend=0))
            bar = held * f - np.roll(turn, 1) * COST_PER_SIDE * 2
            bar[0] = 0
            bar /= CARRY_CAPITAL_PER_NOTIONAL
            k = split_bars(b)
            sl = slice(0, k) if part == "train" else slice(k - 1, len(b))
            bars.append(bar[sl])
            tr, cur, st = [], 0.0, None
            for i in range(sl.start, sl.stop):
                if held[i]:
                    cur += f[i]
                if pos[i] != (pos[i - 1] if i else 0):
                    if st is not None:
                        tr.append((int(b[i, 0]), cur - COST_PER_SIDE * 4)); st = None
                    if pos[i]:
                        st, cur = i, 0.0
            trades.append(tr)
        return portfolio(bars, trades, "1d")

    best = max(grid, key=lambda g: evaluate(*g, "train")[0]["sharpe"])
    train_m, _ = evaluate(*best, "train")
    test_m, eq = evaluate(*best, "test")
    return _pack("funding_carry_1d", "Funding carry trung tính (long spot + short perp)", "1d", "market_neutral",
                 dict(funding_thr_per_8h=best[0], avg_days=best[1]), train_m, test_m, eq, D)


def _pack(key, label, tf, kind, params, train_m, test_m, eq, D):
    first = next(iter(D.values()))
    k = split_bars(first)
    times = first[k - 1:, 0][-len(eq):]
    step = max(1, len(eq) // 200)
    curve = [{"t": datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%d"),
              "equity": round(float(e) * 100, 2)} for t, e in zip(times[::step], eq[::step])]
    return dict(key=key, label=label, timeframe=tf, kind=kind, params=params,
                train=train_m, test=test_m, per_symbol_test={},
                symbols_profitable_test=None, equity_curve_test=curve)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()
    t0 = time.time()
    data = {}
    for sym in SYMBOLS:
        data[sym] = attach_funding(load_symbol(sym, args.offline), load_funding(sym, args.offline))
        print(f"{sym}: {len(data[sym])} bars", flush=True)
    results = []
    for key, spec in STRATEGIES.items():
        print(f"-> {spec['label']}", flush=True)
        res = run_strategy(key, spec, data)
        te = res["test"]
        print(f"   TEST  ret {te['total_return_pct']:>7}%  win {te['win_rate_pct']:>5}%  "
              f"PF {te['profit_factor']:>5}  DD {te['max_drawdown_pct']:>5}%  "
              f"sharpe {te['sharpe']:>5}  trades {te['trades']}", flush=True)
        results.append(res)

    for fn in (run_xsec, run_funding_carry):
        res = fn(data)
        te = res["test"]
        print(f"-> {res['label']}\n   TEST  ret {te['total_return_pct']:>7}%  win {te['win_rate_pct']:>5}%  "
              f"PF {te['profit_factor']:>5}  DD {te['max_drawdown_pct']:>5}%  sharpe {te['sharpe']:>5}  "
              f"trades {te['trades']}", flush=True)
        results.append(res)

    # Buy & hold benchmark over the test window
    bh_bars = []
    for b in data.values():
        k = split_bars(b)
        c = b[k - 1:, 4]
        bh_bars.append(np.diff(c) / c[:-1])
    n = min(len(x) for x in bh_bars)
    bh = np.vstack([x[-n:] for x in bh_bars]).mean(0)
    bh_eq = np.cumprod(1 + bh)

    # Rank on out-of-sample risk-adjusted return, never on win rate alone
    results.sort(key=lambda r: r["test"]["sharpe"], reverse=True)
    first = datetime.fromtimestamp(min(b[0, 0] for b in data.values()) / 1000, timezone.utc)
    last = datetime.fromtimestamp(max(b[-1, 0] for b in data.values()) / 1000, timezone.utc)
    report = dict(
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        data_source="data.binance.vision USDT-M futures 1h klines",
        symbols=list(SYMBOLS),
        train_window=f"{first:%Y-%m-%d} -> {SPLIT:%Y-%m-%d}",
        test_window=f"{SPLIT:%Y-%m-%d} -> {last:%Y-%m-%d}",
        cost_round_trip_pct=round(COST_PER_SIDE * 2 * 100, 3),
        notes=[
            "Tham số chọn trên TRAIN, chỉ chạy TEST 1 lần (out-of-sample).",
            "Danh mục chia đều vốn cho 10 coin, đòn bẩy 1x.",
            "Đã tính funding fee (long trả, short nhận). Kết quả quá khứ không đảm bảo tương lai.",
        ],
        benchmark_buy_hold_test=dict(
            total_return_pct=round((bh_eq[-1] - 1) * 100, 2),
            max_drawdown_pct=round(float((1 - bh_eq / np.maximum.accumulate(bh_eq)).max()) * 100, 2),
        ),
        strategies=results,
        runtime_secs=round(time.time() - t0, 1),
    )
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Buy&hold TEST: {report['benchmark_buy_hold_test']}")
    print(f"Saved {REPORT_PATH} in {report['runtime_secs']}s")


if __name__ == "__main__":
    sys.exit(main())
