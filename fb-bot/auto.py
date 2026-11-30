"""Các việc tự động thêm cho Page (chạy bằng systemd timer trên server).

  python auto.py results   # 21:00 chấm kèo sáng (chủ nhật kèm tổng kết tuần)
  python auto.py reel      # 07:20 Reels bản tin sáng (chart + giọng đọc AI)
  python auto.py edu       # 12:00 T2/T4/T6 bài kiến thức
  python auto.py macro     # mỗi 10 phút: tin vĩ mô HIGH vừa ra -> đăng ngay
  python auto.py comments  # mỗi 10 phút: bình luận mới -> báo Telegram
Thêm --dry để tạo bài nhưng không đăng.
"""
import argparse
import base64
import datetime as dt
import io
import json
import subprocess
import sys
import tempfile
import wave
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
    for p in (plan["main_plan"], plan["alt_plan"]):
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
    evals = [evaluate(plan["main_plan"], k5), evaluate(plan["alt_plan"], k5)]
    k15 = futures_klines("15m", start)

    def block(p: dict, e: dict, name: str) -> list[str]:
        out = [f"{bot.side_label(p['side'])} · kịch bản {name}",
               f"🎯 Entry {p['entry_from']:,} · 🛑 SL {p['stop_loss']:,} · 🏆 TP2 {p['tp2']:,}",
               RESULT_TEXT[e["result"]] + (f" (khớp lúc {e['filled_at']})" if e["filled_at"] else "")]
        if e["pnl_pct"] is not None:
            out.append(f"💹 Kết quả theo giá: {e['pnl_pct']:+.2f}%" + (" (tạm tính)" if e["result"] in ("RUNNING", "TP1_RUNNING") else ""))
        return out

    lines = [f"📅 {bot.WEEKDAYS[dt.date.today().weekday()]}, {dt.date.today():%d/%m/%Y}  ·  🌙 CHẤM KÈO SÁNG NAY",
             "", f"Kèo BTC đăng lúc {start:%H:%M} hôm nay chạy thế nào rồi anh em? Giá hiện tại ${evals[0]['last']:,}.", LINE]
    lines += block(plan["main_plan"], evals[0], "chính") + [""] + block(plan["alt_plan"], evals[1], "phụ")
    comment = bot.gemini(cfg, "Bạn là admin Page crypto tiếng Việt, xưng mình, gọi anh em. Viết 2 câu ngắn, có emoji, nhận xét thật thà "
                         "kết quả kèo hôm nay (kể cả khi thua thì nói thẳng, rút 1 bài học quản lý vốn). Không hứa hẹn lợi nhuận, "
                         "không markdown, không hỏi người đọc. Dữ liệu: " + json.dumps({"plans": [plan["main_plan"], plan["alt_plan"]], "results": evals}, ensure_ascii=False))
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


# ======================= 2. REELS =======================
W, H = 720, 1280


def slide(title: str, rows: list[tuple[str, str]], footer: str = "") -> Path:
    fig = plt.figure(figsize=(W / 100, H / 100), dpi=100)
    fig.patch.set_facecolor(BG)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, W)
    ax.set_ylim(0, H)
    ax.axis("off")
    ax.text(W / 2, H - 120, PAGE_NAME.upper(), ha="center", color=ORANGE, fontsize=20, fontweight="bold")
    ax.text(W / 2, H - 230, title, ha="center", va="center", color=WHITE, fontsize=34, fontweight="bold", wrap=True)
    y = H - 400
    for text, color in rows:
        ax.text(W / 2, y, text, ha="center", va="center", color={"g": GREEN, "r": RED, "o": ORANGE, "w": WHITE, "s": GREY}[color], fontsize=28)
        y -= 95
    if footer:
        ax.text(W / 2, 140, footer, ha="center", color=GREY, fontsize=16, wrap=True)
    f = Path(tempfile.mkstemp(suffix=".png")[1])
    fig.savefig(f, facecolor=BG)
    plt.close(fig)
    return f


def chart_slide(chart_png: Path) -> Path:
    img = plt.imread(chart_png)
    fig = plt.figure(figsize=(W / 100, H / 100), dpi=100)
    fig.patch.set_facecolor(BG)
    ax = fig.add_axes([0, 0.3, 1, 0.42])
    ax.imshow(img)
    ax.axis("off")
    fig.text(0.5, 0.85, "CHART BTC 4H", ha="center", color=WHITE, fontsize=34, fontweight="bold")
    fig.text(0.5, 0.2, "Vùng entry vẽ sẵn trên chart", ha="center", color=GREY, fontsize=20)
    f = Path(tempfile.mkstemp(suffix=".png")[1])
    fig.savefig(f, facecolor=BG)
    plt.close(fig)
    return f


def tts(cfg: dict, text: str) -> Path | None:
    key = cfg.get("GOOGLE_API_KEY")
    for model in ("gemini-3.8-flash-tts", "gemini-3.1-flash-tts-preview"):
        try:
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                params={"key": key},
                json={"contents": [{"parts": [{"text": "Đọc bằng giọng bản tin, hào hứng, rõ ràng, tốc độ hơi nhanh: " + text}]}],
                      "generationConfig": {"responseModalities": ["AUDIO"],
                                           "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Kore"}}}}},
                timeout=120,
            )
            if r.status_code != 200:
                log.warning("TTS %s lỗi %s", model, r.status_code)
                continue
            part = r.json()["candidates"][0]["content"]["parts"][0]["inlineData"]
            raw = base64.b64decode(part["data"])
            f = Path(tempfile.mkstemp(suffix=".wav")[1])
            if raw[:4] == b"RIFF":
                f.write_bytes(raw)
            else:  # PCM 16-bit mono 24kHz
                with wave.open(str(f), "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(24000)
                    w.writeframes(raw)
            return f
        except Exception as e:
            log.warning("TTS %s lỗi: %s", model, e)
    return None


def audio_seconds(f: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)], capture_output=True, text=True)
    return float(out.stdout.strip())


def build_reel(cfg: dict, day: Path) -> tuple[Path, str]:
    data = json.loads((day / "data.json").read_text())
    b, p, q = data["btc"], data["btc"]["main_plan"], data["btc"]["alt_plan"]
    btc = next(t for t in data["prices"] if t["symbol"] == "BTC")
    side_vi = lambda s: "LONG" if s == "long" else "SHORT"  # noqa: E731
    col = lambda s: "g" if s == "long" else "r"  # noqa: E731
    pct = btc["change_24h"]
    slides = [
        slide(f"BẢN TIN CRYPTO\n{dt.date.today():%d/%m/%Y}", [(f"BTC ${btc['price']:,.0f}", "w"), (f"{pct:+.2f}% 24h", "g" if pct >= 0 else "r")],
              "Kèo BTC theo vùng thanh lý"),
        slide("GIÁ HÔM NAY", [(f"{t['symbol']}  ${t['price']:,.2f}  {t['change_24h']:+.2f}%", "g" if t["change_24h"] >= 0 else "r") for t in data["prices"]]),
        chart_slide(day / "chart.png"),
        slide(f"KÈO CHÍNH: {side_vi(p['side'])}", [(f"Entry  {p['entry_from']:,}", col(p["side"])), (f"Stop loss  {p['stop_loss']:,}", "s"),
                                                (f"TP1  {p['tp1']:,}", "w"), (f"TP2  {p['tp2']:,}", "o")]),
        slide(f"KÈO PHỤ: {side_vi(q['side'])}", [(f"Entry  {q['entry_from']:,}", col(q["side"])), (f"Stop loss  {q['stop_loss']:,}", "s"),
                                               (f"TP2  {q['tp2']:,}", "o")]),
    ]
    macro = (data.get("macro") or {}).get("upcoming", [])[:3]
    if macro:
        slides.append(slide("LỊCH VĨ MÔ MỸ", [(f"{e['time_vn']}  {e['name']}", "r" if e["impact"] == "HIGH" else "o") for e in macro], "Giờ Việt Nam"))
    slides.append(slide("QUẢN LÝ VỐN", [("Mỗi lệnh 1-2% tài khoản", "w"), ("Luôn đặt stop loss", "o"), ("Tối nay 21h chấm kèo", "g")],
                        "Góc nhìn cá nhân, không phải lời khuyên đầu tư"))

    script = bot.gemini(cfg, "Viết lời đọc tiếng Việt cho video Reels 40-50 giây (khoảng 110-130 từ), giọng bản tin crypto gần gũi, gọi 'anh em'. "
                        "Câu đầu phải gây chú ý ngay (3 giây đầu). Đọc giá BTC, kèo chính và kèo phụ (entry, stop loss, TP2), lịch vĩ mô quan trọng nếu có, "
                        "nhắc quản lý vốn, cuối cùng nói 'tối nay 21 giờ mình chấm kèo, follow Page để xem'. Số đọc tự nhiên (61 nghìn 6 trăm 62). "
                        "Không emoji, không markdown, chỉ trả lời đọc. Dữ liệu: " + json.dumps({"btc": btc, "main": p, "alt": q, "macro": macro}, ensure_ascii=False),
                        temperature=0.7)
    if not script:
        script = (f"Chào anh em, bản tin crypto ngày {dt.date.today():%d/%m}. Bitcoin đang ở {btc['price']:,.0f} đô. "
                  f"Kèo chính {side_vi(p['side'])} ở {p['entry_from']:,}, stop loss {p['stop_loss']:,}, chốt lời {p['tp2']:,}. "
                  f"Kèo phụ {side_vi(q['side'])} ở {q['entry_from']:,}. Nhớ quản lý vốn. Tối nay 21 giờ mình chấm kèo, follow Page để xem nhé.")
    audio = tts(cfg, script)
    total = audio_seconds(audio) + 0.8 if audio else 36.0
    total = min(max(total, 15.0), 88.0)
    per = total / len(slides)
    lst = Path(tempfile.mkstemp(suffix=".txt")[1])
    lst.write_text("".join(f"file '{s}'\nduration {per:.3f}\n" for s in slides) + f"file '{slides[-1]}'\n")
    out = day / "reel.mp4"
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst)]
    if audio:
        cmd += ["-i", str(audio)]
    else:
        cmd += ["-f", "lavfi", "-t", f"{total:.2f}", "-i", "anullsrc=r=44100:cl=stereo"]
    cmd += ["-vf", f"scale={W}:{H},format=yuv420p,fps=30", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-t", f"{total:.2f}", "-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True)
    for f in slides + [lst] + ([audio] if audio else []):
        f.unlink(missing_ok=True)
    caption = (f"⚡ Kèo BTC {dt.date.today():%d/%m}: {side_vi(p['side'])} {p['entry_from']:,} | SL {p['stop_loss']:,} | TP {p['tp2']:,}\n"
               f"🌙 21h tối nay chấm kèo, follow Page để xem kết quả!\n\n{DISCLAIMER}\n#Bitcoin #BTC #Crypto #NhatKyTrade #Reels")
    return out, caption


def publish_reel(cfg: dict, video: Path, caption: str) -> str:
    page, token = cfg["FB_PAGE_ID"], cfg["FB_PAGE_TOKEN"]
    start = requests.post(f"{bot.GRAPH}/{page}/video_reels", data={"upload_phase": "start", "access_token": token}, timeout=60).json()
    if "video_id" not in start:
        raise RuntimeError(f"Reels start lỗi: {start}")
    vid = start["video_id"]
    data = video.read_bytes()
    up = requests.post(start.get("upload_url") or f"https://rupload.facebook.com/video-upload/v21.0/{vid}",
                       headers={"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(len(data))}, data=data, timeout=300).json()
    if not up.get("success"):
        raise RuntimeError(f"Reels upload lỗi: {up}")
    fin = requests.post(f"{bot.GRAPH}/{page}/video_reels", data={"upload_phase": "finish", "video_id": vid, "video_state": "PUBLISHED",
                                                                  "description": caption, "access_token": token}, timeout=60).json()
    if not fin.get("success"):
        raise RuntimeError(f"Reels finish lỗi: {fin}")
    bot.log_post(vid, "reel")
    log.info("Đã đăng Reels: video %s", vid)
    return vid


def run_reel(cfg: dict, dry: bool) -> None:
    day = bot.today_dir()
    if bot.has_posted("reel"):
        log.info("Hôm nay đã đăng Reels")
        return
    import time
    for _ in range(30):  # đợi bài 7:00 đăng xong để Reels dùng đúng kèo đó (tối đa 15 phút)
        if bot.has_posted("daily"):
            break
        time.sleep(30)
    if not (day / "data.json").exists():
        bot.generate(cfg)
    video, caption = build_reel(cfg, day)
    log.info("Đã tạo Reels %s (%.0fs)", video, audio_seconds(video))
    if not dry:
        publish_reel(cfg, video, caption)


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
    text = bot.gemini(cfg, f"""Bạn là admin Facebook Page "{PAGE_NAME}" (chia sẻ tin crypto và nhật ký trade), xưng "mình", gọi "anh em".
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
    img = edu_card(topic, n + 1)
    if dry:
        print(text)
        (bot.today_dir() / "edu.png").write_bytes(img)
        return
    bot.publish_free(cfg, text, [("edu.png", img)], kind="edu")
    st["edu_index"] = n + 1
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
    lines = [f"🚨 TIN VĨ MÔ MỸ VỪA RA · {vn:%H:%M} {vn:%d/%m}", ""]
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
    bot.publish_free(cfg, text, [], kind="macro")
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
    ap.add_argument("job", choices=["results", "reel", "edu", "macro", "comments"])
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()
    bot.setup_logging()
    cfg = bot.config()
    try:
        {"results": run_results, "reel": run_reel, "edu": run_edu, "macro": run_macro, "comments": run_comments}[args.job](cfg, args.dry)
    except Exception:
        log.exception("Job %s lỗi", args.job)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
