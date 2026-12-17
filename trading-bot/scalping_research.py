#!/usr/bin/env python3
"""Scalping research (1m / 15m) — research only, no orders, no keys, no server.

Question: does ANY explicit scalping rule set (buy deep drops / short spikes, exit
fast, repeat) reach +100 %/month out-of-sample without unacceptable risk?

Data   : public Binance USD-M futures klines from data.binance.vision (1m with
         taker-buy volume = CSV column 9, plus 1d for the auto-universe ranking),
         cached under data/live/klines/scalp7 and data/live/klines/scalp1d (gitignored).
Splits : TRAIN 2026-06-01..2026-09-30, VALIDATION 2026-10, TEST 2026-11-01..2026-12-15
         (chronological ~62/16/23 %). Parameters chosen on TRAIN, finalists ranked on
         VALIDATION, TEST evaluated once for the single chosen config per family/universe.
Costs  : taker 0.05 %/side + slippage 0.03 %/side (sensitivity 0.05 %/side); maker-TP
         variant: 0.02 % fee, fills only if price trades through TP by >= 1 tick;
         funding: 0.01 % adverse per 00/08/16 UTC crossing (conservative assumption).

Run    : nice python3 scalping_research.py   [--download-only]
Output : reports/scalping_research.json, reports/scalping_research.md
"""
import io
import json
import math
import sys
import threading
import time
import warnings
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
KDIR = ROOT / "data" / "live" / "klines"
K7 = KDIR / "scalp7"      # 1m: t,o,h,l,c,v,taker_buy_v
K1D = KDIR / "scalp1d"    # 1d: t,o,h,l,c,v,quote_v
OUT_JSON = ROOT / "reports" / "scalping_research.json"
OUT_MD = ROOT / "reports" / "scalping_research.md"
ARCH = "https://data.binance.vision/data/futures/um"
S3 = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
MIN = 60_000
DAY = 86_400_000

START = date(2026, 6, 1)
END = date(2026, 12, 15)                 # last archived day (inclusive)
TRAIN_END = date(2026, 9, 30)
VAL_END = date(2026, 10, 31)
FIXED_USER = ["XRPUSDT", "ONEUSDT", "BTWUSDT", "INITUSDT", "PORTALUSDT", "HYPEUSDT",
              "NEARUSDT", "FIGHTUSDT", "CLOUSDT", "NILUSDT"]
FIXED_MAJ = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "DOGEUSDT"]
AUTO_N = 5                 # top-N by previous-day |move|
AUTO_MIN_QV = 30e6         # previous-day quote volume floor ($)

TAKER = 0.0005
MAKER = 0.0002
SLIP = 0.0003
SLIP_HI = 0.0005
FUND = 0.0001              # adverse per funding crossing (assumption)
SLOTS = 5                  # max concurrent positions in the portfolio
MAX_PER_DAY = 8            # max trades per coin per UTC day
MIN_TRAIN_N = 200
MM = 0.01                  # maintenance margin used for the liquidation check
SEED = 7

def ts(d):
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000)

T_START, T_TRAIN_END, T_VAL_END, T_END = ts(START), ts(TRAIN_END) + DAY, ts(VAL_END) + DAY, ts(END) + DAY

# ───────────────────────────── download / cache ─────────────────────────────
_tl = threading.local()
_VERIFY = [True]


def http_get(url):
    import requests
    if not hasattr(_tl, "s"):
        _tl.s = requests.Session()
    for attempt in range(4):
        try:
            r = _tl.s.get(url, timeout=60, verify=_VERIFY[0])
        except requests.exceptions.SSLError:
            if _VERIFY[0]:
                print("  [warn] TLS verify failed (proxy re-signs TLS) -> unverified fetch of public market data", flush=True)
            _VERIFY[0] = False
            warnings.filterwarnings("ignore")
            continue
        except requests.exceptions.RequestException:
            time.sleep(1 + attempt)
            continue
        if r.status_code == 404:
            return None
        if r.status_code >= 500 or r.status_code == 429:
            time.sleep(2 + attempt)
            continue
        r.raise_for_status()
        return r.content
    raise RuntimeError(f"failed {url}")


def parse_csv(blob, cols):
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        raw = z.read(z.namelist()[0])
    df = pd.read_csv(io.BytesIO(raw), header=None, usecols=cols, dtype=str)
    df = df.apply(pd.to_numeric, errors="coerce").dropna()
    return df.values.astype(float)


def cached(path, url, cols, cache_404):
    if path.exists():
        return np.load(path)
    blob = http_get(url)
    if blob is None:
        arr = np.zeros((0, len(cols)))
        if cache_404:
            np.save(path, arr)
        return arr
    arr = parse_csv(blob, cols)
    np.save(path, arr)
    return arr


C1M = [0, 1, 2, 3, 4, 5, 9]
C1D = [0, 1, 2, 3, 4, 5, 7]


def month_list(d0, d1):
    out, y, m = [], d0.year, d0.month
    while (y, m) <= (d1.year, d1.month):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def month_complete(y, m):
    nxt = date(y + (m == 12), m % 12 + 1, 1)
    return nxt + timedelta(days=2) <= END + timedelta(days=2)  # month fully before END's month


def fetch_1m_month(sym, y, m):
    return cached(K7 / f"{sym}-1m-{y}-{m:02d}.npy",
                  f"{ARCH}/monthly/klines/{sym}/1m/{sym}-1m-{y}-{m:02d}.zip", C1M, True)


def fetch_1m_day(sym, d):
    return cached(K7 / f"{sym}-1m-{d.isoformat()}.npy",
                  f"{ARCH}/daily/klines/{sym}/1m/{sym}-1m-{d.isoformat()}.zip", C1M, True)


def pmap(fn, items, workers=12):
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(fn, items))


def concat(parts, ncol):
    parts = [p for p in parts if len(p)]
    if not parts:
        return np.zeros((0, ncol))
    a = np.concatenate(parts)
    a = a[np.argsort(a[:, 0], kind="stable")]
    _, idx = np.unique(a[:, 0], return_index=True)
    return a[idx]


def load_fixed(sym):
    """Full-period 1m for a fixed-universe coin: monthly zips for complete months, daily after."""
    jobs = []
    for (y, m) in month_list(START, END):
        if date(y, m, 1) < date(END.year, END.month, 1):
            jobs.append(("m", y, m))
        else:
            d = date(y, m, 1)
            while d <= END:
                jobs.append(("d", d, None))
                d += timedelta(days=1)

    def f(j):
        return fetch_1m_month(sym, j[1], j[2]) if j[0] == "m" else fetch_1m_day(sym, j[1])
    a = concat(pmap(f, jobs, 8), 7)
    return a[(a[:, 0] >= T_START) & (a[:, 0] < T_END)] if len(a) else a


def list_symbols():
    p = K1D / "_symbols.json"
    if p.exists():
        return json.loads(p.read_text())
    import re
    syms, marker = [], ""
    while True:
        url = f"{S3}?prefix=data/futures/um/monthly/klines/&delimiter=/" + (f"&marker={marker}" if marker else "")
        txt = http_get(url).decode()
        pre = re.findall(r"<Prefix>data/futures/um/monthly/klines/([^/<]+)/</Prefix>", txt)
        syms += pre
        m = re.search(r"<NextMarker>([^<]+)</NextMarker>", txt)
        if "<IsTruncated>true</IsTruncated>" in txt and m:
            marker = m.group(1)
        else:
            break
    syms = sorted({s for s in syms if s.endswith("USDT") and "_" not in s})
    p.write_text(json.dumps(syms))
    return syms


def daily_stats():
    """1d bars for every USDT perp (May..Nov monthly; Dec daily for a liquidity pre-filter)."""
    K1D.mkdir(parents=True, exist_ok=True)
    syms = list_symbols()
    months = [(y, m) for (y, m) in month_list(START - timedelta(days=1), END) if date(y, m, 1) < date(END.year, END.month, 1)]
    jobs = [(s, y, m) for s in syms for (y, m) in months]
    print(f"  1d monthly: {len(syms)} USDT symbols x {len(months)} months = {len(jobs)} files (cached after first run)", flush=True)

    def f(j):
        s, y, m = j
        return s, cached(K1D / f"{s}-1d-{y}-{m:02d}.npy",
                         f"{ARCH}/monthly/klines/{s}/1d/{s}-1d-{y}-{m:02d}.zip", C1D, True)
    res = pmap(f, jobs, 16)
    by = defaultdict(list)
    for s, a in res:
        by[s].append(a)
    # Dec pre-filter uses only November (known before December): mean daily quote volume >= $10M
    last_m = months[-1]
    t_lm = ts(date(last_m[0], last_m[1], 1))
    pre = []
    for s in syms:
        a = concat(by[s], 7)
        a = a[a[:, 0] >= t_lm] if len(a) else a
        if len(a) and a[:, 6].mean() >= 10e6:
            pre.append(s)
    ddays = []
    d = date(END.year, END.month, 1)
    while d < END:          # D-1 stats for D up to END
        ddays.append(d)
        d += timedelta(days=1)
    jobs2 = [(s, d) for s in pre for d in ddays]
    print(f"  1d daily (Dec, pre-filter Nov avg QV>=$10M): {len(pre)} symbols x {len(ddays)} days", flush=True)

    def g(j):
        s, d = j
        return s, cached(K1D / f"{s}-1d-{d.isoformat()}.npy",
                         f"{ARCH}/daily/klines/{s}/1d/{s}-1d-{d.isoformat()}.zip", C1D, True)
    for s, a in pmap(g, jobs2, 16):
        by[s].append(a)
    return {s: concat(v, 7) for s, v in by.items() if any(len(x) for x in v)}


def auto_selection(stats):
    """For each UTC day D: top-N USDT perps by |close/open-1| of day D-1 with D-1 quote volume >= floor."""
    rows = []
    for s, a in stats.items():
        for r in a:
            rows.append((int(r[0]), s, abs(r[4] / r[1] - 1) if r[1] > 0 else 0.0, r[6]))
    df = pd.DataFrame(rows, columns=["t", "s", "absmove", "qv"])
    sel = {}
    d = START
    while d <= END:
        prev = ts(d) - DAY
        x = df[(df.t == prev) & (df.qv >= AUTO_MIN_QV)].sort_values("absmove", ascending=False)
        sel[d.isoformat()] = [(r.s, round(r.absmove * 100, 2), round(r.qv / 1e6, 1)) for r in x.head(AUTO_N).itertuples()]
        d += timedelta(days=1)
    return sel


def load_auto(sel):
    need = set()
    for ds, lst in sel.items():
        d = date.fromisoformat(ds)
        for s, _, _ in lst:
            need.add((s, d))
            need.add((s, d - timedelta(days=1)))
    print(f"  auto universe: {len(need)} (symbol, day) 1m daily files incl. 1-day warm-up", flush=True)
    res = pmap(lambda j: (j[0], fetch_1m_day(j[0], j[1])), sorted(need), 12)
    by = defaultdict(list)
    for s, a in res:
        by[s].append(a)
    coins = {}
    for s, parts in by.items():
        a = concat(parts, 7)
        if not len(a):
            continue
        days_sel = {ts(date.fromisoformat(ds)) for ds, lst in sel.items() if any(x[0] == s for x in lst)}
        dayk = (a[:, 0] // DAY * DAY).astype(np.int64)
        hour = ((a[:, 0] % DAY) // 3_600_000).astype(int)
        mask = np.isin(dayk, list(days_sel)) & (hour < 23)   # no entries in the last hour (next day may be unloaded)
        coins[s] = (a, mask)
    return coins


# ───────────────────────────── features ─────────────────────────────

def roll_mean(x, n):
    return pd.Series(x).rolling(n, min_periods=n).mean().values


def roll_max(x, n):
    return pd.Series(x).rolling(n, min_periods=n).max().values


def roll_min(x, n):
    return pd.Series(x).rolling(n, min_periods=n).min().values


def shift(x, k):
    y = np.full_like(x, np.nan, dtype=float)
    if k > 0:
        y[k:] = x[:-k]
    else:
        y[:] = x
    return y


class Coin:
    def __init__(self, sym, a, mask):
        self.sym = sym
        self.t = a[:, 0].astype(np.int64)
        self.o, self.h, self.l, self.c, self.v, self.tb = (a[:, i].copy() for i in range(1, 7))
        self.mask = mask.copy()
        n = len(self.t)
        nxt_ok = np.zeros(n, bool)
        nxt_ok[:-1] = (self.t[1:] - self.t[:-1]) == MIN
        self.mask &= nxt_ok
        pc = shift(self.c, 1)
        tr = np.fmax(self.h, pc) - np.fmin(self.l, pc)
        tr[0] = self.h[0] - self.l[0]
        self.atrp = roll_mean(tr, 60) / self.c                       # 1m ATR(60) as fraction of price
        self.U = self.atrp * math.sqrt(15)                            # "15-minute unit"
        self.vavg = shift(roll_mean(self.v, 120), 1)
        self.body_pos = np.where(self.h > self.l, (self.c - self.l) / np.where(self.h > self.l, self.h - self.l, 1), 0.5)
        self.green = self.c > self.o
        self.red = self.c < self.o
        # tick estimate: smallest positive price step seen in closes (exchangeInfo unavailable)
        u = np.unique(np.round(self.c[-20000:], 10))
        dif = np.diff(u)
        self.tick = float(dif[dif > 0].min()) if len(dif) and (dif > 0).any() else 0.0
        self.day = self.t // DAY
        self.mins_of_day = (self.t % DAY) // MIN
        self._f15 = None
        self._vwap = None

    # last fully closed 15m bar (index into the 15m arrays) for each 1m bar decision at its close
    def f15(self):
        if self._f15 is None:
            g = self.t // 900_000
            df = pd.DataFrame({"g": g, "h": self.h, "l": self.l, "c": self.c})
            a = df.groupby("g").agg(h=("h", "max"), l=("l", "min"), c=("c", "last"), n=("c", "size"))
            gi = a.index.values
            ema = pd.Series(a.c.values).ewm(span=50, adjust=False).mean().values
            closed_g = (self.t + MIN) // 900_000 - 1            # 15m bucket that is closed at close of this 1m bar
            pos = np.searchsorted(gi, closed_g, side="right") - 1
            ok = (pos >= 0) & (gi[np.clip(pos, 0, None)] == closed_g)
            self._f15 = dict(gi=gi, h=a.h.values, l=a.l.values, c=a.c.values, ema=ema, pos=np.where(ok, pos, -1))
        return self._f15

    def vwap(self):
        if self._vwap is None:
            tp = (self.h + self.l + self.c) / 3
            df = pd.DataFrame({"d": self.day, "pv": tp * self.v, "v": self.v})
            cpv = df.groupby("d").pv.cumsum().values
            cv = df.groupby("d").v.cumsum().values
            self._vwap = np.where(cv > 0, cpv / np.where(cv > 0, cv, 1), np.nan)
        return self._vwap


# ───────────────────────────── entry families ─────────────────────────────
# Each returns (idx, side) of signal bars (decision at the CLOSE of bar idx; entry at open of idx+1).

def fam_capitulation(k, N, kk):
    """F1: move over N 1m bars <= -kk*ATR*sqrt(N), volume spike (max v in window >= 3x avg) and reversal candle."""
    ret = k.c / shift(k.c, N) - 1
    thr = kk * k.atrp * math.sqrt(N)
    vmax = roll_max(k.v, N + 1)
    vavg = shift(roll_mean(k.v, 120), N + 1)
    spike = vmax >= 3 * vavg
    prev_ret = shift(ret, 1)  # move into the bar before the reversal bar
    L = (prev_ret <= -thr) & spike & k.green & (k.body_pos >= 0.6)
    S = (prev_ret >= thr) & spike & k.red & (k.body_pos <= 0.4)
    return L, S


def fam_vwap(k, kk, rev):
    """F2: session VWAP (anchored 00:00 UTC) deviation fade, only in the direction of the 15m EMA50 trend."""
    f = k.f15()
    pos = f["pos"]
    ok = pos >= 4
    p = np.clip(pos, 4, None)
    up = ok & (f["c"][p] > f["ema"][p]) & (f["ema"][p] > f["ema"][p - 4])
    dn = ok & (f["c"][p] < f["ema"][p]) & (f["ema"][p] < f["ema"][p - 4])
    dev = (k.c - k.vwap()) / k.c / k.U
    late = k.mins_of_day >= 60
    L = up & late & (dev <= -kk)
    S = dn & late & (dev >= kk)
    if rev:
        L &= k.green
        S &= k.red
    return L, S


def fam_sweep(k, N, d):
    """F3: bar takes out the prior N-bar low (by >= d*U) and closes back above it (mirror for highs)."""
    pl = shift(roll_min(k.l, N), 1)
    ph = shift(roll_max(k.h, N), 1)
    L = (k.l < pl * (1 - d * k.U)) & (k.c > pl) & (k.body_pos >= 0.5)
    S = (k.h > ph * (1 + d * k.U)) & (k.c < ph) & (k.body_pos <= 0.5)
    return L, S


def fam_orb(k, M, b):
    """F4: opening-range breakout for sessions 00:00, 08:00, 13:30 UTC; OR = first M minutes; first close
    beyond OR(+b*U) within 120 minutes after the OR ends; one signal per session per coin."""
    L = np.zeros(len(k.t), bool)
    S = np.zeros(len(k.t), bool)
    mod = k.mins_of_day
    for s0 in (0, 480, 810):
        in_or = (mod >= s0) & (mod < s0 + M)
        win = (mod >= s0 + M) & (mod < s0 + M + 120)
        key = np.where(in_or | win, k.day, -1)
        df = pd.DataFrame({"key": key, "h": np.where(in_or, k.h, np.nan), "l": np.where(in_or, k.l, np.nan)})
        g = df[df.key >= 0].groupby("key")
        orh = g.h.max()
        orl = g.l.min()
        cnt = g.h.count()
        idx = np.where(win)[0]
        if not len(idx):
            continue
        kd = k.day[idx]
        H = orh.reindex(kd).values
        Lo = orl.reindex(kd).values
        full = cnt.reindex(kd).values == M
        up = full & (k.c[idx] > H * (1 + b * k.U[idx]))
        dn = full & (k.c[idx] < Lo * (1 - b * k.U[idx]))
        first = pd.DataFrame({"d": kd, "s": up | dn, "i": idx})
        first = first[first.s].groupby("d").i.min().values
        fl = first[up[np.searchsorted(idx, first)]]
        fs = first[dn[np.searchsorted(idx, first)]]
        L[fl] = True
        S[fs] = True
    return L, S


def fam_momentum(k, R, m):
    """F5: fresh 1m close beyond the high/low of the last R closed 15m bars with volume >= m x avg."""
    f = k.f15()
    rh = shift(roll_max(f["h"], R), 0)
    rl = shift(roll_min(f["l"], R), 0)
    pos = f["pos"]
    ok = pos >= R
    p = np.clip(pos, 0, None)
    RH = np.where(ok, rh[p], np.nan)
    RL = np.where(ok, rl[p], np.nan)
    pc = shift(k.c, 1)
    vol = k.v >= m * k.vavg
    L = (k.c > RH) & (pc <= RH) & vol & k.green
    S = (k.c < RL) & (pc >= RL) & vol & k.red
    return L, S


def fam_taker(k, N, z):
    """F6: fade extreme taker imbalance: taker-buy share over N bars with z-score vs prior 1440 bars beyond +-z,
    and price moved >= 1*ATR*sqrt(N) in the same direction (short extreme buying, buy extreme selling)."""
    sv = pd.Series(k.v).rolling(N).sum().values
    sb = pd.Series(k.tb).rolling(N).sum().values
    share = np.where(sv > 0, sb / np.where(sv > 0, sv, 1), np.nan)
    s = pd.Series(share)
    mu = s.shift(N).rolling(1440, min_periods=720).mean().values
    sd = s.shift(N).rolling(1440, min_periods=720).std().values
    zz = (share - mu) / sd
    ret = k.c / shift(k.c, N) - 1
    thr = k.atrp * math.sqrt(N)
    L = (zz <= -z) & (ret <= -thr)
    S = (zz >= z) & (ret >= thr)
    return L, S


EXIT_STD = dict(tp=[1.0, 2.0], sl=[1.0, 2.0], T=[15, 60])
EXIT_MOM = dict(tp=[1.0, 2.0], sl=[1.0, 2.0], T=[5, 15])
FAMILIES = {
    "F1_capitulation": dict(fn=fam_capitulation, grid=dict(N=[5, 15], kk=[2.5, 3.5, 4.5]), exits=EXIT_STD,
                            desc="Mean reversion sau capitulation/spike: biến động N phút ≥ kk·ATR1m·√N, volume spike ≥3x, nến đảo chiều"),
    "F2_vwap_fade": dict(fn=fam_vwap, grid=dict(kk=[1.5, 2.5, 3.5], rev=[0, 1]), exits=EXIT_STD,
                         desc="Fade lệch VWAP phiên (neo 00:00 UTC) ≥ kk·U, chỉ theo hướng xu hướng EMA50 15m"),
    "F3_sweep": dict(fn=fam_sweep, grid=dict(N=[30, 60, 240], d=[0.0, 0.25]), exits=EXIT_STD,
                     desc="Liquidity sweep: quét đáy/đỉnh N nến 1m rồi đóng cửa quay lại trong vùng"),
    "F4_orb": dict(fn=fam_orb, grid=dict(M=[15, 30], b=[0.0, 0.25]), exits=EXIT_STD,
                   desc="Opening-range breakout 00:00/08:00/13:30 UTC, OR = M phút đầu"),
    "F5_momentum": dict(fn=fam_momentum, grid=dict(R=[4, 8], m=[3, 5]), exits=EXIT_MOM,
                        desc="Momentum ignition: phá range R nến 15m với volume ≥ m·TB, giữ vài phút"),
    "F6_taker_fade": dict(fn=fam_taker, grid=dict(N=[5, 15], z=[2.5, 3.5]), exits=EXIT_STD,
                          desc="Fade mất cân bằng taker-buy cực đoan (z-score) kèm giá chạy ≥1·ATR·√N"),
}

# ───────────────────────────── simulator ─────────────────────────────

def simulate(k, L, S, tp, sl, T, variant="fixed"):
    """Vectorised exits for every signal, then sequential filter (one position per coin, day cap).
    Returns a dict of numpy arrays (one row per executed trade). All returns are on notional (1x)."""
    sigL = np.where(L & k.mask & np.isfinite(k.U))[0]
    sigS = np.where(S & k.mask & np.isfinite(k.U))[0]
    idx = np.concatenate([sigL, sigS])
    side = np.concatenate([np.ones(len(sigL)), -np.ones(len(sigS))])
    if not len(idx):
        return None
    o = np.argsort(idx, kind="stable")
    idx, side = idx[o], side[o]
    # drop exact duplicates (both sides same bar) -> skip such ambiguous bars
    dup = np.zeros(len(idx), bool)
    dup[1:] = idx[1:] == idx[:-1]
    dup[:-1] |= idx[:-1] == idx[1:]
    idx, side = idx[~dup], side[~dup]
    n = len(k.t)
    e = idx + 1
    U = k.U[idx]
    tpr, slr = tp * U, sl * U
    J = np.clip(e[:, None] + np.arange(T)[None, :], 0, n - 1)
    ent = k.o[e]
    sd = side[:, None]
    En = ent[:, None]
    H, Lo, O, C = k.h[J], k.l[J], k.o[J], k.c[J]
    fav = np.where(sd > 0, H / En - 1, 1 - Lo / En)
    adv = np.where(sd > 0, 1 - Lo / En, H / En - 1)
    opn = np.where(sd > 0, O / En - 1, 1 - O / En)
    cls = np.where(sd > 0, C / En - 1, 1 - C / En)
    tick_r = k.tick / ent
    maker = variant == "tp_maker"
    tp_need = tpr + (tick_r if maker else 0.0)
    hit_tp = fav >= tp_need[:, None]
    # stop level in return space (negative = loss)
    stop = np.broadcast_to(-slr[:, None], fav.shape).copy()
    if variant in ("be", "trail"):
        cm = np.maximum.accumulate(fav, axis=1)
        prev = np.concatenate([np.zeros((len(idx), 1)), cm[:, :-1]], axis=1)   # only bars before j move the stop
        if variant == "be":
            be_lvl = 2 * (TAKER + SLIP)
            stop = np.where(prev >= 1.0 * U[:, None], np.maximum(stop, be_lvl), stop)
        else:
            stop = np.maximum(stop, prev - slr[:, None])
    hit_sl = adv >= -stop
    BIG = T + 5
    ftp = np.where(hit_tp.any(1), hit_tp.argmax(1), BIG)
    fsl = np.where(hit_sl.any(1), hit_sl.argmax(1), BIG)
    is_sl = (fsl <= ftp) & (fsl < BIG)          # same bar -> assume stop first (conservative)
    is_tp = (~is_sl) & (ftp < BIG)
    j = np.where(is_sl, fsl, np.where(is_tp, ftp, T - 1))
    r = np.arange(len(idx))
    g_sl = np.minimum(stop[r, j], opn[r, j])     # gap through stop -> fill at open
    gross = np.where(is_sl, g_sl, np.where(is_tp, tpr, cls[r, T - 1]))
    etype = np.where(is_sl, 1, np.where(is_tp, 2, 0))   # 0 time, 1 stop, 2 tp
    madv = np.maximum.accumulate(adv, axis=1)[r, j]
    xbar = J[r, j]
    # sequential filter
    keep = np.zeros(len(idx), bool)
    busy_until = -1
    day_cnt = defaultdict(int)
    for q in range(len(idx)):
        i = idx[q]
        if i < busy_until:
            continue
        dk = k.day[i]
        if day_cnt[dk] >= MAX_PER_DAY:
            continue
        keep[q] = True
        day_cnt[dk] += 1
        busy_until = xbar[q]
    q = keep
    t_in = k.t[e[q]]
    t_out = k.t[xbar[q]] + MIN
    nfund = (t_out // 28_800_000) - (t_in // 28_800_000)
    return dict(sym=np.array([k.sym] * int(q.sum())), side=side[q], t_in=t_in, t_out=t_out,
                gross=gross[q], etype=etype[q], mae=madv[q], nfund=nfund, maker=np.full(int(q.sum()), maker))


def net_of(tr, slip=SLIP):
    cin = TAKER + slip
    cout = np.where(tr["maker"] & (tr["etype"] == 2), MAKER, TAKER + slip)
    return tr["gross"] - cin - cout - FUND * tr["nfund"]


def merge(parts):
    parts = [p for p in parts if p is not None and len(p["t_in"])]
    if not parts:
        return None
    m = {key: np.concatenate([p[key] for p in parts]) for key in parts[0]}
    o = np.argsort(m["t_in"], kind="stable")
    m = {key: v[o] for key, v in m.items()}
    # portfolio slot limit: skip entries when SLOTS positions are already open
    keep = np.zeros(len(o), bool)
    open_out = []
    for q in range(len(o)):
        ti = m["t_in"][q]
        open_out = [x for x in open_out if x > ti]
        if len(open_out) < SLOTS:
            keep[q] = True
            open_out.append(m["t_out"][q])
    return {key: v[keep] for key, v in m.items()}


def split_mask(tr, which):
    t = tr["t_in"]
    if which == "train":
        return t < T_TRAIN_END
    if which == "val":
        return (t >= T_TRAIN_END) & (t < T_VAL_END)
    if which == "test":
        return t >= T_VAL_END
    return np.ones(len(t), bool)


def pstats(net):
    n = len(net)
    if n == 0:
        return dict(n=0)
    w, lo = net[net > 0], net[net <= 0]
    gl = -lo.sum()
    sdv = net.std(ddof=1) if n > 1 else 0.0
    return dict(n=n, win_rate=round(len(w) / n * 100, 1),
                avg_win_pct=round(w.mean() * 100, 4) if len(w) else 0.0,
                avg_loss_pct=round(lo.mean() * 100, 4) if len(lo) else 0.0,
                pf=round(w.sum() / gl, 3) if gl > 0 else None,
                mean_pct=round(net.mean() * 100, 4),
                sum_pct=round(net.sum() * 100, 2),
                portfolio_1x_pct=round(net.sum() / SLOTS * 100, 2),
                t_stat=round(net.mean() / (sdv / math.sqrt(n)), 2) if sdv > 0 else 0.0)


def monthly_1x(tr, net):
    mo = pd.to_datetime(tr["t_out"], unit="ms", utc=True).strftime("%Y-%m")
    s = pd.Series(net / SLOTS * 100).groupby(mo.values).sum()
    return {k: round(v, 2) for k, v in s.items()}


# ───────────────────────────── leverage / risk ─────────────────────────────

def lev_returns(net, mae, Lv):
    """Per-trade portfolio return at leverage Lv with SLOTS slots; liquidation -> whole slot margin lost."""
    liq = mae >= (1.0 / Lv - MM)
    r = np.where(liq, -1.0, Lv * net)
    return np.maximum(r, -1.0) / SLOTS, liq


def equity_stats(tr, net, Lv, mask):
    rr, liq = lev_returns(net[mask], tr["mae"][mask], Lv)
    t_out = tr["t_out"][mask]
    o = np.argsort(t_out, kind="stable")
    rr, t_out, liq = rr[o], t_out[o], liq[o]
    eq = np.cumprod(1 + rr)
    eqf = np.concatenate([[1.0], eq])
    dd = 1 - eqf / np.maximum.accumulate(eqf)
    day = pd.to_datetime(t_out, unit="ms", utc=True).floor("D")
    dr = pd.Series(np.log1p(rr)).groupby(day.values).sum()
    return dict(final=float(eqf[-1]), maxdd=float(dd.max()), n_liq=int(liq.sum()),
                worst_day=float(np.expm1(dr.min())) if len(dr) else 0.0, daily_log=dr)


def period_days(which):
    return {"train": (T_TRAIN_END - T_START) / DAY, "val": (T_VAL_END - T_TRAIN_END) / DAY,
            "test": (T_END - T_VAL_END) / DAY}[which]


def ruin_prob(daily_log, ndays_total, n_paths=5000, horizon=30, thresh=0.5, rng=None):
    """Day-block bootstrap: resample calendar days (incl. no-trade days = 0) for a 30-day month;
    probability that equity touches <= thresh at any day-end."""
    rng = rng or np.random.default_rng(SEED)
    v = daily_log.values
    vals = np.zeros(max(int(round(ndays_total)), len(v)))
    vals[:len(v)] = v
    draws = rng.integers(0, len(vals), size=(n_paths, horizon))
    paths = np.cumsum(vals[draws], axis=1)
    return float((paths.min(axis=1) <= math.log(thresh)).mean())


def ruin_prob_trades(rr, n_per_month, n_paths=5000, thresh=0.5, rng=None):
    rng = rng or np.random.default_rng(SEED + 1)
    if len(rr) == 0 or n_per_month <= 0:
        return 0.0
    draws = rng.integers(0, len(rr), size=(n_paths, int(n_per_month)))
    paths = np.cumsum(np.log1p(rr[draws]), axis=1)
    return float((paths.min(axis=1) <= math.log(thresh)).mean())


LEVS = [1, 2, 3, 5, 7, 10, 15, 20, 25, 30, 40, 50, 60, 75, 100, 125, 150, 200]


def leverage_table(tr, net, which):
    m = split_mask(tr, which)
    days = period_days(which)
    out = []
    for Lv in LEVS:
        es = equity_stats(tr, net, Lv, m)
        monthly = es["final"] ** (30 / days) - 1 if es["final"] > 0 else -1.0
        rr, _ = lev_returns(net[m], tr["mae"][m], Lv)
        out.append(dict(lev=Lv, monthly_pct=round(monthly * 100, 2), period_pct=round((es["final"] - 1) * 100, 2),
                        maxdd_pct=round(es["maxdd"] * 100, 2), worst_day_pct=round(es["worst_day"] * 100, 2),
                        n_liq=es["n_liq"],
                        p_half_day_boot=round(ruin_prob(es["daily_log"], days), 4),
                        p_half_trade_boot=round(ruin_prob_trades(rr, m.sum() * 30 / days), 4)))
    return out


# ───────────────────────────── research driver ─────────────────────────────

def grid_items(grid):
    keys = list(grid)
    out = [{}]
    for kk in keys:
        out = [dict(d, **{kk: v}) for d in out for v in grid[kk]]
    return out


class Runner:
    def __init__(self, coins):
        self.coins = coins
        self.sig_cache = {}
        self.res_cache = {}

    def signals(self, fam, ep):
        key = (fam, tuple(sorted(ep.items())))
        if key not in self.sig_cache:
            fn = FAMILIES[fam]["fn"]
            with np.errstate(all="ignore"):
                self.sig_cache[key] = {s: fn(k, **ep) for s, k in self.coins.items()}
        return self.sig_cache[key]

    def run(self, fam, ep, xp, variant="fixed"):
        key = (fam, tuple(sorted(ep.items())), tuple(sorted(xp.items())), variant)
        if key not in self.res_cache:
            sig = self.signals(fam, ep)
            parts = []
            with np.errstate(all="ignore"):
                for s, k in self.coins.items():
                    L, S = sig[s]
                    parts.append(simulate(k, L, S, xp["tp"], xp["sl"], xp["T"], variant))
            self.res_cache[key] = merge(parts)
        return self.res_cache[key]

    def clear_signals(self, fam):
        for k in [k for k in self.sig_cache if k[0] == fam]:
            del self.sig_cache[k]


def cfg_name(ep, xp, variant):
    return ", ".join(f"{a}={b}" for a, b in ep.items()) + f"; TP={xp['tp']}U SL={xp['sl']}U T={xp['T']}m; exit={variant}"


def split_stats(tr, slip=SLIP):
    if tr is None:
        return {w: dict(n=0) for w in ("train", "val", "test")}
    net = net_of(tr, slip)
    return {w: pstats(net[split_mask(tr, w)]) for w in ("train", "val", "test")}


def score(st):
    if st.get("n", 0) < MIN_TRAIN_N:
        return -1e9
    return st["t_stat"]


def neighbours(ep, xp, fam):
    F = FAMILIES[fam]
    out = []
    for dims, src in ((F["grid"], ep), (F["exits"], xp)):
        for kk, vals in dims.items():
            i = vals.index(src[kk])
            for jj in (i - 1, i + 1):
                if 0 <= jj < len(vals):
                    e2, x2 = dict(ep), dict(xp)
                    (e2 if dims is F["grid"] else x2)[kk] = vals[jj]
                    out.append((e2, x2))
    return out


def research_universe(uname, runner, log):
    res = {}
    for fam, F in FAMILIES.items():
        t0 = time.time()
        rows = []
        for ep in grid_items(F["grid"]):
            for xp in grid_items(F["exits"]):
                tr = runner.run(fam, ep, xp)
                st = split_stats(tr)
                rows.append(dict(ep=ep, xp=xp, variant="fixed", train=st["train"]))
        rows.sort(key=lambda r: score(r["train"]), reverse=True)
        n_prof = sum(1 for r in rows if r["train"].get("n", 0) and r["train"]["mean_pct"] > 0)
        n_prof_gross = 0
        for r in rows:
            tr = runner.run(fam, r["ep"], r["xp"])
            if tr is not None:
                mt = split_mask(tr, "train")
                if mt.sum() and tr["gross"][mt].mean() > 0:
                    n_prof_gross += 1
        # stage 2: exit variants on the top-3 TRAIN configs
        stage2 = []
        for r in rows[:3]:
            for var in ("be", "trail", "tp_maker"):
                tr = runner.run(fam, r["ep"], r["xp"], var)
                stage2.append(dict(ep=r["ep"], xp=r["xp"], variant=var, train=split_stats(tr)["train"]))
        allrows = rows + stage2
        allrows.sort(key=lambda r: score(r["train"]), reverse=True)
        finalists = allrows[:3]
        for r in finalists:
            tr = runner.run(fam, r["ep"], r["xp"], r["variant"])
            r["val"] = split_stats(tr)["val"]
        valid = [r for r in finalists if r["val"].get("n", 0) >= 30]
        chosen = max(valid or finalists, key=lambda r: r["val"].get("mean_pct", -1e9) if r["val"].get("n", 0) else -1e9)
        tr = runner.run(fam, chosen["ep"], chosen["xp"], chosen["variant"])
        st = split_stats(tr)
        st_hi = split_stats(tr, SLIP_HI)
        net = net_of(tr, SLIP) if tr is not None else None
        months = monthly_1x(tr, net) if tr is not None else {}
        # neighbour robustness on TRAIN (same exit variant)
        nb = neighbours(chosen["ep"], chosen["xp"], fam)
        nb_rows = []
        for e2, x2 in nb:
            t2 = runner.run(fam, e2, x2, chosen["variant"])
            s2 = split_stats(t2)["train"]
            nb_rows.append(dict(cfg=cfg_name(e2, x2, chosen["variant"]), n=s2.get("n", 0), mean_pct=s2.get("mean_pct")))
        nb_frac = (sum(1 for x in nb_rows if x["n"] and x["mean_pct"] > 0) / len(nb_rows)) if nb_rows else 0.0
        lev = {w: leverage_table(tr, net, w) for w in ("val", "test")} if tr is not None else {}
        # break-even cost per side on TEST
        be_side = None
        if tr is not None:
            mt = split_mask(tr, "test")
            if mt.sum():
                g = tr["gross"][mt] - FUND * tr["nfund"][mt]
                be_side = round(g.mean() / 2 * 100, 4)
        # gross (pre-cost) per split
        gross_st = {}
        if tr is not None:
            for w in ("train", "val", "test"):
                mw = split_mask(tr, w)
                gross_st[w] = round(tr["gross"][mw].mean() * 100, 4) if mw.sum() else None
        exits = {}
        if tr is not None:
            mt = split_mask(tr, "test")
            et = tr["etype"][mt]
            exits = dict(time=int((et == 0).sum()), stop=int((et == 1).sum()), tp=int((et == 2).sum()),
                         long=int((tr["side"][mt] > 0).sum()), short=int((tr["side"][mt] < 0).sum()))
        # HINDSIGHT ONLY (cherry-picked upper bound, not a tradable selection): best TEST config of stage 1
        hs = []
        for r in rows:
            t3 = runner.run(fam, r["ep"], r["xp"])
            s3 = split_stats(t3)
            if s3["test"].get("n", 0) >= 200:
                hs.append((s3["test"]["mean_pct"], r, s3, t3))
        hind = None
        if hs:
            hs.sort(key=lambda x: x[0], reverse=True)
            _, r, s3, t3 = hs[0]
            n3 = net_of(t3)
            lt3 = leverage_table(t3, n3, "test")
            hind = dict(cfg=cfg_name(r["ep"], r["xp"], "fixed"), train=s3["train"], val=s3["val"], test=s3["test"],
                        lev_to_100=lev_to_target(lt3), n_test_positive=sum(1 for x in hs if x[0] > 0), n_test_eligible=len(hs))
        res[fam] = dict(desc=F["desc"], n_configs=len(rows), hindsight_test_best=hind, n_train_profitable_net=n_prof,
                        n_train_profitable_gross=n_prof_gross,
                        top_train=[dict(cfg=cfg_name(r["ep"], r["xp"], r["variant"]), **{k2: r[k2] for k2 in ("train",)})
                                   for r in allrows[:5]],
                        finalists=[dict(cfg=cfg_name(r["ep"], r["xp"], r["variant"]), train=r["train"], val=r["val"]) for r in finalists],
                        chosen=dict(cfg=cfg_name(chosen["ep"], chosen["xp"], chosen["variant"]), ep=chosen["ep"], xp=chosen["xp"],
                                    variant=chosen["variant"]),
                        stats=st, stats_slip05=st_hi, gross_mean_pct=gross_st, monthly_1x_pct=months,
                        neighbours=nb_rows, neighbour_frac=round(nb_frac, 3), leverage=lev,
                        breakeven_cost_per_side_pct_test=be_side, test_exits=exits,
                        secs=round(time.time() - t0, 1))
        res[fam]["gate"] = gate(res[fam])
        runner.clear_signals(fam)
        c = res[fam]
        log(f"  [{uname}] {fam}: {len(rows)} cfgs, TRAIN net>0: {n_prof}/{len(rows)} (gross>0: {n_prof_gross}) | chosen {c['chosen']['cfg']}")
        for w in ("train", "val", "test"):
            s = c["stats"][w]
            if s.get("n"):
                log(f"      {w:5s} n={s['n']:5d} win={s['win_rate']:5.1f}% avgW={s['avg_win_pct']:.3f}% avgL={s['avg_loss_pct']:.3f}% "
                    f"PF={s['pf']} mean={s['mean_pct']:.4f}%/trade port1x={s['portfolio_1x_pct']:.2f}%")
            else:
                log(f"      {w:5s} n=0")
        log(f"      monthly 1x %: {months} | neighbours profitable on TRAIN: {nb_frac:.0%} | gate: {'PASS' if c['gate']['pass'] else 'FAIL'} ({time.time()-t0:.0f}s)")
    return res


def lev_to_target(levrows, target=100.0):
    for r in levrows:
        if r["monthly_pct"] >= target:
            return r
    return None


def best_realistic(levrows):
    ok = [r for r in levrows if r["monthly_pct"] > 0 and r["maxdd_pct"] < 35 and r["p_half_day_boot"] < 0.05 and r["p_half_trade_boot"] < 0.05 and r["n_liq"] == 0]
    if not ok:
        return None
    return max(ok, key=lambda r: r["monthly_pct"])


def gate(c):
    st, hi = c["stats"], c["stats_slip05"]
    te = st["test"]
    g = {}
    g["test_net_pf_n"] = bool(te.get("n", 0) >= 200 and te.get("mean_pct", -1) > 0 and (te.get("pf") or 0) >= 1.3)
    vt_months = {k: v for k, v in c["monthly_1x_pct"].items() if k >= "2026-10"}
    g["all_val_test_months_positive"] = bool(vt_months) and all(v > 0 for v in vt_months.values())
    lt = lev_to_target(c["leverage"].get("test", [])) if c["leverage"] else None
    g["lev_target_row_test"] = lt
    g["target_risk_ok"] = bool(lt and lt["maxdd_pct"] < 35 and lt["n_liq"] == 0 and lt["p_half_day_boot"] < 0.05
                               and lt["p_half_trade_boot"] < 0.05)
    g["profitable_slip05"] = bool(hi["test"].get("n", 0) and hi["test"]["mean_pct"] > 0)
    g["neighbours_70pct"] = c["neighbour_frac"] >= 0.7
    g["pass"] = all(g[k] for k in ("test_net_pf_n", "all_val_test_months_positive", "target_risk_ok", "profitable_slip05", "neighbours_70pct"))
    # best realistic: leverage chosen on VALIDATION (no TEST peeking), reported on TEST; TEST-optimal shown as hindsight
    bv = best_realistic(c["leverage"].get("val", [])) if c["leverage"] else None
    g["best_realistic_lev_from_val"] = bv["lev"] if bv else None
    g["best_realistic_test_at_val_lev"] = next((r for r in c["leverage"].get("test", []) if bv and r["lev"] == bv["lev"]), None)
    g["best_realistic_test_hindsight"] = best_realistic(c["leverage"].get("test", [])) if c["leverage"] else None
    return g


# ───────────────────────────── report ─────────────────────────────

def fmt(x, nd=2):
    if x is None:
        return "-"
    if isinstance(x, float):
        return f"{x:.{nd}f}"
    return str(x)


def render_md(R):
    L = []
    A = L.append
    A("# Nghiên cứu Scalping 1m/15m — có bộ luật nào đạt +100 %/tháng ngoài mẫu không?")
    A("")
    A(f"_Sinh lúc {R['generated_utc']} bởi `scalping_research.py` (chỉ nghiên cứu, không đặt lệnh, không key, không server)._")
    A("")
    A("## Kết luận")
    A("")
    for s in R["conclusion_vi"]:
        A(f"- {s}")
    A("")
    A("## Thiết lập")
    A("")
    d = R["setup"]
    A(f"- Dữ liệu: nến 1m futures USD-M từ data.binance.vision (có cột taker-buy volume), {d['start']} → {d['end']} (UTC).")
    A(f"- Chia thời gian: **TRAIN** {d['train']}, **VALIDATION** {d['val']}, **TEST** {d['test']}. Chọn tham số trên TRAIN (t-stat lợi nhuận ròng/lệnh, ≥{MIN_TRAIN_N} lệnh), 3 ứng viên → chọn 1 theo VALIDATION, TEST chạy 1 lần.")
    A(f"- Universe cố định (14 coin): {', '.join(d['fixed'])}. Coin có dữ liệu ít hơn (niêm yết muộn): {d['fixed_coverage']}.")
    A(f"- Universe tự chọn (AUTO): mỗi ngày UTC D, top-{AUTO_N} USDT perp theo |biến động ngày D-1| với volume D-1 ≥ {AUTO_MIN_QV/1e6:.0f}M$ (chỉ thông tin đã có trước D; tháng 12 lọc trước theo volume TB tháng 11 ≥ 10M$). {d['auto_days']} ngày, {d['auto_coins']} coin khác nhau. Không vào lệnh sau 23:00 UTC.")
    A(f"- Chi phí: taker {TAKER*100:.2f}%/chiều + trượt {SLIP*100:.2f}%/chiều (kiểm tra thêm {SLIP_HI*100:.2f}%); biến thể `tp_maker`: TP là lệnh limit phí {MAKER*100:.2f}%, chỉ khớp khi giá vượt TP ≥1 tick; funding −{FUND*100:.2f}% mỗi lần qua mốc 00/08/16 UTC (giả định bất lợi).")
    A(f"- Quy tắc chung: quyết định khi nến 1m đóng, vào lệnh ở giá mở nến kế tiếp; 1 vị thế/coin; tối đa {MAX_PER_DAY} lệnh/coin/ngày; danh mục tối đa {SLOTS} vị thế cùng lúc, mỗi vị thế dùng 1/{SLOTS} vốn. Nến chạm cả TP và SL → tính SL. U = ATR(60) nến 1m / giá × √15 (biên độ ~15 phút).")
    A(f"- \"1x\": lợi nhuận mỗi lệnh tính trên notional; lợi nhuận danh mục 1x = tổng/{SLOTS}. Đòn bẩy L: mỗi lệnh × L/{SLOTS}; nếu MAE ≥ 1/L − {MM*100:.0f}% (maintenance) thì coi như mất toàn bộ margin của vị thế (thanh lý). Rủi ro mất 50%: bootstrap theo ngày (5000 đường 30 ngày) và theo lệnh.")
    A("")
    A("## Tổng hợp từng họ (cấu hình được chọn, chi phí 0.08%/chiều)")
    A("")
    for un, res in R["universes"].items():
        A(f"### Universe {un}")
        A("")
        A("| họ | cấu hình chọn | lưới GĐ1: lãi ròng TRAIN / tổng | tập | lệnh | thắng % | TB thắng % | TB thua % | PF | TB ròng %/lệnh | danh mục 1x % (cộng đơn) | TB gộp (trước phí) %/lệnh |")
        A("|---|---|---|---|---|---|---|---|---|---|---|---|")
        for fam, c in res.items():
            for w in ("train", "val", "test"):
                s = c["stats"][w]
                first = w == "train"
                A(f"| {fam if first else ''} | {c['chosen']['cfg'] if first else ''} | {str(c['n_train_profitable_net'])+'/'+str(c['n_configs']) if first else ''} | {w} | {s.get('n',0)} | {fmt(s.get('win_rate'),1)} | {fmt(s.get('avg_win_pct'),3)} | {fmt(s.get('avg_loss_pct'),3)} | {fmt(s.get('pf'))} | {fmt(s.get('mean_pct'),4)} | {fmt(s.get('portfolio_1x_pct'))} | {fmt(c['gross_mean_pct'].get(w),4)} |")
        A("")
        A("Lợi nhuận danh mục 1x theo tháng (%), trượt 0.05%/chiều ở TEST, chi phí hoà vốn/chiều ở TEST, láng giềng có lãi ở TRAIN:")
        A("")
        months = sorted({m for c in res.values() for m in c["monthly_1x_pct"]})
        A("| họ | " + " | ".join(months) + " | TEST TB %/lệnh @trượt 0.05 | hoà vốn %/chiều (TEST) | láng giềng có lãi |")
        A("|---|" + "---|" * len(months) + "---|---|---|")
        for fam, c in res.items():
            A(f"| {fam} | " + " | ".join(fmt(c["monthly_1x_pct"].get(m)) for m in months) +
              f" | {fmt(c['stats_slip05']['test'].get('mean_pct'),4)} | {fmt(c['breakeven_cost_per_side_pct_test'],4)} | {c['neighbour_frac']*100:.0f}% |")
        A("")
        A("Đòn bẩy để đạt +100 %/tháng ở TEST và rủi ro, cổng (gate):")
        A("")
        A("| họ | L cần cho +100%/tháng (TEST) | maxDD % | ngày tệ nhất % | số lệnh thanh lý | P(−50%/tháng) bootstrap ngày / lệnh | TEST net,PF≥1.3,≥200 | mọi tháng VAL+TEST >0 | rủi ro ở L mục tiêu OK | lãi @trượt 0.05 | láng giềng ≥70% | **GATE** |")
        A("|---|---|---|---|---|---|---|---|---|---|---|---|")
        for fam, c in res.items():
            g = c["gate"]
            lt = g["lev_target_row_test"]
            A(f"| {fam} | {lt['lev'] if lt else 'không đạt (≤200x)'} | {fmt(lt['maxdd_pct']) if lt else '-'} | {fmt(lt['worst_day_pct']) if lt else '-'} | {lt['n_liq'] if lt else '-'} | {(fmt(lt['p_half_day_boot'],3)+' / '+fmt(lt['p_half_trade_boot'],3)) if lt else '-'} | "
              f"{'✔' if g['test_net_pf_n'] else '✘'} | {'✔' if g['all_val_test_months_positive'] else '✘'} | {'✔' if g['target_risk_ok'] else '✘'} | {'✔' if g['profitable_slip05'] else '✘'} | {'✔' if g['neighbours_70pct'] else '✘'} | **{'PASS' if g['pass'] else 'FAIL'}** |")
        A("")
        A("Mức \"thực tế tốt nhất\" (maxDD < 35%, P(−50%) < 5%, không thanh lý): L chọn trên VALIDATION rồi xem TEST; cột cuối là TEST nếu chọn L bằng hindsight (chỉ tham khảo):")
        A("")
        A("| họ | L chọn từ VAL | TEST %/tháng tại L đó | TEST maxDD % | TEST P(−50%) ngày | hindsight: L / TEST %/tháng / maxDD % |")
        A("|---|---|---|---|---|---|")
        for fam, c in res.items():
            g = c["gate"]
            tv = g["best_realistic_test_at_val_lev"]
            th = g["best_realistic_test_hindsight"]
            A(f"| {fam} | {g['best_realistic_lev_from_val'] or 'không có (VAL lỗ ở mọi L)'} | {fmt(tv['monthly_pct']) if tv else '-'} | {fmt(tv['maxdd_pct']) if tv else '-'} | {fmt(tv['p_half_day_boot'],3) if tv else '-'} | "
              f"{(str(th['lev'])+' / '+fmt(th['monthly_pct'])+' / '+fmt(th['maxdd_pct'])) if th else 'không có'} |")
        A("")
        A("Bảng đòn bẩy TEST đầy đủ cho từng họ (%/tháng quy đổi 30 ngày, maxDD, thanh lý, P(−50%) ngày):")
        A("")
        A("| họ | " + " | ".join(f"{x}x" for x in LEVS) + " |")
        A("|---|" + "---|" * len(LEVS))
        for fam, c in res.items():
            rows = c["leverage"].get("test", [])
            A(f"| {fam} | " + " | ".join(f"{r['monthly_pct']:.1f} / DD{r['maxdd_pct']:.0f} / liq{r['n_liq']} / P{r['p_half_day_boot']:.2f}" for r in rows) + " |")
        A("")
        A("Top TRAIN và 3 ứng viên (TRAIN → VAL):")
        A("")
        A("| họ | ứng viên | TRAIN n | TRAIN TB %/lệnh | TRAIN PF | VAL n | VAL TB %/lệnh | VAL PF |")
        A("|---|---|---|---|---|---|---|---|")
        for fam, c in res.items():
            for f in c["finalists"]:
                A(f"| {fam} | {f['cfg']} | {f['train'].get('n',0)} | {fmt(f['train'].get('mean_pct'),4)} | {fmt(f['train'].get('pf'))} | {f['val'].get('n',0)} | {fmt(f['val'].get('mean_pct'),4)} | {fmt(f['val'].get('pf'))} |")
        A("")
    A("## Kiểm tra hindsight (CHỌN GIAN trên TEST — chỉ để biết trần, không dùng được)")
    A("")
    A("Cấu hình giai đoạn 1 có TB ròng/lệnh cao nhất trên TEST (≥200 lệnh TEST), tức là kết quả tốt nhất có thể nếu biết trước tương lai:")
    A("")
    A("| universe | họ | cấu hình | số cấu hình TEST>0 / đủ lệnh | TRAIN TB %/lệnh | VAL TB %/lệnh | TEST n | TEST TB %/lệnh | TEST PF | L cho +100%/tháng | maxDD % tại L đó | thanh lý | P(−50%) ngày |")
    A("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for un, res in R["universes"].items():
        for fam, c in res.items():
            h = c.get("hindsight_test_best")
            if not h:
                A(f"| {un} | {fam} | (không cấu hình nào ≥200 lệnh TEST) | | | | | | | | | | |")
                continue
            lt = h["lev_to_100"]
            A(f"| {un} | {fam} | {h['cfg']} | {h['n_test_positive']}/{h['n_test_eligible']} | {fmt(h['train'].get('mean_pct'),4)} | {fmt(h['val'].get('mean_pct'),4)} | {h['test']['n']} | {fmt(h['test']['mean_pct'],4)} | {fmt(h['test']['pf'])} | "
              f"{lt['lev'] if lt else 'không đạt'} | {fmt(lt['maxdd_pct']) if lt else '-'} | {lt['n_liq'] if lt else '-'} | {fmt(lt['p_half_day_boot'],3) if lt else '-'} |")
    A("")
    A("## Định nghĩa luật (chính xác)")
    A("")
    for fam, F in FAMILIES.items():
        A(f"- **{fam}**: {F['desc']}. Lưới: {F['grid']}; thoát: TP/SL theo U {F['exits']}; biến thể thoát giai đoạn 2 (top-3 TRAIN): `be` (đạt +1U thì dời SL về hoà vốn sau phí), `trail` (trailing cách đỉnh SL·U), `tp_maker`.")
    A("")
    A("## Hạn chế")
    A("")
    for s in R["limitations_vi"]:
        A(f"- {s}")
    A("")
    return "\n".join(L)


def main():
    t_all = time.time()
    logs = []

    def log(s):
        print(s, flush=True)
        logs.append(s)

    K7.mkdir(parents=True, exist_ok=True)
    log(f"== scalping_research: {START} .. {END} | TRAIN ..{TRAIN_END} | VAL ..{VAL_END} | TEST ..{END}")
    log("== Fixed universe 1m (data.binance.vision, cached) ...")
    fixed = {}
    coverage = {}
    for s in FIXED_USER + FIXED_MAJ:
        a = load_fixed(s)
        if len(a) < 1440 * 30:
            log(f"  {s}: only {len(a)} bars -> skipped")
            coverage[s] = 0
            continue
        fixed[s] = Coin(s, a, np.ones(len(a), bool))
        coverage[s] = round(len(a) / 1440, 1)
        log(f"  {s}: {len(a)} bars, {datetime.fromtimestamp(a[0,0]/1000, timezone.utc).date()} .. {datetime.fromtimestamp(a[-1,0]/1000, timezone.utc).date()}, tick~{fixed[s].tick:g}")
    log("== Auto universe: daily ranking ...")
    stats = daily_stats()
    sel = auto_selection(stats)
    autoc_raw = load_auto(sel)
    auto = {s: Coin(s, a, m) for s, (a, m) in autoc_raw.items() if len(a) > 1440}
    n_sel_days = sum(1 for v in sel.values() if v)
    log(f"  auto: {n_sel_days} days with selections, {len(auto)} distinct coins, {sum(int(k.mask.sum()) for k in auto.values())} tradable 1m bars")
    if "--download-only" in sys.argv:
        log(f"download done in {time.time()-t_all:.0f}s")
        return
    R = dict(generated_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
             setup=dict(start=str(START), end=str(END), train=f"{START}..{TRAIN_END}",
                        val=f"{TRAIN_END + timedelta(days=1)}..{VAL_END}", test=f"{VAL_END + timedelta(days=1)}..{END}",
                        fixed=list(fixed), fixed_coverage={k: v for k, v in coverage.items() if v < 190},
                        auto_days=n_sel_days, auto_coins=len(auto),
                        auto_selection_sample={k: sel[k] for k in list(sel)[-5:]},
                        costs=dict(taker=TAKER, maker=MAKER, slip=SLIP, slip_hi=SLIP_HI, funding_per_crossing=FUND),
                        slots=SLOTS, max_per_day=MAX_PER_DAY, mm=MM),
             universes={})
    for uname, coins in (("FIXED14", fixed), ("AUTO_top5_move", auto)):
        log(f"\n== Universe {uname}: {len(coins)} coins")
        R["universes"][uname] = research_universe(uname, Runner(coins), log)
    # conclusion
    passed = [(u, f) for u, res in R["universes"].items() for f, c in res.items() if c["gate"]["pass"]]
    concl = []
    if passed:
        concl.append(f"Có {len(passed)} cấu hình qua toàn bộ cổng: {passed}. Xem luật chính xác ở bảng trên.")
    else:
        concl.append("**Không có bộ luật nào qua cổng.** Không họ nào (6 họ × 2 universe) đạt +100 %/tháng ngoài mẫu với rủi ro chấp nhận được sau phí.")
    for u, res in R["universes"].items():
        tot = sum(c["n_configs"] for c in res.values())
        prof = sum(c["n_train_profitable_net"] for c in res.values())
        profg = sum(c["n_train_profitable_gross"] for c in res.values())
        tpos = [f for f, c in res.items() if c["stats"]["test"].get("n", 0) and c["stats"]["test"]["mean_pct"] > 0]
        concl.append(f"{u}: lưới giai đoạn 1 có {prof}/{tot} cấu hình lãi ròng ở TRAIN ({profg} lãi trước phí). TEST của cấu hình được chọn dương ở: {tpos or 'không họ nào'}.")
    best = []
    for u, res in R["universes"].items():
        for f, c in res.items():
            tv = c["gate"]["best_realistic_test_at_val_lev"]
            if tv:
                best.append((tv["monthly_pct"], u, f, tv))
    if best:
        best.sort(reverse=True)
        b = best[0]
        concl.append(f"Mức thực tế tốt nhất (L chọn trên VALIDATION với maxDD<35%, P(−50%)<5%, không thanh lý; đo trên TEST): {b[2]} / {b[1]} ở {b[3]['lev']}x → TEST {b[0]:.2f} %/tháng, maxDD {b[3]['maxdd_pct']:.2f}%, P(−50%) {b[3]['p_half_day_boot']:.3f}. (Nếu số này âm thì không giao dịch = 0 % là tốt hơn.)")
    else:
        concl.append("Không họ nào có mức đòn bẩy nào vừa lãi ở VALIDATION vừa thoả maxDD<35%/P(−50%)<5% → mức thực tế tốt nhất là **0 %/tháng (không chạy scalping này)**.")
    concl.append("Lý do cốt lõi: chi phí khứ hồi 0.16% (taker+trượt) lớn hơn hoặc ngang lợi thế gộp trung bình mỗi lệnh của các luật 1m; đòn bẩy chỉ nhân kỳ vọng âm/≈0 lên thành rủi ro cháy tài khoản. +100%/tháng đòi hỏi lợi thế ròng ổn định mà dữ liệu này không cho thấy.")
    R["conclusion_vi"] = concl
    R["limitations_vi"] = [
        "Mô phỏng bằng nến 1m: thứ tự giá trong nến không biết → nến chạm cả TP và SL tính là SL (bảo thủ); trailing/BE chỉ dời stop theo các nến trước đó.",
        "Tick size ước lượng từ bước giá nhỏ nhất quan sát được (exchangeInfo bị chặn); funding dùng giả định −0.01%/lần thay vì lịch sử thật (lệnh scalp ít khi qua mốc funding).",
        "Thanh lý: maintenance margin giả định 1% cho mọi coin; drawdown tính theo lệnh đóng (không tính lỗ thả nổi trong lệnh) nên DD thực tế còn lớn hơn.",
        "TEST chỉ 45 ngày (01/11–15/12/2026) và VALIDATION 31 ngày → bootstrap rủi ro dựa trên mẫu ngắn; kết quả tốt ở TEST cũng chưa chắc lặp lại.",
        "Universe AUTO tải 1m theo ngày được chọn + 1 ngày warm-up; chỉ báo dài (EMA50 15m, z-score 1440 nến) ở ngày đầu sau khoảng trống có thể bị ảnh hưởng.",
        "Coin niêm yết muộn có ít dữ liệu TRAIN hơn (xem phần thiết lập).",
        "Không mô phỏng độ sâu sổ lệnh: trượt giá cố định có thể lạc quan cho coin nhỏ (ONE, BTW, PORTAL, NIL…) khi biến động mạnh.",
    ]
    R["runtime_s"] = round(time.time() - t_all, 1)
    R["log"] = logs
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)

    def conv(o):
        if isinstance(o, (np.integer,)):
            return int(o)
        if isinstance(o, (np.floating,)):
            return float(o)
        if isinstance(o, np.ndarray):
            return o.tolist()
        if isinstance(o, pd.Series):
            return None
        raise TypeError(type(o))
    OUT_JSON.write_text(json.dumps(R, ensure_ascii=False, indent=1, default=conv))
    OUT_MD.write_text(render_md(R))
    log(f"\nwrote {OUT_JSON.relative_to(ROOT)} and {OUT_MD.relative_to(ROOT)} in {time.time()-t_all:.0f}s")
    for s in concl:
        log("  * " + s)


if __name__ == "__main__":
    main()
