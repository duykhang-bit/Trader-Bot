"""Các việc tự động thêm cho Page (chạy bằng systemd timer trên server).

  python auto.py results   # 21:00 chấm kèo sáng (chủ nhật kèm tổng kết tuần)
  python auto.py reel      # 07:20 Reels bản tin sáng (chart + giọng đọc AI)
  python auto.py edu       # 12:00 T2/T4/T6 bài kiến thức
  python auto.py macro     # mỗi 10 phút: tin vĩ mô HIGH vừa ra -> đăng ngay
  python auto.py comments  # mỗi 10 phút: bình luận mới -> báo Telegram
Thêm --dry để tạo bài nhưng không đăng.
"""
import argparse
import datetime as dt
import io
import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402
import requests  # noqa: E402

import bot  # noqa: E402
from bot import LINE, PAGE_NAME, log  # noqa: E402

STATE = bot.OUT / "state.json"
DISCLAIMER = "⚠️ Bài viết chỉ là góc nhìn cá nhân, không phải lời khuyên đầu tư. Tự chịu trách nhiệm với quyết định của mình."
BG, ORANGE, GREEN, RED, WHITE, GREY = "#0d1117", "#f7931a", "#26a69a", "#ef5350", "#ffffff", "#8b949e"


def load_state() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save_state(s: dict) -> None:
    STATE.write_text(json.dumps(s, ensure_ascii=False, indent=1))


def png_bytes(fig) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
    plt.close(fig)
    return buf.getvalue()


def futures_klines(interval: str, start: dt.datetime | None = None, limit: int = 1500) -> pd.DataFrame:
    params = {"symbol": "BTCUSDT", "interval": interval, "limit": limit}
    if start:
        params["startTime"] = int(start.timestamp() * 1000)
    r = requests.get("https://fapi.binance.com/fapi/v1/klines", params=params, timeout=20)
    r.raise_for_status()
    df = pd.DataFrame(r.json()).iloc[:, :6]
    df.columns = ["t", "open", "high", "low", "close", "volume"]
    df = df.astype(float)
    df["t"] = pd.to_datetime(df["t"], unit="ms", utc=True).dt.tz_convert("Asia/Ho_Chi_Minh")
    return df.set_index("t")


# ======================= 1. CHẤM KÈO TỐI =======================
def evaluate(plan: dict, k: pd.DataFrame) -> dict:
    """Giá có chạm entry (lệnh limit) không, sau đó chạm SL hay TP trước.
    Nến nào chạm cả SL và TP thì tính SL (thận trọng)."""
    long = plan["side"] == "long"
    e, sl, tp1, tp2 = plan["entry_from"], plan["stop_loss"], plan["tp1"], plan["tp2"]
    filled_at, hit_tp1, result = None, False, "NOT_FILLED"
    for t, r in k.iterrows():
        if filled_at is None:
            if (long and r["low"] <= e) or (not long and r["high"] >= e):
                filled_at = t
            else:
                continue
        sl_hit = r["low"] <= sl if long else r["high"] >= sl
        tp1_hit = r["high"] >= tp1 if long else r["low"] <= tp1
        tp2_hit = r["high"] >= tp2 if long else r["low"] <= tp2
        if sl_hit:
            result = "SL"
            break
        hit_tp1 = hit_tp1 or tp1_hit
        if tp2_hit:
            result = "TP2"
            break
        result = "TP1_RUNNING" if hit_tp1 else "RUNNING"
    last = float(k["close"].iloc[-1])
    pnl = None
    if filled_at is not None:
        exit_px = {"SL": sl, "TP2": tp2}.get(result, last)
        pnl = round((exit_px - e) / e * 100 * (1 if long else -1), 2)
    return {"side": plan["side"], "result": result, "filled_at": filled_at.strftime("%H:%M") if filled_at is not None else None,
            "pnl_pct": pnl, "last": round(last), "hit_tp1": hit_tp1}


RESULT_TEXT = {
    "NOT_FILLED": "⏳ Chưa khớp: giá chưa về vùng entry, lệnh chờ vẫn chưa ăn",
    "RUNNING": "🔄 Đã khớp, lệnh đang chạy (chưa chạm TP/SL)",
    "TP1_RUNNING": "✅ Đã chạm TP1, phần còn lại đang chạy",
    "TP2": "🏆 Chạm TP2, kèo ăn trọn",
    "SL": "🛑 Dính Stop loss",
}


def results_chart(plan: dict, k: pd.DataFrame, evals: list[dict]) -> bytes:
    plt.style.use("dark_background")
    fig, ax = plt.subplots(figsize=(12, 6.75), dpi=110)
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)
    x = range(len(k))
    for i, (_, r) in zip(x, k.iterrows()):
        col = GREEN if r["close"] >= r["open"] else RED
        ax.vlines(i, r["low"], r["high"], color=col, lw=1)
        ax.add_patch(plt.Rectangle((i - 0.3, min(r["open"], r["close"])), 0.6, max(abs(r["close"] - r["open"]), 1e-9), color=col))
    for p in (plan["main_plan"],):
        c = GREEN if p["side"] == "long" else RED
        ax.axhline(p["entry_from"], color=c, lw=1.6, label=f"Entry {p['side'].upper()} {p['entry_from']:,}")
        ax.axhline(p["stop_loss"], color=c, lw=0.8, ls=":", alpha=0.8)
        ax.axhline(p["tp2"], color=c, lw=0.8, ls="--", alpha=0.8)
    lo, hi = float(k["low"].min()), float(k["high"].max())
    pad = (hi - lo) * 0.6 + 1
    ax.set_ylim(lo - pad, hi + pad)
    ticks = list(range(0, len(k), max(1, len(k) // 8)))
    ax.set_xticks(ticks, [k.index[i].strftime("%H:%M") for i in ticks])
    ax.legend(loc="upper left", fontsize=9)
    ax.grid(alpha=0.12)
    ax.set_title(f"Chấm kèo BTC {dt.date.today():%d/%m/%Y} · nến 15m từ lúc đăng kèo · giá {evals[0]['last']:,}", loc="left", fontsize=13)
    fig.text(0.99, 0.01, PAGE_NAME, ha="right", va="bottom", fontsize=10, alpha=0.5)
    fig.tight_layout()
    return png_bytes(fig)


def week_summary(hist: list[dict]) -> list[str]:
    since = dt.date.today() - dt.timedelta(days=6)
    week = [r for r in hist if dt.date.fromisoformat(r["date"]) >= since]
    filled = [e for r in week for e in r["evals"] if e["pnl_pct"] is not None and e["result"] in ("SL", "TP2")]
    if not week:
        return []
    wins = sum(1 for e in filled if e["result"] == "TP2")
    total = sum(e["pnl_pct"] for e in filled)
    lines = [LINE, "📊 TỔNG KẾT 7 NGÀY", f"🗓️ {len(week)} ngày có kèo · {len(filled)} lệnh đã đóng"]
    if filled:
        lines += [f"🏆 Thắng {wins} · 🛑 Thua {len(filled) - wins} · Tỷ lệ thắng {wins / len(filled) * 100:.0f}%",
                  f"💹 Tổng % giá (chưa tính đòn bẩy, phí): {total:+.2f}%"]
    return lines


def run_results(cfg: dict, dry: bool) -> None:
    day = bot.today_dir()
    if bot.has_posted("results"):
        log.info("Tối nay đã chấm kèo rồi")
        return
    pf = day / "plan.json"
    if not pf.exists():
        log.info("Sáng nay không đăng kèo, bỏ chấm điểm")
        return
    plan = json.loads(pf.read_text())
    start = dt.datetime.fromisoformat(plan["posted_at"]).replace(tzinfo=dt.timezone(dt.timedelta(hours=7)))
    k5 = futures_klines("5m", start)
    evals = [evaluate(plan["main_plan"], k5)]
    k15 = futures_klines("15m", start)

    def block(p: dict, e: dict, name: str) -> list[str]:
        out = [f"{bot.side_label(p['side'])} · {name}",
               f"🎯 Entry {p['entry_from']:,} · 🛑 SL {p['stop_loss']:,} · 🏆 TP2 {p['tp2']:,}",
               RESULT_TEXT[e["result"]] + (f" (khớp lúc {e['filled_at']})" if e["filled_at"] else "")]
        if e["pnl_pct"] is not None:
            out.append(f"💹 Kết quả theo giá: {e['pnl_pct']:+.2f}%" + (" (tạm tính)" if e["result"] in ("RUNNING", "TP1_RUNNING") else ""))
        return out

    lines = [f"📅 {bot.full_date()}  ·  🌙 CHẤM KÈO SÁNG NAY",
             "", f"Kèo BTC đăng lúc {start:%H:%M} hôm nay chạy thế nào rồi anh em? Giá hiện tại ${evals[0]['last']:,}.", LINE]
    lines += block(plan["main_plan"], evals[0], "kèo sáng nay")
    comment = bot.gemini(cfg, "Bạn là admin Page crypto tiếng Việt, xưng mình, gọi anh em. Viết 2 câu ngắn, có emoji, nhận xét thật thà "
                         "kết quả kèo hôm nay (kể cả khi thua thì nói thẳng, rút 1 bài học quản lý vốn). Không hứa hẹn lợi nhuận, "
                         "không markdown, không hỏi người đọc. Dữ liệu: " + json.dumps({"plan": plan["main_plan"], "result": evals[0]}, ensure_ascii=False))
    if comment:
        lines += ["", "💬 " + comment]
    hist = load_state()
    hist.setdefault("results", []).append({"date": dt.date.today().isoformat(), "evals": evals})
    hist["results"] = hist["results"][-60:]
    if dt.date.today().weekday() == 6:
        lines += week_summary(hist["results"])
    lines += ["", "📌 Kèo nào thua mình cũng đăng đủ, để anh em thấy đúng thực tế.", "", DISCLAIMER, "#Bitcoin #BTC #NhatKyTrade #ChamKeo"]
    text = "\n".join(lines)
    img = results_chart(plan, k15, evals)
    (day / "results.txt").write_text(text)
    (day / "results.png").write_bytes(img)
    log.info("Đã tạo bài chấm kèo")
    if dry:
        print(text)
        return
    save_state(hist)
    bot.publish_free(cfg, text, [("results.png", img)], kind="results")


# ======================= 2. REELS SÁNG =======================
def morning_story(cfg: dict, day: Path, state: dict) -> dict:
    import video

    data = json.loads((day / "data.json").read_text())
    b, p = data["btc"], data["btc"]["main_plan"]
    btc = next(t for t in data["prices"] if t["symbol"] == "BTC")
    side = "LONG" if p["side"] == "long" else "SHORT"
    macro = (data.get("macro") or {}).get("upcoming", [])[:3]
    news = [n["title"] for n in (data.get("news_vi") or [])[:4]]
    hooks = "\n".join("- " + h for h in state.get("hooks", [])[-15:]) or "(chưa có)"
    facts = {"btc_price": btc["price"], "btc_24h_pct": btc["change_24h"], "trend_4h": b["trend_4h"], "rsi_4h": b["rsi_4h"],
             "fear_greed": data.get("fear_greed"), "keo": {"huong": side, "entry_doc": video.vn_num(p["entry_from"]),
             "sl_doc": video.vn_num(p["stop_loss"]), "tp2_doc": video.vn_num(p["tp2"]), "cach_gia_pct": p.get("distance_pct")},
             "tin_vn": news, "vi_mo": macro}
    fresh, angle = bot.freshness("reel")
    raw = bot.gemini(cfg, fresh + f"""Viết kịch bản video Reels BẢN TIN SÁNG dọc 35-55 giây, tiếng Việt, sinh động, mới mẻ, khác video hôm trước, giúp ích người xem.
Câu hook phải KHÁC HẲN các hook đã dùng:
{hooks}
Trả về JSON đúng dạng:
{{"hook": "≤ 9 từ, chữ to trên màn hình, gây tò mò đúng sự thật", "hook_sub": "≤ 7 từ", "hook_say": "câu đầu video: nêu thẳng giá BTC hoặc tin chính + con số, KHÔNG úp mở",
 "price_say": "1-2 câu về giá BTC và tâm lý thị trường",
 "news": ["2-3 tin quan trọng nhất, mỗi tin ≤ 9 từ"], "news_say": "lời đọc tóm tắt các tin đó và ý nghĩa",
 "plan_sub": "≤ 10 từ: vì sao chọn hướng {side}", "plan_say": "đọc kèo: hướng {side}, entry, stop loss, chốt lời (dùng đúng entry_doc, sl_doc, tp2_doc)",
 "tip": ["2-3 lời khuyên ngắn ≤ 8 từ cho hôm nay"], "tip_say": "lời đọc",
 "cta": "≤ 6 từ", "cta_say": "1 câu: tối nay 21 giờ chấm kèo, follow Page"}}
{bot.SPOKEN_STYLE}\nKhông emoji.
DỮ LIỆU: {json.dumps(facts, ensure_ascii=False)}""", temperature=0.9, json_mode=True,
                     check=lambda t: video.vn_num(p["entry_from"]) in t and not bot.spoken_filler([t]) and len(t.split()) < 330)
    j = bot.extract_json(raw) or {}
    if j.get("hook"):
        bot.remember_fresh("reel", angle, j["hook"])
    need = ("hook", "hook_say", "price_say", "news", "news_say", "plan_say", "tip", "tip_say", "cta", "cta_say")
    if not all(j.get(k) for k in need):
        log.warning("AI không viết được kịch bản video, dùng kịch bản mẫu")
        import random

        hook = random.choice([h for h in (f"BTC {side} hay đứng ngoài hôm nay?", f"Vùng {video.vn_num(p['entry_from'])} đang chờ giá",
                                          "3 điều cần biết trước khi vào lệnh", f"Xu hướng {b['trend_4h']}: kèo nào an toàn?")
                              if h not in state.get("hooks", [])] or [f"Kèo BTC {dt.date.today():%d/%m}"])
        j = {"hook": hook, "hook_sub": "Bản tin sáng", "hook_say": hook + ".",
             "price_say": f"Bitcoin đang ở {video.vn_num(btc['price'])} đô, {btc['change_24h']:+.1f} phần trăm trong 24 giờ.",
             "news": news[:3] or ["Thị trường chờ tin vĩ mô"], "news_say": "Tin chính sáng nay đang ở màn hình.",
             "plan_sub": f"Xu hướng 4H đang {b['trend_4h']}",
             "plan_say": f"Kèo hôm nay {side}. Entry {video.vn_num(p['entry_from'])}, stop loss {video.vn_num(p['stop_loss'])}, chốt lời {video.vn_num(p['tp2'])}.",
             "tip": ["Mỗi lệnh 1-2% tài khoản", "Luôn đặt stop loss", "Chờ giá về vùng entry"], "tip_say": "Nhớ quản lý vốn, luôn đặt stop loss.",
             "cta": "Tối nay 21h chấm kèo", "cta_say": "Tối nay 21 giờ mình chấm kèo, follow Page để xem kết quả nhé."}
    col = "g" if btc["change_24h"] >= 0 else "r"
    k4 = bot.klines("BTCUSDT", "4h", 48)
    ohlc = [tuple(map(float, r)) for r in k4[["open", "high", "low", "close"]].itertuples(index=False)]
    scenes = [
        {"type": "hook", "text": j["hook"], "sub": j.get("hook_sub", ""), "say": j["hook_say"]},
        {"type": "number", "title": "Bitcoin sáng nay", "value": f"${btc['price']:,.0f}", "num": btc["price"], "fmt": "${:,.0f}",
         "sub": f"{btc['change_24h']:+.2f}% 24 giờ · xu hướng 4H {b['trend_4h']}", "series": [c[3] for c in ohlc[-36:]],
         "color": col, "say": j["price_say"]},
        {"type": "bars", "title": "Thị trường 24 giờ", "items": [(t["symbol"], t["change_24h"]) for t in data["prices"]],
         "say": "Cả thị trường 24 giờ qua: " + ", ".join(f"{t['symbol']} {t['change_24h']:+.1f} phần trăm" for t in data["prices"]) + "."},
        {"type": "bullets", "title": "Tin cần biết", "items": [[x, "a"] for x in j["news"][:3]], "say": j["news_say"]},
        {"type": "candles", "title": "BTC khung 4H", "ohlc": ohlc, "sub": f"Xu hướng {b['trend_4h']} · RSI {b['rsi_4h']}",
         "levels": [(p["entry_from"], "Entry", "h"), (p["stop_loss"], "SL", "r"), (p["tp2"], "TP", "g")], "say": ""},
        {"type": "plan", "side": p["side"], "entry": p["entry_from"], "sl": p["stop_loss"], "tp1": p["tp1"], "tp2": p["tp2"],
         "sub": j.get("plan_sub", ""), "say": j["plan_say"]},
    ]
    if macro:
        scenes.append({"type": "bullets", "title": "Lịch vĩ mô (giờ VN)", "items": [[f"{e['time_vn']} {e['name']}", "r" if e["impact"] == "HIGH" else "h"] for e in macro],
                       "say": "Lịch tin vĩ mô cần canh: " + ", ".join(f"{e['name']} lúc {e['time_vn'].split()[-1]}" for e in macro) + "."})
    scenes += [{"type": "bullets", "title": "Lời khuyên hôm nay", "items": [[x, "g"] for x in j["tip"][:3]], "say": j["tip_say"]},
               {"type": "cta", "text": j["cta"], "say": j["cta_say"]}]
    # cảnh chart không có lời: ghép lời giá vào để cảnh vẫn có thời lượng
    scenes[4]["say"] = "Nhìn chart khung 4 giờ, xu hướng đang " + b["trend_4h"] + ", vùng vào lệnh đã đánh dấu trên chart."
    pj = day / "photos.json"
    if pj.exists():
        phs = json.loads(pj.read_text())
        if phs:
            scenes[0]["photo"] = phs[0]["path"]
            if len(phs) > 1:
                scenes[-1]["photo"] = phs[1]["path"]
    return {"hook": j["hook"], "scenes": scenes, "side": side, "plan": p}


def run_reel(cfg: dict, dry: bool) -> None:
    import time

    import video

    day = bot.today_dir()
    if bot.has_posted("reel"):
        log.info("Hôm nay đã đăng Reels")
        return
    for _ in range(30):  # đợi bài 7:00 đăng xong để Reels dùng đúng kèo đó (tối đa 15 phút)
        if bot.has_posted("daily") or dry:
            break
        time.sleep(30)
    if not (day / "data.json").exists():
        bot.generate(cfg)
    st = load_state()
    story = morning_story(cfg, day, st)
    look = video.pick_look(st)
    out = day / "reel.mp4"
    secs = video.make_video(cfg, story, look, out)
    log.info("Đã tạo Reels %s (%.0fs, kiểu %s/%s)", out, secs, look["style"], look["layout"])
    p = story["plan"]
    caption = (f"{story['hook']}\n📅 {bot.full_date()}\n\n⚡ Kèo BTC {dt.date.today():%d/%m/%Y}: {story['side']} {p['entry_from']:,} | SL {p['stop_loss']:,} | TP {p['tp2']:,}\n"
               f"🌙 21h tối nay chấm kèo, follow Page để xem kết quả!\n\n{DISCLAIMER}\n#Bitcoin #BTC #Crypto #NhatKyTrade #Reels")
    if dry:
        print(caption)
        return
    video.publish_reel(cfg, out, caption)
    st = load_state()
    video.remember_look(st, look, story["hook"])
    save_state(st)


# ======================= 3. BÀI KIẾN THỨC =======================
EDU_TOPICS = [
    "Vùng thanh lý (liquidation zone) là gì và vì sao giá hay bị hút về đó",
    "Vì sao phần lớn người mới chơi futures cháy tài khoản trong 3 tháng đầu",
    "Cách đặt stop loss đúng: theo cấu trúc giá và ATR, không theo cảm xúc",
    "Quản lý vốn 1-2% mỗi lệnh: ví dụ tính khối lượng lệnh cụ thể",
    "Đòn bẩy cao không làm bạn giàu nhanh hơn: phép tính giá thanh lý",
    "Funding rate là gì và cách đọc nó để biết phe nào đang đông",
    "Open Interest tăng hay giảm nói lên điều gì",
    "Tin NFP, CPI, FOMC ảnh hưởng Bitcoin như thế nào và nên làm gì quanh giờ ra tin",
    "Chỉ số Fear & Greed: khi nào nên tham lam, khi nào nên sợ",
    "EMA50 và EMA200: cách xác định xu hướng đơn giản",
    "RSI: quá mua quá bán không có nghĩa là đảo chiều ngay",
    "Lệnh limit và lệnh market: khi nào dùng cái nào",
    "5 sai lầm tâm lý khi trade: FOMO, gồng lỗ, trả thù thị trường...",
    "Cách ghi nhật ký giao dịch để tiến bộ nhanh hơn",
    "Tỷ lệ R:R và win rate: vì sao thắng 40% vẫn có lãi",
    "Spot và Futures khác nhau thế nào, người mới nên bắt đầu từ đâu",
    "Cách nhận biết dự án lừa đảo, rug pull và kèo 'x100'",
    "Stablecoin là gì, USDT và USDC khác nhau ra sao",
    "Bitcoin halving là gì và ảnh hưởng tới chu kỳ giá",
    "DCA: chiến lược mua đều cho người không có thời gian trade",
]


def edu_card(title: str, n: int) -> bytes:
    fig = plt.figure(figsize=(10.8, 10.8), dpi=100)
    fig.patch.set_facecolor(BG)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, 1080)
    ax.set_ylim(0, 1080)
    ax.axis("off")
    ax.add_patch(plt.Rectangle((40, 40), 1000, 1000, fill=False, ec=ORANGE, lw=6))
    ax.text(540, 900, f"GÓC KIẾN THỨC #{n}", ha="center", color=ORANGE, fontsize=34, fontweight="bold")
    ax.text(540, 830, bot.full_date(time=False), ha="center", color=GREY, fontsize=22)
    words, lines, cur = title.split(), [], ""
    for w in words:
        if len(cur) + len(w) > 26:
            lines.append(cur.strip())
            cur = ""
        cur += w + " "
    lines.append(cur.strip())
    y = 600 + 45 * (len(lines) - 1)
    for ln in lines:
        ax.text(540, y, ln, ha="center", va="center", color=WHITE, fontsize=40, fontweight="bold")
        y -= 95
    ax.text(540, 120, PAGE_NAME, ha="center", color=GREY, fontsize=24)
    return png_bytes(fig)


def run_edu(cfg: dict, dry: bool) -> None:
    if bot.has_posted("edu"):
        log.info("Hôm nay đã đăng bài kiến thức")
        return
    st = load_state()
    n = st.get("edu_index", 0)
    topic = EDU_TOPICS[n % len(EDU_TOPICS)]
    fresh, angle = bot.freshness("edu")
    text = bot.gemini(cfg, fresh + f"""Bạn là admin Facebook Page "{PAGE_NAME}" (chia sẻ tin crypto và nhật ký trade), xưng "mình", gọi "anh em".
Viết 1 bài KIẾN THỨC cho người mới về chủ đề: "{topic}".
- Câu đầu tiên là hook gây chú ý, đúng với nội dung (không giật tít sai).
- Giải thích dễ hiểu, có 1 ví dụ con số cụ thể. Chia 3-5 ý, mỗi ý mở đầu bằng 1 emoji phù hợp (1️⃣ 2️⃣ 3️⃣ hoặc 💡 ⚠️ 📌 ...).
- Có 1 dòng "📌 Tóm lại:" ở cuối.
- 1 câu nhẹ nhàng: "Lưu lại bài này để dùng khi cần nhé anh em 🔖"
- Dòng cuối: "{DISCLAIMER}", rồi 4-6 hashtag (#KienThucCrypto #NhatKyTrade ...).
- Không hứa lợi nhuận, không kêu gọi nạp tiền, không link, không markdown. 1200-1800 ký tự. Chỉ trả về nội dung bài.""",
                      check=lambda t: len(t) > 500)
    if not text:
        log.warning("Gemini lỗi, hôm nay bỏ bài kiến thức")
        return
    import cards

    img, photos = cards.make_card(cfg, text, f"KIẾN THỨC #{n + 1}", accent="#22c55e")
    img = img or edu_card(topic, n + 1)
    text = cards.add_credit(text, photos)
    if dry:
        print(text)
        (bot.today_dir() / "edu.png").write_bytes(img)
        return
    bot.remember_fresh("edu", angle, text)
    text = f"📅 {bot.full_date()}  ·  📚 GÓC KIẾN THỨC #{n + 1}\n\n{text}"
    bot.publish_free(cfg, text, [("edu.png", img)], kind="edu")
    st = load_state()
    st["edu_index"] = n + 1
    save_state(st)


QUIZ_BANK = [  # (câu khẳng định, đúng?, giải thích) — kiến thức cơ bản, kiểm tra tay, không để AI tự nghĩ
    ("Dùng đòn bẩy 10x thì giá đi ngược khoảng 10% là mất gần hết tiền ký quỹ của lệnh.", True,
     "10x nghĩa là giá đi 1% thì lời/lỗ 10% tiền ký quỹ, nên giá ngược ~10% là gần cháy (thực tế còn sớm hơn vì phí và mức duy trì)."),
    ("Đặt stop loss xa hơn giá thanh lý vẫn an toàn vì sàn sẽ đóng ở stop loss trước.", False,
     "Nếu giá thanh lý gần hơn stop loss, lệnh bị thanh lý trước khi chạm stop loss; stop loss phải nằm trước giá thanh lý."),
    ("Funding dương nghĩa là phe LONG trả phí cho phe SHORT.", True,
     "Funding dương: người giữ LONG trả cho người giữ SHORT mỗi kỳ funding (thường 8 giờ hoặc 4 giờ)."),
    ("Rủi ro 1% tài khoản mỗi lệnh thì thua 10 lệnh liên tiếp mất khoảng 10% tài khoản.", True,
     "1% × 10 lệnh ≈ 10% (thực tế ít hơn chút vì mỗi lệnh tính trên số dư còn lại), tài khoản vẫn còn để gỡ."),
    ("Tỉ lệ thắng 40% thì chắc chắn lỗ về lâu dài.", False,
     "Nếu mỗi lệnh thắng ăn gấp 2 lệnh thua (RR 1:2), thắng 40% vẫn có lời: 0,4 × 2 − 0,6 × 1 = +0,2R mỗi lệnh trước phí."),
    ("Cross margin dùng chung số dư cả tài khoản để giữ các lệnh khỏi bị thanh lý.", True,
     "Cross margin lấy toàn bộ số dư làm ký quỹ chung, nên một lệnh lỗ nặng có thể kéo cả tài khoản."),
    ("Isolated margin giới hạn mức lỗ tối đa của lệnh bằng đúng tiền ký quỹ đã đặt cho lệnh đó.", True,
     "Lệnh isolated bị thanh lý thì chỉ mất phần ký quỹ của lệnh đó, phần còn lại của tài khoản không bị đụng."),
    ("Lệnh market luôn khớp đúng giá đang hiển thị trên màn hình.", False,
     "Lệnh market khớp với lệnh chờ có sẵn trong sổ lệnh; lúc biến động mạnh có thể trượt giá xa hơn giá đang thấy."),
    ("Dời stop loss ra xa hơn khi lệnh đang lỗ là cách giảm rủi ro.", False,
     "Dời stop loss ra xa làm khoản lỗ tối đa lớn hơn; giảm rủi ro là giảm khối lượng lệnh hoặc giữ nguyên stop loss."),
    ("Phí giao dịch tính trên giá trị lệnh (khối lượng × giá), không phải trên tiền ký quỹ.", True,
     "Ký quỹ 10 USDT với 10x là lệnh 100 USDT; phí 0,05% tính trên 100 USDT, tức 0,05 USDT mỗi chiều."),
    ("Giá đã giảm 30% thì không thể giảm thêm nữa nên mua vào là an toàn.", False,
     "Giá giảm 30% vẫn có thể giảm tiếp; giảm từ 100 về 70 rồi thêm 30% nữa là còn 49."),
    ("Chốt lời một phần khi lệnh đã lời giúp giữ lại một phần lợi nhuận nếu giá quay đầu.", True,
     "Chốt bớt một phần thì phần lời đó đã nằm trong tài khoản, dù phần còn lại có bị quét về hòa vốn."),
]


def run_quiz(cfg: dict, dry: bool) -> None:
    """Mỗi tuần 1 bài "Đúng hay sai?" 3 câu từ ngân hàng câu hỏi đã kiểm tra, đáp án ngay cuối bài."""
    if bot.has_posted("quiz"):
        return
    st = load_state()
    k = st.get("quiz_index", 0)
    qs = [QUIZ_BANK[(k * 3 + i) % len(QUIZ_BANK)] for i in range(3)]
    nums = ["1️⃣", "2️⃣", "3️⃣"]
    head = f"🧠 ĐÚNG HAY SAI? · {bot.full_date()}"
    parts = [head, "3 câu kiến thức futures cơ bản. Thử tự trả lời trước khi xem đáp án bên dưới."]
    parts += [f"{nums[i]} {q[0]}" for i, q in enumerate(qs)]
    parts.append("👉 Đáp án:\n" + "\n".join(f"{nums[i]} {'Đúng' if q[1] else 'Sai'} — {q[2]}" for i, q in enumerate(qs)))
    parts += [DISCLAIMER, "#KienThucCrypto #Futures #QuanLyVon #NhatKyTrade"]
    text = "\n\n".join(parts)
    import cards
    img = cards.news_card("Đúng hay sai? 3 câu hỏi kiến thức futures tuần này", [], accent="#a855f7", tag="TRẮC NGHIỆM", date=bot.full_date())
    if dry:
        print(text)
        return
    bot.publish_free(cfg, text, [("quiz.png", img)], kind="quiz")
    st = load_state()
    st["quiz_index"] = k + 1
    save_state(st)


# ======================= 4. TIN VĨ MÔ VỪA RA =======================
def run_macro(cfg: dict, dry: bool) -> None:
    base = cfg.get("MACRO_API", "http://127.0.0.1:5555")
    try:
        s = requests.Session()
        s.post(f"{base}/login", data={"password": cfg.get("FB_WEB_PASSWORD", "")}, timeout=10)
        events = s.get(f"{base}/api/macro-calendar", timeout=20).json().get("events", [])
    except Exception as e:
        log.warning("Lịch vĩ mô lỗi: %s", e)
        return
    st = load_state()
    done = set(st.get("macro_done", []))
    now = dt.datetime.now(dt.timezone.utc)
    fresh = []
    for e in events:
        try:
            t = dt.datetime.fromisoformat(e["scheduled_at_utc"].replace("Z", "+00:00"))
        except Exception:
            continue
        if e.get("impact") == "HIGH" and e.get("actual") and now - dt.timedelta(hours=3) <= t <= now and e["event_id"] not in done:
            fresh.append((t, e))
    if not fresh:
        return
    t0 = min(t for t, _ in fresh)
    k = futures_klines("5m", t0 - dt.timedelta(minutes=5), 100)
    before, last = float(k["open"].iloc[0]), float(k["close"].iloc[-1])
    move = (last - before) / before * 100
    vn = t0.astimezone(dt.timezone(dt.timedelta(hours=7)))
    rows = []
    for _, e in sorted(fresh, key=lambda x: x[0]):
        sv = e.get("surprise")
        sd = ("higher" if sv > 0 else "lower" if sv < 0 else None) if isinstance(sv, (int, float)) else None
        sc = (e.get("scenarios") or {}).get(sd) if sd else None
        rows.append({"name": e.get("short_title") or e["title"], "actual": e["actual"], "forecast": e.get("forecast"),
                     "previous": e.get("previous"), "surprise": sd,
                     "btc_effect": e.get("surprise_direction") or (sc or {}).get("btc_direction"),
                     "why": (sc or {}).get("rationale")})
    lines = [f"🚨 TIN VĨ MÔ MỸ VỪA RA · {bot.full_date(vn.replace(tzinfo=None))}", ""]
    for r in rows:
        tag = {"higher": "🔺 cao hơn dự báo", "lower": "🔻 thấp hơn dự báo"}.get(r["surprise"], "⚖️ sát dự báo")
        lines += [f"📊 {r['name']}: {r['actual']} (dự báo {r['forecast'] or '-'}, kỳ trước {r['previous'] or '-'}) · {tag}"]
        if r["btc_effect"] in ("BULLISH", "BEARISH"):
            lines.append(f"   ↳ Thường {'📈 tốt' if r['btc_effect'] == 'BULLISH' else '📉 xấu'} cho BTC" + (f": {r['why']}" if r["why"] else ""))
    lines += ["", f"₿ BTC phản ứng: ${before:,.0f} → ${last:,.0f} ({move:+.2f}%) từ lúc ra tin"]
    comment = bot.gemini(cfg, "Viết 2 câu tiếng Việt ngắn, có emoji, nhận định nhanh tin vĩ mô vừa ra và phản ứng BTC, nhắc anh em cẩn thận biến động, "
                         "không hứa hẹn, không markdown, không hỏi người đọc. Dữ liệu: " + json.dumps({"events": rows, "btc_move_pct": round(move, 2)}, ensure_ascii=False))
    if comment:
        lines += ["", "💬 " + comment]
    lines += ["", DISCLAIMER, "#Bitcoin #ViMo #NFP #CPI #FOMC #NhatKyTrade"]
    text = "\n".join(lines)
    if dry:
        print(text)
        return
    import cards

    names = ", ".join(r["name"] for r in rows)
    img, photos = cards.make_card(cfg, text, "VĨ MÔ MỸ", accent="#3b82f6",
                                  headline=f"Mỹ vừa công bố {names}: BTC phản ứng {move:+.2f}% ngay sau tin",
                                  queries=["Marriner S. Eccles Federal Reserve Board Building", "Flag of the United States", "Bitcoin coin"])
    text = cards.add_credit(text, photos)
    pid = bot.publish_free(cfg, text, [("vi-mo.png", img)] if img else [], kind="macro")
    st.setdefault("breaking", []).append({"at": dt.datetime.now().isoformat(timespec="seconds"), "post_id": pid,
                                         "title": "Tin vĩ mô Mỹ: " + ", ".join(r["name"] for r in rows), "key": "macro-" + fresh[0][1]["event_id"]})
    st["macro_done"] = (list(done) + [e["event_id"] for _, e in fresh])[-200:]
    save_state(st)


# ======================= 5. BÌNH LUẬN MỚI -> TELEGRAM =======================
def run_comments(cfg: dict, dry: bool) -> None:
    tg, chat = cfg.get("TELEGRAM_BOT_TOKEN"), cfg.get("TELEGRAM_CHAT_ID")
    page, token = cfg["FB_PAGE_ID"], cfg["FB_PAGE_TOKEN"]
    r = requests.get(f"{bot.GRAPH}/{page}/feed", params={"fields": "id,permalink_url,message,comments.limit(25){id,message,from,created_time}",
                                                          "limit": 15, "access_token": token}, timeout=30).json()
    if "error" in r:
        log.warning("Đọc bình luận lỗi: %s", r["error"].get("message"))
        return
    st = load_state()
    seen = set(st.get("comments_seen", []))
    first_run = "comments_seen" not in st
    new = []
    for post in r.get("data", []):
        for c in (post.get("comments") or {}).get("data", []):
            if c["id"] in seen:
                continue
            seen.add(c["id"])
            if (c.get("from") or {}).get("id") == page:
                continue
            new.append((post, c))
    st["comments_seen"] = list(seen)[-2000:]
    save_state(st)
    if first_run or not new:
        return
    for post, c in new:
        who = (c.get("from") or {}).get("name", "Ai đó")
        msg = f"💬 Bình luận mới trên Page\n👤 {who}: {c.get('message', '')[:500]}\n🔗 {post.get('permalink_url', '')}"
        if dry or not tg:
            print(msg)
            continue
        requests.post(f"https://api.telegram.org/bot{tg}/sendMessage", data={"chat_id": chat, "text": msg}, timeout=20)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("job", choices=["results", "reel", "edu", "macro", "comments", "quiz"])
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()
    bot.setup_logging()
    cfg = bot.config()
    try:
        {"results": run_results, "reel": run_reel, "edu": run_edu, "macro": run_macro, "comments": run_comments, "quiz": run_quiz}[args.job](cfg, args.dry)
    except Exception:
        log.exception("Job %s lỗi", args.job)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
