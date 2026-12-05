"""Đăng LỆNH THẬT của trading-bot lên Page crypto: lúc vào lệnh và lúc đóng (lời hay lỗ đều đăng).
Chỉ ĐỌC file của trading-bot (logs/trade_history.json, logs/binance_trade_ledger.json), không gọi
Binance, không đặt lệnh. Số liệu chép thẳng từ file, không qua AI.

  python trade_posts.py        # 1 lượt (systemd timer mỗi 5 phút)
  python trade_posts.py --dry  # in bài, không đăng
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

import bot
import cards
from auto import DISCLAIMER
from bot import log

TB_LOGS = bot.ROOT.parent / "trading-bot" / "logs"
HISTORY = TB_LOGS / "trade_history.json"
LEDGER = TB_LOGS / "binance_trade_ledger.json"
STATE = bot.OUT / "trade_posts.json"
MAX_OPEN_POSTS_PER_DAY = 8
QUIET_HOURS = range(1, 6)          # giờ VN: giữ bài lại, đăng sau 6h
MATCH_MIN = 10                     # khớp lệnh với chu kỳ Binance trong ±10 phút
MANUAL = ("quick_trade", "web_", "pump_manual", "closed_", "superseded")
STRATEGY = [("ws_pump", "Bắt đỉnh pump (realtime)"), ("pump_nhe", "Pump nhẹ"), ("pump_short", "Pump mạnh"),
            ("pump_limit", "Pump (lệnh chờ)"), ("confirmed_top", "Xác nhận đỉnh pump"), ("spike_", "Spike"),
            ("armed", "Vùng thanh lý (Auto Liq Zone)"), ("auto_liq_zone", "Vùng thanh lý 12h"), ("mss_", "Phá cấu trúc (MSS)"),
            ("intraday", "Futures Intraday"), ("cross_sectional", "Cross-Sectional 8H"), ("copy_trade", "Copy trader Binance")]


def strategy_name(note: str) -> str | None:
    n = (note or "").lower()
    if not n or n.startswith(MANUAL):
        return None
    return next((v for k, v in STRATEGY if n.startswith(k)), "Bot tự động")


def key(t: dict) -> str:
    return f"{t.get('time')}|{t.get('symbol')}|{t.get('side')}"


def load_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def pct(a: float, b: float) -> float:
    return (b / a - 1) * 100 if a else 0.0


def fmt(x: float) -> str:
    x = float(x)
    if x >= 100:
        return f"{x:,.2f}"
    if x >= 1:
        return f"{x:,.4f}".rstrip("0").rstrip(".")
    return f"{x:.8f}".rstrip("0").rstrip(".")


def coin(sym: str) -> str:
    return sym[:-4] if sym.endswith("USDT") else sym


def open_post(t: dict, strat: str) -> str:
    e, sl, tp, side = float(t["entry"]), float(t.get("sl") or 0), float(t.get("tp") or 0), t["side"]
    dot = "🟢" if side == "LONG" else "🔴"
    lines = [f"{dot} LỆNH THẬT VỪA VÀO · {bot.full_date()}", "",
             f"{dot} {side} {coin(t['symbol'])} · chiến lược: {strat}", "",
             f"🎯 Entry: {fmt(e)}"]
    if sl:
        lines.append(f"🛑 Stop loss: {fmt(sl)} ({pct(e, sl):+.2f}%)")
    if tp:
        lines.append(f"✅ TP: {fmt(tp)} ({pct(e, tp):+.2f}%)")
    lines += ["", "Đây là lệnh bot đặt bằng tiền thật trên Binance Futures. Khi lệnh đóng, mình đăng kết quả thật, lời hay lỗ đều đăng.",
              "📌 Quản lý vốn: mỗi lệnh chỉ nên rủi ro 1-2% tài khoản, luôn có stop loss.", "",
              DISCLAIMER, "", f"#{coin(t['symbol'])} #Crypto #LenhThat #NhatKyTrade #Futures"]
    return "\n".join(lines)


def close_post(t: dict, c: dict, strat: str) -> str:
    e = float(c.get("entry_price") or t["entry"])
    x = float(c.get("close_price") or 0)
    pnl = float(c.get("net_pnl") or 0)
    move = pct(e, x) * (1 if t["side"] == "LONG" else -1) if x else 0.0
    win = pnl > 0
    held = ""
    try:
        d = dt.datetime.fromisoformat(c["closed_at"]) - dt.datetime.fromisoformat(c["opened_at"])
        h, m = divmod(int(d.total_seconds() // 60), 60)
        held = f"{h} giờ {m} phút" if h else f"{m} phút"
    except Exception:
        pass
    head = "✅ KẾT QUẢ LỆNH THẬT: LỜI" if win else "❌ KẾT QUẢ LỆNH THẬT: LỖ"
    lines = [f"{head} · {bot.full_date()}", "",
             f"{t['side']} {coin(t['symbol'])} · chiến lược: {strat}", "",
             f"🎯 Entry: {fmt(e)}"]
    if x:
        lines.append(f"🏁 Đóng: {fmt(x)} ({move:+.2f}% theo hướng lệnh)")
    lines.append(f"💵 Lãi/lỗ thật sau phí: {pnl:+.2f} USDT")
    if held:
        lines.append(f"⏱ Giữ lệnh: {held}")
    lines += ["", ("Lệnh này lời. Kỷ luật vẫn quan trọng hơn một lệnh thắng." if win else
                   "Lệnh này lỗ. Stop loss làm đúng việc: cắt lỗ nhỏ để giữ vốn cho lệnh sau."),
              "📌 Không lệnh nào chắc thắng. Rủi ro mỗi lệnh 1-2% tài khoản thì một chuỗi thua vẫn không cháy tài khoản.", "",
              DISCLAIMER, "", f"#{coin(t['symbol'])} #Crypto #KetQuaLenh #NhatKyTrade"]
    return "\n".join(lines)


def card(text_headline: str, sym: str, tag: str, accent: str) -> tuple[bytes | None, list[dict]]:
    photos = cards.photos_for([f"{coin(sym)} logo", "Bitcoin coin"], n=1)
    return cards.news_card(text_headline, photos, accent=accent, tag=tag, date=bot.full_date()), photos


def match_cycle(t: dict, cycles: list[dict]) -> dict | None:
    try:
        t0 = dt.datetime.fromisoformat(t["time"])
    except Exception:
        return None
    for c in reversed(cycles):
        if c.get("symbol") != t["symbol"] or c.get("side") != t["side"] or not c.get("closed_at"):
            continue
        try:
            o = dt.datetime.fromisoformat(c["opened_at"])
        except Exception:
            continue
        if abs((o - t0).total_seconds()) <= MATCH_MIN * 60 and c.get("net_complete", c.get("complete", True)):
            return c
    return None


def run(dry: bool) -> int:
    bot.setup_logging()
    cfg = bot.config()
    st = load_json(STATE, {})
    hist = load_json(HISTORY, [])
    hist = hist if isinstance(hist, list) else hist.get("trades", [])
    cycles = load_json(LEDGER, {}).get("cycles", [])
    first = "seen" not in st
    seen = set(st.get("seen", []))
    opened = st.get("opened", {})          # key -> {"strat","post_id","at"}
    now = dt.datetime.now()
    quiet = now.hour in QUIET_HOURS
    today = now.date().isoformat()
    posted_today = sum(1 for v in opened.values() if v.get("at", "").startswith(today))
    new_seen = []
    for t in hist:
        k = key(t)
        if k in seen:
            continue
        strat = strategy_name(t.get("note", ""))
        status = str(t.get("status", "")).upper()
        if first or strat is None or status != "OPEN" or not t.get("entry"):
            new_seen.append(k)        # cũ / lệnh tay / đã đóng lúc mới thấy → không đăng
            continue
        if quiet or posted_today >= MAX_OPEN_POSTS_PER_DAY:
            continue                  # giữ lại, lượt sau xét
        text = open_post(t, strat)
        img, photos = card(f"Lệnh thật: {t['side']} {coin(t['symbol'])} tại {fmt(t['entry'])}", t["symbol"],
                           "LỆNH THẬT", "#22c55e" if t["side"] == "LONG" else "#ef4444")
        if photos:
            text = cards.add_credit(text, photos)
        if dry:
            print(text, "\n---")
        else:
            pid = bot.publish_free(cfg, text, [("lenh-that.png", img)] if img else [], kind="real_trade_open")
            opened[k] = {"strat": strat, "post_id": pid, "at": now.isoformat(timespec="seconds"),
                         "trade": {f: t.get(f) for f in ("time", "symbol", "side", "entry", "sl", "tp")}}
            posted_today += 1
        new_seen.append(k)
    # kết quả cho các lệnh đã đăng
    for k, v in list(opened.items()):
        if v.get("closed_post"):
            continue
        c = match_cycle(v["trade"], cycles)
        if not c or quiet:
            continue
        text = close_post(v["trade"], c, v["strat"])
        win = float(c.get("net_pnl") or 0) > 0
        img, photos = card(f"Kết quả lệnh thật {v['trade']['side']} {coin(v['trade']['symbol'])}: "
                           f"{float(c.get('net_pnl') or 0):+.2f} USDT", v["trade"]["symbol"],
                           "LỜI" if win else "LỖ", "#22c55e" if win else "#ef4444")
        if photos:
            text = cards.add_credit(text, photos)
        if dry:
            print(text, "\n---")
            continue
        v["closed_post"] = bot.publish_free(cfg, text, [("ket-qua.png", img)] if img else [], kind="real_trade_close")
        v["pnl"] = c.get("net_pnl")
    if not dry:
        st["seen"] = (list(seen) + new_seen)[-5000:]
        st["opened"] = dict(list(opened.items())[-300:])
        STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1))
        if first:
            log.info("[TradePosts] Lần đầu: ghi nhận %d lệnh cũ, từ lượt sau mới đăng lệnh mới", len(new_seen))
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    sys.exit(run(ap.parse_args().dry))
