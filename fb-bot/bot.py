"""Bot đăng bài crypto hằng ngày lên Facebook Page "Nhật ký Trade crypto".

Chạy:
  python bot.py            # tạo bài + chart vào output/<ngày>/, KHÔNG đăng
  python bot.py --publish  # tạo bài và đăng lên Page (mỗi ngày tối đa 1 lần)
"""
import argparse
import datetime as dt
import json
import logging
import os
import sys
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402
import requests  # noqa: E402

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output"
GRAPH = "https://graph.facebook.com/v21.0"
BINANCE = "https://data-api.binance.vision/api/v3"  # api.binance.com bị chặn ở VN
GEMINI_MODELS = ["gemini-3.5-flash", "gemini-3.8-flash", "gemini-flash-latest"]
WATCH = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
NEWS_FEEDS_VI = [
    "https://news.google.com/rss/search?q=bitcoin+OR+ethereum+OR+crypto+OR+%22ti%E1%BB%81n+m%C3%A3+h%C3%B3a%22+OR+%22ti%E1%BB%81n+%E1%BA%A3o%22+when:1d&hl=vi&gl=VN&ceid=VN:vi",
    "https://news.google.com/rss/search?q=bitcoin+when:2d&hl=vi&gl=VN&ceid=VN:vi",
]
CRYPTO_WORDS = ("bitcoin", "btc", "ethereum", "eth", "crypto", "tiền mã hóa", "tiền ảo", "tiền số", "blockchain", "stablecoin", "altcoin", "binance", "etf", "solana", "token", "fed")
NEWS_FEEDS = [
    "https://news.google.com/rss/search?q=bitcoin+OR+crypto+when:1d&hl=en-US&gl=US&ceid=US:en",
    "https://decrypt.co/feed",
]
PAGE_NAME = "Nhật ký Trade crypto"
TRADING_BOT_DIR = Path(__file__).resolve().parent.parent / "trading-bot"


log = logging.getLogger("bot")
SPOKEN_STYLE = """LỜI ĐỌC (các trường *_say) PHẢI như người Việt nói chuyện thật, KHÔNG như AI hay MC:
- Ngay sau câu đọc ngày (bot tự thêm), câu đầu tiên vào THẲNG sự việc: ai, làm gì, con số bao nhiêu. Không câu dẫn, không úp mở, không giới thiệu.
- Cấm: "anh em cần biết", "xem hết", "điều này sẽ khiến", "chuyện gì đang xảy ra", "hôm nay mình sẽ", "cùng điểm qua", "đừng bỏ lỡ", "bạn có tin không", "bất ngờ chưa", "lưu ý rằng", "đáng chú ý là", "bên cạnh đó", "tóm lại", "có thể thấy", "trong bối cảnh", "không chỉ... mà còn".
- Mỗi câu 6-14 từ, nói chuyện đời thường, dùng "giá", "bán", "mua", "kéo", "rớt" thay vì từ văn viết. Không lặp ý, không bình luận sáo rỗng, không khuyên chung chung.
- KHÔNG lặp lại số hoặc ý đã nói ở cảnh trước (hook đã nêu sự việc thì cảnh sau kể chi tiết thêm, không nhắc lại nguyên văn). Không đọc dấu trừ/cộng, nói "giảm"/"tăng".
- Độ dài: hook_say ≤ 18 từ, mỗi cảnh còn lại ≤ 28 từ, cta_say ≤ 8 từ, tổng ≤ 130 từ. Nói gọn, dừng khi hết ý, không vòng vo.
- Mỗi cảnh chỉ nói thông tin mới, có tên/số cụ thể lấy từ dữ liệu. Không có thì nói ngắn, đừng độn câu."""
SPOKEN_BANNED = ("anh em cần biết", "xem hết", "sẽ khiến", "chuyện gì đang xảy ra", "hôm nay mình sẽ", "cùng điểm qua", "đừng bỏ lỡ",
                 "bạn có tin", "bất ngờ chưa", "lưu ý rằng", "đáng chú ý là", "bên cạnh đó", "tóm lại", "có thể thấy", "trong bối cảnh", "không chỉ")
SPOKEN_MAX_WORDS = 130  # tổng lời đọc của 1 video, ~45-50 giây
def spoken_too_long(say_texts: list[str]) -> bool:
    return sum(len(t.split()) for t in say_texts) > SPOKEN_MAX_WORDS
def spoken_repeats(a: str, b: str) -> bool:
    """True nếu câu b lặp phần lớn từ của câu a (cảnh sau nhắc lại nguyên cảnh trước)."""
    wa, wb = set(a.lower().split()), set(b.lower().split())
    return bool(wa and wb) and len(wa & wb) / min(len(wa), len(wb)) > 0.55
def spoken_filler(say_texts: list[str]) -> str | None:
    """Trả về cụm sáo rỗng đầu tiên tìm thấy trong lời đọc, hoặc None."""
    low = " ".join(say_texts).lower()
    return next((p for p in SPOKEN_BANNED if p in low), None)
# Chạy `python bot.py` thì module này là __main__; cards/video/breaking lại `import bot`. Đăng ký alias để không
# nạp nhầm trading-bot/bot.py (file đó khóa single-instance và sys.exit khi bot trading đang chạy).
if __name__ == "__main__":
    sys.modules.setdefault("bot", sys.modules[__name__])


# ---------- config ----------
def load_env(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("'\"")
    return env


def config() -> dict:
    cfg = load_env(ROOT / ".env")
    if not cfg.get("GOOGLE_API_KEY"):
        cfg["GOOGLE_API_KEY"] = load_env(ROOT.parent / "TradingAgents-main" / ".env").get("GOOGLE_API_KEY", "")
    for k in ("GOOGLE_API_KEY", "GROQ_API_KEY"):
        if not cfg.get(k):
            cfg[k] = load_env(ROOT.parent / "TradingAgents-main" / ".env").get(k, "")
    cfg.update({k: v for k, v in os.environ.items() if k.startswith(("FB_", "GOOGLE_", "GROQ_"))})
    return cfg


# ---------- market data ----------
def klines(symbol: str, interval: str, limit: int = 250) -> pd.DataFrame:
    r = requests.get(f"{BINANCE}/klines", params={"symbol": symbol, "interval": interval, "limit": limit}, timeout=20)
    r.raise_for_status()
    df = pd.DataFrame(r.json()).iloc[:, :6]
    df.columns = ["t", "open", "high", "low", "close", "volume"]
    df = df.astype(float)
    df["t"] = pd.to_datetime(df["t"], unit="ms", utc=True).dt.tz_convert("Asia/Ho_Chi_Minh")
    return df.set_index("t")


def tickers() -> list[dict]:
    r = requests.get(f"{BINANCE}/ticker/24hr", params={"symbols": json.dumps(WATCH, separators=(",", ":"))}, timeout=20)
    r.raise_for_status()
    return [
        {"symbol": t["symbol"].replace("USDT", ""), "price": float(t["lastPrice"]), "change_24h": round(float(t["priceChangePercent"]), 2)}
        for t in r.json()
    ]


def fear_greed() -> dict:
    try:
        d = requests.get("https://api.alternative.me/fng/", timeout=15).json()["data"][0]
        return {"value": int(d["value"]), "label": d["value_classification"]}
    except Exception as e:  # không quan trọng, thiếu cũng được
        log.warning("fear&greed lỗi: %s", e)
        return {}


def news(limit: int = 8, feeds: list[str] | None = None) -> list[dict]:
    items, seen = [], set()
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=30)
    for url in feeds or NEWS_FEEDS:
        try:
            root = ET.fromstring(requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"}).content)
        except Exception as e:
            log.warning("RSS lỗi %s: %s", url, e)
            continue
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            try:
                when = parsedate_to_datetime(it.findtext("pubDate"))
            except Exception:
                when = None
            key = title.lower()[:60]
            if not title or key in seen or (when and when < cutoff):
                continue
            seen.add(key)
            source = (it.findtext("source") or url.split("/")[2]).strip()
            if title.endswith(" - " + source):
                title = title[: -len(source) - 3].strip()
            items.append({"title": title, "source": source})
    return items[:limit]


def macro(cfg: dict, days: int = 7, limit: int = 5) -> dict:
    """Lịch vĩ mô Mỹ lấy từ dashboard trading-bot (/api/macro-calendar, cùng server)."""
    base = cfg.get("MACRO_API", "http://127.0.0.1:5555")
    try:
        s = requests.Session()
        s.post(f"{base}/login", data={"password": cfg.get("FB_WEB_PASSWORD", "")}, timeout=10)
        events = s.get(f"{base}/api/macro-calendar", timeout=20).json().get("events", [])
    except Exception as e:
        log.warning("Lịch vĩ mô lỗi: %s", e)
        return {}
    now = dt.datetime.now(dt.timezone.utc)
    upcoming, released = [], []
    for e in events:
        try:
            t = dt.datetime.fromisoformat(e["scheduled_at_utc"].replace("Z", "+00:00"))
            vn = dt.datetime.fromisoformat(e["scheduled_at_vn"])
        except Exception:
            continue
        sc = e.get("scenarios") or {}
        item = {
            "time_vn": f"{WEEKDAYS_SHORT[vn.weekday()]} {vn:%d/%m %H:%M}",
            "name": e.get("short_title") or e.get("title"),
            "impact": e.get("impact"),
            "forecast": e.get("forecast"),
            "previous": e.get("previous"),
            "actual": e.get("actual"),
            "if_higher_btc": (sc.get("higher") or {}).get("btc_direction"),
        }
        if now <= t <= now + dt.timedelta(days=days):
            upcoming.append((t, item))
        elif now - dt.timedelta(hours=30) <= t < now and e.get("actual"):
            released.append((t, item))
    pick = lambda xs: [i for _, i in sorted(xs, key=lambda x: x[0])][:limit]  # noqa: E731
    return {"upcoming": pick(upcoming), "released": pick(released)}


def macro_lines(m: dict) -> list[str]:
    if not m or not (m.get("upcoming") or m.get("released")):
        return []
    imp = {"HIGH": "🔴", "MEDIUM": "🟠"}
    effect = {"BEARISH": "📉 xấu cho BTC", "BULLISH": "📈 tốt cho BTC"}
    out = [LINE, "🌍 LỊCH VĨ MÔ MỸ (giờ VN)"]
    for e in m.get("released", []):
        out.append(f"✅ {e['time_vn']} · {e['name']}: thực tế {e['actual']} (dự báo {e['forecast'] or '-'}, kỳ trước {e['previous'] or '-'})")
    for e in m.get("upcoming", []):
        line = f"{imp.get(e['impact'], '🟡')} {e['time_vn']} · {e['name']}"
        if e.get("forecast") or e.get("previous"):
            line += f" · dự báo {e['forecast'] or '-'} | kỳ trước {e['previous'] or '-'}"
        out.append(line)
        if e.get("if_higher_btc") in effect:
            out.append(f"   ↳ Cao hơn dự báo thường {effect[e['if_higher_btc']]}")
    return out


# ---------- analysis ----------
def rsi(s: pd.Series, n: int = 14) -> pd.Series:
    d = s.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn)


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    pc = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def pivots(df: pd.DataFrame, w: int = 5, lookback: int = 150) -> tuple[list[float], list[float]]:
    d = df.tail(lookback)
    lows = [d["low"].iloc[i] for i in range(w, len(d) - w) if d["low"].iloc[i] == d["low"].iloc[i - w : i + w + 1].min()]
    highs = [d["high"].iloc[i] for i in range(w, len(d) - w) if d["high"].iloc[i] == d["high"].iloc[i - w : i + w + 1].max()]
    return lows, highs


def cluster(levels: list[float], tol: float) -> list[float]:
    out: list[list[float]] = []
    for lv in sorted(levels):
        if out and lv - out[-1][-1] <= tol:
            out[-1].append(lv)
        else:
            out.append([lv])
    return [sum(c) / len(c) for c in out]


def analyze(df: pd.DataFrame) -> dict:
    c = df["close"]
    df = df.assign(ema20=c.ewm(span=20).mean(), ema50=c.ewm(span=50).mean(), ema200=c.ewm(span=200).mean(), rsi=rsi(c), atr=atr(df))
    last = df.iloc[-1]
    price, a = last["close"], last["atr"]
    lows, highs = pivots(df)
    levels = cluster(lows + highs, tol=a * 0.8)
    sup = sorted([lv for lv in levels if lv < price - a * 0.3], reverse=True)
    res = sorted([lv for lv in levels if lv > price + a * 0.3])
    sup = sup or [df["low"].tail(60).min()]
    res = res or [df["high"].tail(60).max()]

    if price > last["ema50"] > last["ema200"]:
        trend = "tăng"
    elif price < last["ema50"] < last["ema200"]:
        trend = "giảm"
    else:
        trend = "đi ngang"

    def plan(side: str) -> dict:
        if side == "long":
            lv = sup[0]
            entry = (lv, lv + a * 0.4)
            sl = lv - a * 1.2
            tps = res[:2] if len(res) >= 2 else [res[0], res[0] + 2 * a]
            risk = entry[1] - sl
            reward = tps[0] - entry[1]
        else:
            lv = res[0]
            entry = (lv - a * 0.4, lv)
            sl = lv + a * 1.2
            tps = sup[:2] if len(sup) >= 2 else [sup[0], sup[0] - 2 * a]
            risk = sl - entry[0]
            reward = entry[0] - tps[0]
        return {
            "side": side,
            "entry_from": round(min(entry)),
            "entry_to": round(max(entry)),
            "stop_loss": round(sl),
            "tp1": round(tps[0]),
            "tp2": round(tps[1]),
            "rr_tp1": round(reward / risk, 2) if risk > 0 else None,
        }

    main = "short" if trend == "giảm" else "long"
    return {
        "df": df,
        "price": round(price),
        "trend_4h": trend,
        "rsi_4h": round(last["rsi"], 1),
        "ema50_4h": round(last["ema50"]),
        "ema200_4h": round(last["ema200"]),
        "atr_4h": round(a),
        "supports": [round(x) for x in sup[:3]],
        "resistances": [round(x) for x in res[:3]],
        "main_plan": plan(main),
        "alt_plan": plan("short" if main == "long" else "long"),
    }


class _PublicFutures:
    """Bản chỉ-đọc của exchange cho Auto Liq Zone: lấy nến/giá Binance Futures public, không đặt lệnh."""

    def get_klines(self, symbol: str, interval: str, limit: int = 200) -> list:
        r = requests.get("https://fapi.binance.com/fapi/v1/klines", params={"symbol": symbol, "interval": interval, "limit": limit}, timeout=20)
        r.raise_for_status()
        return r.json()

    def get_mark_price(self, symbol: str) -> float:
        r = requests.get("https://fapi.binance.com/fapi/v1/premiumIndex", params={"symbol": symbol}, timeout=20)
        r.raise_for_status()
        return float(r.json()["markPrice"])


def liq_plan(trend: str, symbol: str = "BTCUSDT") -> dict | None:
    """Entry/SL/TP lấy THẲNG từ code Auto Liq Zone của trading-bot (auto_liq_zone_orders.py + config.py),
    nên trading-bot đổi thông số/cách tính SL-TP thì bài đăng tự đổi theo. Dữ liệu lấy mới mỗi lần chạy.
    Phần chọn vùng giống AutoLiqZoneOrderService._calculate_and_reprice:
    LONG = vùng thấp nhất dưới giá, SHORT = vùng cao nhất trên giá, sau khi lọc theo LIQUIDITY_THRESHOLD."""
    try:
        if str(TRADING_BOT_DIR) not in sys.path:
            sys.path.append(str(TRADING_BOT_DIR))
        import auto_liq_zone_orders as alz
        import config as tb_config
        from types import SimpleNamespace

        svc = SimpleNamespace(exchange=_PublicFutures(), config=tb_config)
        mark = float(svc.exchange.get_mark_price(symbol))
        zones = alz.calc_liq_zones_from_oi(symbol, period="5m", lookback=144)
        low, high = alz.AutoLiqZoneOrderService._chart_frame(svc, symbol, mark)
        threshold = alz.LIQUIDITY_THRESHOLD
        sl_tp = lambda side, e: alz.AutoLiqZoneOrderService._calculate_sl_tp(svc, symbol, side.upper(), e)  # noqa: E731
        a15 = float(alz.calculate_atr(*[alz._klines_to_df(svc.exchange.get_klines(symbol, "15m", 20))[c] for c in ("high", "low", "close")], 14).iloc[-1])
    except Exception as e:
        log.warning("Tính vùng thanh lý lỗi, dùng EMA/hỗ trợ: %s", e)
        return None
    above = [(float(p), float(u)) for p, u in zones.items() if mark < float(p) <= high and u > 0]
    below = [(float(p), float(u)) for p, u in zones.items() if low <= float(p) < mark and u > 0]
    if above:
        cut = max(u for _, u in above) * threshold
        above = [z for z in above if z[1] >= cut]
    if below:
        cut = max(u for _, u in below) * threshold
        below = [z for z in below if z[1] >= cut]
    if not above or not below:
        log.warning("Không đủ vùng thanh lý 2 phía, dùng EMA/hỗ trợ")
        return None
    short_z = max(above, key=lambda z: z[0])
    long_z = min(below, key=lambda z: z[0])

    def plan(side: str, z: tuple[float, float]) -> dict:
        e = z[0]
        sl, tp = sl_tp(side, e)
        tp1 = (e + tp) / 2  # TP1 chỉ dùng cho bài đăng (chốt bớt); TP2 = TP của bot
        return {
            "side": side,
            "entry_from": round(e),
            "entry_to": round(e),
            "stop_loss": round(sl),
            "tp1": round(tp1),
            "tp2": round(tp),
            "rr_tp1": round(abs(tp1 - e) / abs(e - sl), 2),
            "liq_usd_m": round(z[1] / 1e6, 1),
            "distance_pct": round(abs(e - mark) / mark * 100, 2),
        }

    main = "short" if trend == "giảm" else "long"
    plans = {"long": plan("long", long_z), "short": plan("short", short_z)}
    strongest = sorted(above + below, key=lambda z: -z[1])[:4]
    return {
        "method": "liquidation_zone",
        "mark": round(mark),
        "atr_15m": round(a15),
        "main_plan": plans[main],
        "alt_plan": plans["short" if main == "long" else "long"],
        "liq_zones": [{"price": round(p), "usd_m": round(u / 1e6, 1), "side": "trên" if p > mark else "dưới"} for p, u in strongest],
    }


# ---------- chart ----------
def chart(a: dict, path: Path) -> None:
    df = a["df"].tail(120)
    plt.style.use("dark_background")
    fig, ax = plt.subplots(figsize=(12, 6.75), dpi=110)
    x = range(len(df))
    up = df["close"] >= df["open"]
    w = 0.6
    for i, (_, r) in zip(x, df.iterrows()):
        col = "#26a69a" if r["close"] >= r["open"] else "#ef5350"
        ax.vlines(i, r["low"], r["high"], color=col, lw=1)
        ax.add_patch(plt.Rectangle((i - w / 2, min(r["open"], r["close"])), w, max(abs(r["close"] - r["open"]), 1e-9), color=col))
    ax.plot(x, df["ema50"], color="#ffb74d", lw=1.3, label="EMA50")
    ax.plot(x, df["ema200"], color="#64b5f6", lw=1.3, label="EMA200")
    for s in a["supports"][:2]:
        ax.axhline(s, color="#26a69a", ls="--", lw=0.9, alpha=0.8)
        ax.text(len(df) + 1, s, f"S {s:,}", color="#26a69a", va="center", fontsize=9)
    for r in a["resistances"][:2]:
        ax.axhline(r, color="#ef5350", ls="--", lw=0.9, alpha=0.8)
        ax.text(len(df) + 1, r, f"R {r:,}", color="#ef5350", va="center", fontsize=9)
    p = a["main_plan"]
    if p["entry_from"] == p["entry_to"]:
        ax.axhline(p["entry_from"], color="#ffee58", lw=1.8, label=f"Entry {p['side'].upper()} {p['entry_from']:,}")
        ax.axhline(p["stop_loss"], color="#ef5350", lw=1, ls=":", label=f"SL {p['stop_loss']:,}")
        ax.axhline(p["tp2"], color="#26a69a", lw=1, ls=":", label=f"TP {p['tp2']:,}")
        for side in (("trên",) if p["side"] == "short" else ("dưới",)):
            zs = [z for z in a.get("liq_zones", []) if z["side"] == side]
            if zs:
                lo, hi = min(z["price"] for z in zs), max(z["price"] for z in zs)
                pad = max(a.get("atr_15m", 50), (hi - lo) * 0.1)
                ax.axhspan(lo - pad, hi + pad, color="#ffa726", alpha=0.22)
                ax.text(2, hi + pad, f"Vùng thanh lý dày ~${sum(z['usd_m'] for z in zs):.1f}M", color="#ffa726", va="bottom", fontsize=9)
    else:
        ax.axhspan(p["entry_from"], p["entry_to"], color="#ffee58", alpha=0.18, label=f"Vùng entry {p['side'].upper()}")
    ticks = list(range(0, len(df), 20))
    ax.set_xticks(ticks, [df.index[i].strftime("%d/%m") for i in ticks])
    ax.set_xlim(-2, len(df) + 10)
    ax.grid(alpha=0.12)
    ax.legend(loc="upper left", fontsize=9)
    ax.set_title(f"BTC/USDT khung 4H  ·  {dt.datetime.now():%d/%m/%Y}  ·  giá {a['price']:,}", fontsize=13, loc="left")
    fig.text(0.99, 0.01, PAGE_NAME, ha="right", va="bottom", fontsize=10, alpha=0.5)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    _ = up


# ---------- writing ----------
WEEKDAYS_SHORT = ["T2", "T3", "T4", "T5", "T6", "T7", "CN"]
WEEKDAYS = ["Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật"]
LINE = "━━━━━━━━━━━━━━━"


ANGLES = [
    "kể như một câu chuyện có nhân vật (cá voi, Fed, trader nhỏ lẻ...)",
    "mở bằng 1 câu hỏi khiến người đọc phải dừng lại",
    "mở bằng 1 con số gây bất ngờ trong dữ liệu",
    "so sánh với một chuyện đời thường dễ hiểu",
    "cảnh báo thẳng thắn điều anh em dễ làm sai hôm nay",
    "kiểu 'điều ít ai để ý' trong tin hôm nay",
    "giọng nhật ký trade: hôm nay mình nhìn thị trường thế này",
    "đối lập 2 phe: phe mua nghĩ gì, phe bán nghĩ gì",
    "3 điều cần biết, đi thẳng vào trọng tâm",
    "mở bằng phản ứng cảm xúc của thị trường (sợ hãi / hưng phấn) rồi giải thích",
]
STATE_FILE = OUT / "state.json"


def _state() -> dict:
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}


def freshness(kind: str) -> tuple[str, str]:
    """Đoạn yêu cầu thêm vào prompt: chọn góc kể chưa dùng gần đây + danh sách câu mở đầu cần tránh."""
    st = _state().get("fresh", {}).get(kind, {})
    used = st.get("angles", [])[-5:]
    import random

    angle = random.choice([a for a in ANGLES if a not in used] or ANGLES)
    opens = "\n".join("- " + o for o in st.get("openings", [])[-12:]) or "(chưa có)"
    return (f"\nYÊU CẦU MỚI MẺ (bắt buộc): bài này viết theo góc: {angle}. "
            f"Câu mở đầu phải KHÁC HẲN các câu đã dùng gần đây:\n{opens}\n"), angle


def remember_fresh(kind: str, angle: str, text: str) -> None:
    st = _state()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith(("📅", "🚨"))]
    f = st.setdefault("fresh", {}).setdefault(kind, {})
    f.setdefault("angles", []).append(angle)
    f["angles"] = f["angles"][-20:]
    if lines:
        f.setdefault("openings", []).append(lines[0][:140])
        f["openings"] = f["openings"][-30:]
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1))


def full_date(when: dt.datetime | None = None, time: bool = True) -> str:
    """'Thứ Hai, 01/12/2026 · 09:22' (giờ VN)."""
    w = when or dt.datetime.now()
    return f"{WEEKDAYS[w.weekday()]}, {w:%d/%m/%Y}" + (f" · {w:%H:%M}" if time else "")


def date_header() -> str:
    now = dt.datetime.now()
    buoi = "☀️ BẢN TIN CRYPTO SÁNG" if now.hour < 11 else "🌤️ BẢN TIN CRYPTO TRƯA" if now.hour < 14 else "🌇 BẢN TIN CRYPTO CHIỀU" if now.hour < 18 else "🌙 BẢN TIN CRYPTO TỐI"
    return f"📅 {WEEKDAYS[now.weekday()]}, {now:%d/%m/%Y} · {now:%H:%M}  ·  {buoi}"


def dot(pct: float) -> str:
    return "🟢" if pct > 0 else "🔴" if pct < 0 else "⚪"


def side_label(s: str) -> str:
    return "🟢 LONG (Mua)" if s == "long" else "🔴 SHORT (Bán)"


PROMPT = """Bạn là admin Facebook Page "{page}" chuyên chia sẻ tin crypto và nhật ký trade, viết tiếng Việt tự nhiên, gần gũi, xưng "mình", gọi người đọc là "anh em".
Viết 1 bài đăng Facebook hôm nay ({date}) từ DỮ LIỆU bên dưới. Bài phải SINH ĐỘNG, NHIỀU EMOJI MÀU SẮC, dễ đọc lướt trên điện thoại.
KHÔNG viết dòng ngày tháng ở đầu bài (hệ thống tự chèn). Bắt đầu luôn bằng câu hook.

Bố cục bắt buộc (giữa các mục có 1 dòng "{line}"):
1. 1-2 câu hook ngắn về thị trường hôm nay, có emoji (🔥 🚀 📉 😱 👀 ...). Nếu có chỉ số Fear & Greed thì nhắc kèm: 😱 sợ hãi / 😐 trung lập / 🤑 tham lam.
2. "💰 GIÁ HÔM NAY": mỗi coin 1 dòng theo dạng: 🟢 BTC: $59,637 (+0.15%) — dùng 🟢 khi tăng, 🔴 khi giảm. Thêm icon riêng cho coin nếu hợp (₿ cho BTC, Ξ cho ETH...).
3. "📰 TIN NÓNG 24H": 3-4 tin (lấy từ news và news_vi, viết HOÀN TOÀN bằng tiếng Việt, không để nguyên tiêu đề tiếng Anh), mỗi tin bắt đầu bằng 1 emoji hợp nội dung (🏛️ chính sách, 🏦 tổ chức/quỹ, ⚠️ rủi ro/hack, 🚀 tin tốt, 📉 tin xấu...), tự viết lại bằng tiếng Việt + 1 ý nhận định ngắn sau dấu 👉. Không dịch nguyên văn, không bịa thêm chi tiết ngoài tiêu đề.
3b. Nếu DỮ LIỆU có "macro": mục "🌍 LỊCH VĨ MÔ MỸ (giờ VN)". Sự kiện đã ra (released) ghi ✅ kèm số thực tế so với dự báo và 1 ý nhận định. Sự kiện sắp tới (upcoming) mỗi dòng: 🔴 (HIGH) hoặc 🟠 (MEDIUM) + giờ VN + tên + dự báo/kỳ trước, rồi nói ngắn nếu cao hơn dự báo thì thường tốt/xấu cho BTC (theo if_higher_btc: BEARISH = xấu, BULLISH = tốt). Dùng đúng giờ và số liệu, không bịa. Nhắc anh em cẩn thận biến động quanh giờ ra tin HIGH.
4. "🎯 KẾ HOẠCH BTC (KHUNG 4H)": dòng "📈 Xu hướng: ... | 📊 RSI: ...", rồi CHỈ 1 kèo duy nhất theo xu hướng (main_plan), viết dạng:
   🟢 LONG (Mua) hoặc 🔴 SHORT (Bán) — theo xu hướng <tăng/giảm/đi ngang>
   🎯 Entry: ... – ...
   🛑 Stop loss: ...
   ✅ TP1: ...  |  🏆 TP2: ...
   DÙNG ĐÚNG Y CÁC CON SỐ trong dữ liệu, không tự tính lại, không làm tròn khác đi.
   KHÔNG viết kèo ngược chiều, không có "kịch bản phụ". Nói 1 câu vì sao chọn LONG/SHORT (dựa vào xu hướng EMA và RSI).
   Nếu btc.method = "liquidation_zone": tiêu đề mục là "🎯 KẾ HOẠCH BTC (THEO VÙNG THANH LÝ 12H)". Entry là 1 mức giá (lệnh limit chờ ở vùng thanh lý, nếu entry_from = entry_to thì chỉ ghi 1 số). Thêm dòng "💧 Vùng thanh lý ~$<liq_usd_m>M, cách giá <distance_pct>%". Giải thích 1 câu ngắn: giá hay bị hút về vùng thanh lý dày rồi bật lại, nên chờ giá chạm vùng mới vào. TP1 là chốt bớt 1 phần.
5. "🛡️ " + 1 câu nhắc quản lý vốn (không vào quá 1-2% tài khoản mỗi lệnh).
6. Dòng: "⚠️ Bài viết chỉ là góc nhìn cá nhân, không phải lời khuyên đầu tư. Tự chịu trách nhiệm với quyết định của mình."
7. 5-7 hashtag (#Bitcoin #BTC #Crypto #NhatKyTrade ...).

Quy tắc khác:
- KHÔNG đặt câu hỏi kêu gọi bình luận, không dùng 👇💬.
- KHÔNG hứa hẹn lợi nhuận ("chắc chắn", "x10", "kèo thơm 100%"), không kêu gọi nạp tiền, không link.
- Số có dấu phẩy ngăn cách hàng nghìn (ví dụ 61,584), giá có ký hiệu $.
- Tối đa khoảng 2000 ký tự. Chỉ trả về nội dung bài, không giải thích, không dùng markdown (** hay # tiêu đề).

DỮ LIỆU:
{data}
"""


ODD_CHARS = str.maketrans({"\u202f": " ", "\u00a0": " ", "\u2009": " ", "\u2007": " ", "\u200b": None, "\u2011": "-", "\u2010": "-"})
GROQ_MODELS = ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
RULES_FILE = ROOT / "CONTENT_RULES.md"


def content_rules() -> str:
    return RULES_FILE.read_text(encoding="utf-8") if RULES_FILE.exists() else ""


def _gemini_once(key: str, model: str, prompt: str, temperature: float, json_mode: bool) -> tuple[int, str | None]:
    cfg_gen = {"temperature": temperature}
    if json_mode:
        cfg_gen["responseMimeType"] = "application/json"
    r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                      params={"key": key}, json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": cfg_gen}, timeout=60)
    if r.status_code != 200:
        return r.status_code, None
    return 200, r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()


def _groq_once(key: str, model: str, prompt: str, temperature: float, json_mode: bool) -> tuple[int, str | None]:
    body = {"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": temperature, "max_tokens": 6000}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    r = requests.post("https://api.groq.com/openai/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=body, timeout=90)
    if r.status_code != 200:
        return r.status_code, None
    return 200, (r.json()["choices"][0]["message"].get("content") or "").strip()


def gemini(cfg: dict, prompt: str, temperature: float = 0.8, check=None, json_mode: bool = False, rules: bool = True) -> str | None:
    """Gọi AI viết bài: Gemini trước, hết lượt/quá tải thì sang Groq. Luôn kèm CONTENT_RULES.md.
    check(text)->bool để loại bài không đạt. Trả None nếu tất cả đều lỗi."""
    if rules and content_rules():
        prompt = "QUY TẮC NỘI DUNG BẮT BUỘC CỦA PAGE (phải tuân theo 100%):\n" + content_rules() + "\n\n=== YÊU CẦU ===\n" + prompt
    providers = []
    if cfg.get("GOOGLE_API_KEY"):
        providers += [("gemini", _gemini_once, cfg["GOOGLE_API_KEY"], m) for m in GEMINI_MODELS]
    if cfg.get("GROQ_API_KEY"):
        providers += [("groq", _groq_once, cfg["GROQ_API_KEY"], m) for m in GROQ_MODELS]
    for rnd in range(2):
        codes = []
        for name, fn, key, model in providers:
            try:
                code, text = fn(key, model, prompt, temperature, json_mode)
            except Exception as e:
                log.warning("AI %s/%s lỗi: %s", name, model, e)
                codes.append(0)
                continue
            codes.append(code)
            if text is None:
                log.warning("AI %s/%s lỗi %s", name, model, code)
                continue
            text = text.replace("**", "").translate(ODD_CHARS)
            if check and not check(text):
                log.warning("AI %s/%s trả bài không đạt, bỏ", name, model)
                continue
            log.info("AI viết bởi %s/%s", name, model)
            return text
        if rnd == 0 and any(c in (0, 500, 503) for c in codes):
            time.sleep(15)
        else:
            break
    return None


def extract_json(text: str | None) -> dict | None:
    if not text:
        return None
    try:
        a, b = text.index("{"), text.rindex("}")
        return json.loads(text[a : b + 1])
    except Exception:
        return None


def write_llm(cfg: dict, data: dict) -> str | None:
    data = {**data, "btc": {k: v for k, v in data["btc"].items() if k != "alt_plan"}}
    fresh, angle = freshness("daily")
    prompt = PROMPT.format(page=PAGE_NAME, date=dt.date.today().strftime("%d/%m/%Y"), line=LINE, data=json.dumps(data, ensure_ascii=False, indent=1)) + fresh
    sl = str(data["btc"]["main_plan"]["stop_loss"])
    promise = ("không rủi ro", "chắc chắn", "100%", "kèo thơm", "không thể thua", "chắc thắng", "tủ lạnh")
    text = gemini(cfg, prompt, temperature=0.95, check=lambda t: sl in t.replace(",", "").replace(".", "")
                  and not any(w in t.lower() for w in promise))
    if not text:
        return None
    remember_fresh("daily", angle, text)
    return f"{date_header()}\n\n{text}"


def write_template(data: dict) -> str:
    b, p = data["btc"], data["btc"]["main_plan"]
    icon = {"BTC": "₿", "ETH": "Ξ", "SOL": "◎", "BNB": "🔶"}
    import random

    btc0 = next((t for t in data["prices"] if t["symbol"] == "BTC"), data["prices"][0])
    hooks = [
        f"👀 BTC đang ở ${btc0['price']:,.0f}, hôm nay phe nào sẽ thắng?",
        f"⚡ {btc0['change_24h']:+.2f}% trong 24 giờ, đây là những gì anh em cần nắm trước khi vào lệnh.",
        f"🧭 Xu hướng 4H đang {b['trend_4h']}, và đây là kế hoạch của mình.",
        "📌 3 điều quan trọng nhất của thị trường sáng nay, đọc 1 phút là đủ.",
        "☕ Cà phê sáng cùng thị trường: tin nào đáng để ý, kèo nào đáng chờ?",
        f"🎯 Hôm nay mình chỉ chờ đúng 1 vùng giá: {p['entry_from']:,}.",
    ]
    used = _state().get("fresh", {}).get("daily_template", [])
    hook = random.choice([h for h in hooks if h not in used[-3:]] or hooks)
    st0 = _state()
    st0.setdefault("fresh", {})["daily_template"] = (used + [hook])[-10:]
    STATE_FILE.write_text(json.dumps(st0, ensure_ascii=False, indent=1))
    lines = [date_header(), "", hook, LINE, "💰 GIÁ HÔM NAY"]
    lines += [f"{dot(t['change_24h'])} {icon.get(t['symbol'], '🪙')} {t['symbol']}: ${t['price']:,.2f} ({t['change_24h']:+}%)" for t in data["prices"]]
    fg = data.get("fear_greed")
    if fg:
        face = "😱" if fg["value"] < 40 else "🤑" if fg["value"] > 60 else "😐"
        lines.append(f"{face} Fear & Greed: {fg['value']} ({fg['label']})")
    vi = data.get("news_vi") or []
    if vi:
        lines += [LINE, "📰 TIN NÓNG 24H"] + [f"🔹 {n['title']} ({n['source']})" for n in vi[:4]]
    lines += macro_lines(data.get("macro") or {})

    def plan(x: dict, kind: str) -> list[str]:
        entry = f"{x['entry_from']:,}" if x["entry_from"] == x["entry_to"] else f"{x['entry_from']:,} – {x['entry_to']:,}"
        extra = [f"💧 Vùng thanh lý ~${x['liq_usd_m']}M, cách giá {x['distance_pct']}%"] if x.get("liq_usd_m") else []
        return [
            f"{side_label(x['side'])} · {kind}",
            f"🎯 Entry: {entry}",
            *extra,
            f"🛑 Stop loss: {x['stop_loss']:,}",
            f"✅ TP1: {x['tp1']:,}  |  🏆 TP2: {x['tp2']:,}",
        ]

    title = "🎯 KẾ HOẠCH BTC (THEO VÙNG THANH LÝ 12H)" if b.get("method") == "liquidation_zone" else "🎯 KẾ HOẠCH BTC (KHUNG 4H)"
    lines += [LINE, title, f"📈 Xu hướng 4H: {b['trend_4h']}  |  📊 RSI: {b['rsi_4h']}", ""]
    lines += plan(p, f"theo xu hướng {b['trend_4h']}")
    lines += [
        LINE,
        "🛡️ Nhớ quản lý vốn, mỗi lệnh không quá 1-2% tài khoản nha anh em.",
        "",
        "⚠️ Bài viết chỉ là góc nhìn cá nhân, không phải lời khuyên đầu tư. Tự chịu trách nhiệm với quyết định của mình.",
        "#Bitcoin #BTC #Crypto #NhatKyTrade #TradeCoin",
    ]
    return "\n".join(lines)


# ---------- facebook ----------
def publish_free(cfg: dict, text: str, images: list[tuple[str, bytes]], kind: str = "manual") -> str:
    """Đăng bài tự viết: không ảnh, 1 ảnh, hoặc nhiều ảnh (album trong 1 bài)."""
    page, token = cfg["FB_PAGE_ID"], cfg["FB_PAGE_TOKEN"]

    def check(r: requests.Response) -> dict:
        body = r.json()
        if "error" in body:
            raise RuntimeError(f"Facebook lỗi: {body['error'].get('message')}")
        return body

    if len(images) == 1:
        name, data = images[0]
        body = check(requests.post(f"{GRAPH}/{page}/photos", data={"message": text, "access_token": token}, files={"source": (name, data)}, timeout=120))
        pid = body.get("post_id") or body["id"]
    else:
        media = []
        for name, data in images:
            body = check(requests.post(f"{GRAPH}/{page}/photos", data={"published": "false", "access_token": token}, files={"source": (name, data)}, timeout=120))
            media.append({"media_fbid": body["id"]})
        payload = {"message": text, "access_token": token}
        for i, m in enumerate(media):
            payload[f"attached_media[{i}]"] = json.dumps(m)
        pid = check(requests.post(f"{GRAPH}/{page}/feed", data=payload, timeout=60))["id"]
    day = today_dir()
    log_post(pid, kind)
    log.info("Đã đăng bài (%s): https://www.facebook.com/%s", kind, pid)
    return pid


def publish(cfg: dict, text: str, image: Path) -> str:
    page, token = cfg["FB_PAGE_ID"], cfg["FB_PAGE_TOKEN"]
    with image.open("rb") as f:
        r = requests.post(f"{GRAPH}/{page}/photos", data={"message": text, "access_token": token}, files={"source": f}, timeout=120)
    body = r.json()
    if "error" in body:
        raise RuntimeError(f"Facebook lỗi: {body['error'].get('message')}")
    return body.get("post_id") or body["id"]


# ---------- main ----------
def today_dir() -> Path:
    day = OUT / dt.date.today().isoformat()
    day.mkdir(parents=True, exist_ok=True)
    return day


def posts_log(day: Path) -> list[dict]:
    f = day / "posted.json"
    if not f.exists():
        return []
    d = json.loads(f.read_text())
    return d if isinstance(d, list) else [d]


def generate(cfg: dict) -> Path:
    """Tạo data.json, chart.png, post.txt cho hôm nay. Trả về thư mục ngày."""
    day = today_dir()
    btc = analyze(klines("BTCUSDT", "4h"))
    lp = liq_plan(btc["trend_4h"])
    if lp:
        btc.update(lp)
    else:
        btc["method"] = "ema_support"
    data = {
        "prices": tickers(),
        "fear_greed": fear_greed(),
        "news": news(),
        "news_vi": [n for n in news(20, NEWS_FEEDS_VI) if any(w in n["title"].lower() for w in CRYPTO_WORDS)][:6],
        "macro": macro(cfg),
        "btc": {k: v for k, v in btc.items() if k != "df"},
    }
    (day / "data.json").write_text(json.dumps(data, ensure_ascii=False, indent=1))
    chart(btc, day / "chart.png")
    text = write_llm(cfg, data) or write_template(data)
    try:
        import cards

        img, photos = cards.make_card(cfg, text, "BẢN TIN", accent="#f7931a")
        if img:
            (day / "card.png").write_bytes(img)
            text = cards.add_credit(text, photos)
            (day / "photos.json").write_text(json.dumps(photos, ensure_ascii=False))
    except Exception as e:
        log.warning("Tạo ảnh bài lỗi: %s", e)
    (day / "post.txt").write_text(text)
    log.info("Đã tạo bài: %s", day / "post.txt")
    return day


def log_post(pid: str, kind: str, extra: dict | None = None) -> None:
    day = today_dir()
    entry = {"post_id": pid, "at": dt.datetime.now().isoformat(timespec="seconds"), "kind": kind, "manual": kind == "manual"}
    entries = posts_log(day) + [{**entry, **(extra or {})}]
    (day / "posted.json").write_text(json.dumps(entries, ensure_ascii=False, indent=1))


def has_posted(kind: str, day: Path | None = None) -> bool:
    return any(p.get("kind", "manual" if p.get("manual") else "daily") == kind for p in posts_log(day or today_dir()))


def publish_day(cfg: dict, day: Path, text: str | None = None) -> str:
    text = text if text is not None else (day / "post.txt").read_text()
    images = [(n, (day / n).read_bytes()) for n in ("card.png", "chart.png") if (day / n).exists()]
    pid = publish_free(cfg, text, images, kind="daily")
    if (day / "data.json").exists():  # lưu kèo đã đăng để tối chấm điểm
        btc = json.loads((day / "data.json").read_text())["btc"]
        plan = {"posted_at": dt.datetime.now().isoformat(timespec="seconds"), "post_id": pid,
                "method": btc.get("method"), "main_plan": btc["main_plan"]}
        (day / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=1))
    log.info("Đã đăng: https://www.facebook.com/%s", pid)
    return pid


def setup_logging() -> None:
    if not log.handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(message)s",
            handlers=[logging.StreamHandler(), logging.FileHandler(ROOT / "bot.log", encoding="utf-8")],
        )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--publish", action="store_true", help="đăng lên Page")
    ap.add_argument("--force", action="store_true", help="đăng dù hôm nay đã đăng")
    args = ap.parse_args()
    setup_logging()
    cfg = config()
    if args.publish and has_posted("daily") and not args.force:
        log.info("Hôm nay đã đăng rồi, bỏ qua")
        return 0
    day = generate(cfg)
    if args.publish:
        publish_day(cfg, day)
    return 0


if __name__ == "__main__":
    sys.exit(main())
