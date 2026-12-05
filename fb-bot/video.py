"""Máy làm video Reels: mỗi video tự đổi phong cách (màu, bố cục, chuyển cảnh, phụ đề) so với các video gần nhất.

story = {
  "scenes": [  # mỗi cảnh 1 ý; "say" = lời đọc của cảnh đó (thời lượng cảnh theo độ dài lời đọc)
    {"type": "hook", "text": "...", "say": "..."},
    {"type": "bullets", "title": "...", "items": [["...", "g|r|a|w|s"], ...], "say": "..."},
    {"type": "number", "title": "...", "value": "$59,600", "sub": "+1.2% 24h", "color": "g|r|a|w", "say": "..."},
    {"type": "chart", "title": "...", "image": "path.png", "say": "..."},
    {"type": "plan", "side": "long|short", "entry": 1, "sl": 1, "tp1": 1, "tp2": 1, "say": "..."},
    {"type": "cta", "text": "...", "say": "..."},
  ]
}
"""
import base64
import datetime as dt
import random
import re
import subprocess
import tempfile
import textwrap
import wave
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import requests  # noqa: E402

import bot  # noqa: E402
from bot import PAGE_NAME, log  # noqa: E402

W, H, FPS = 720, 1280, 30
XFADE = 0.45
FONT_DIR = str(Path(matplotlib.get_data_path()) / "fonts" / "ttf")
FONT = "DejaVu Sans"

STYLES = {
    "breaking": {"bg": "#140000", "bg2": "#4a0000", "accent": "#ff3b30", "text": "#ffffff", "hi": "#ffd60a", "label": "TIN NÓNG"},
    "neon": {"bg": "#0b0221", "bg2": "#3a0ca3", "accent": "#00f0ff", "text": "#ffffff", "hi": "#ff4fd8", "label": "CRYPTO NEWS"},
    "gold": {"bg": "#050505", "bg2": "#2e2300", "accent": "#f7c948", "text": "#ffffff", "hi": "#f7c948", "label": "NHẬT KÝ TRADE"},
    "ocean": {"bg": "#021526", "bg2": "#0a4d8c", "accent": "#5fd1ff", "text": "#ffffff", "hi": "#f9e076", "label": "BẢN TIN"},
    "matrix": {"bg": "#000a00", "bg2": "#004d1a", "accent": "#39ff14", "text": "#eaffea", "hi": "#39ff14", "label": "MARKET"},
    "sunset": {"bg": "#1a0b2e", "bg2": "#9d174d", "accent": "#ff8c42", "text": "#ffffff", "hi": "#ffd166", "label": "CRYPTO"},
    "ice": {"bg": "#0f172a", "bg2": "#334155", "accent": "#a5f3fc", "text": "#ffffff", "hi": "#fde047", "label": "PHÂN TÍCH"},
}
LAYOUTS = ["center", "left", "card"]
TRANSITIONS = ["fade", "slideleft", "slideup", "circleopen", "wipeleft", "smoothleft", "smoothup", "radial", "dissolve", "zoomin", "hblur", "diagtl"]
SUB_POS = [("b1", 2, 175), ("b2", 2, 225), ("b3", 2, 270)]  # phụ đề luôn ở vùng dưới, nội dung vẽ phía trên H*0.36
GREEN, RED = "#22c55e", "#ef4444"


# ---------------- chọn phong cách không lặp ----------------
def pick_look(state: dict, prefer: str | None = None) -> dict:
    hist = state.get("video_history", [])[-4:]
    used_styles = [h.get("style") for h in hist]
    styles = [s for s in STYLES if s not in used_styles] or list(STYLES)
    style = prefer if prefer in STYLES and prefer not in used_styles[-1:] else random.choice(styles)
    last = hist[-1] if hist else {}
    layout = random.choice([x for x in LAYOUTS if x != last.get("layout")] or LAYOUTS)
    sub = random.choice([x for x in SUB_POS if x[0] != last.get("sub")] or SUB_POS)
    trans = random.sample(TRANSITIONS, 6)
    return {"style": style, "layout": layout, "sub": sub[0], "sub_align": sub[1], "sub_margin": sub[2],
            "transitions": trans, "zoom_in": random.random() < 0.6, "seed": random.randint(1, 10**6)}


def remember_look(state: dict, look: dict, hook: str) -> None:
    state.setdefault("video_history", []).append({k: look[k] for k in ("style", "layout", "sub")})
    state["video_history"] = state["video_history"][-20:]
    state.setdefault("hooks", []).append(hook)
    state["hooks"] = state["hooks"][-30:]


# ---------------- vẽ cảnh ----------------
def _bg(ax, st: dict, seed: int, scene_i: int) -> None:
    rng = np.random.default_rng(seed + scene_i)
    grad = np.linspace(0, 1, 256).reshape(-1, 1)
    c1, c2 = np.array(matplotlib.colors.to_rgb(st["bg"])), np.array(matplotlib.colors.to_rgb(st["bg2"]))
    img = c1 + (c2 - c1) * grad[::-1] ** 1.6
    ax.imshow(img[:, None, :].repeat(8, axis=1), extent=[0, W, 0, H], aspect="auto", zorder=0)
    kind = seed % 3
    acc = st["accent"]
    if kind == 0:  # chấm sáng
        xs, ys = rng.uniform(0, W, 60), rng.uniform(0, H, 60)
        ax.scatter(xs, ys, s=rng.uniform(2, 18, 60), color=acc, alpha=0.18, zorder=1)
    elif kind == 1:  # đường chéo
        for k in range(-H, W, 90):
            ax.plot([k, k + H], [0, H], color=acc, alpha=0.05, lw=2, zorder=1)
    else:  # sóng giá
        x = np.linspace(0, W, 200)
        y = H * 0.08 + np.cumsum(rng.normal(0, 6, 200))
        ax.plot(x, y, color=acc, alpha=0.25, lw=3, zorder=1)
        ax.fill_between(x, 0, y, color=acc, alpha=0.06, zorder=1)


def _label(ax, st: dict, layout: str, date: str = "") -> None:
    x = 40 if layout == "left" else W / 2
    ha = "left" if layout == "left" else "center"
    ax.text(x, H - 95, f"  {st['label']}  ", ha=ha, va="center", color=st["bg"], fontsize=17, fontweight="bold",
            bbox={"boxstyle": "round,pad=0.45", "fc": st["accent"], "ec": "none"}, zorder=5)
    if date:
        ax.text(x, H - 140, date, ha=ha, va="center", color=st["text"], fontsize=17, fontweight="bold", alpha=0.9, zorder=5)
    ax.text(W / 2, 45, PAGE_NAME, ha="center", va="center", color=st["text"], alpha=0.55, fontsize=15, zorder=5)


def _wrap(text: str, width: int) -> str:
    return "\n".join(textwrap.wrap(text, width=width)) or text


def _color(st: dict, c: str) -> str:
    return {"g": GREEN, "r": RED, "a": st["accent"], "h": st["hi"], "w": st["text"], "s": "#9ca3af"}.get(c, st["text"])


def _ease(p: float) -> float:
    p = min(max(p, 0.0), 1.0)
    return 1 - (1 - p) ** 3


def render_scene(scene: dict, look: dict, i: int, size: tuple[int, int] = (W, H), anim: dict | None = None) -> Path:
    """anim = {"p": 0..1 tiến độ hiệu ứng, "reveal": số ý đã hiện}. None = khung cuối (đầy đủ)."""
    anim = anim or {}
    p = _ease(anim.get("p", 1.0))
    st = STYLES[look["style"]]
    sw, sh = size
    fig = plt.figure(figsize=(sw / 100, sh / 100), dpi=100)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, W)
    ax.set_ylim(0, H)
    ax.axis("off")
    _bg(ax, st, look["seed"], i)
    if scene.get("photo"):
        try:
            import cards

            bgimg = cards.blurred_background(scene["photo"], W, H, dim=0.38 + 0.12 * (1 - p))
            ax.imshow(np.asarray(bgimg), extent=[0, W, 0, H], zorder=1)
            ax.add_patch(plt.Rectangle((0, 0), W, H * 0.42, fc=st["bg"], alpha=0.55, zorder=1))
        except Exception as e:
            log.warning("Ảnh nền video lỗi: %s", e)
    lay = look["layout"]
    left = lay == "left"
    x0, ha = (50, "left") if left else (W / 2, "center")
    t = scene["type"]
    if lay == "card" and t not in ("hook", "candles", "chart"):
        ax.add_patch(plt.Rectangle((30, 260), W - 60, H - 470, fc="#000000", alpha=0.35, ec=st["accent"], lw=2, zorder=2))

    def title(txt: str, y: float = H - 220) -> None:
        ax.text(x0, y, _wrap(txt.upper(), 20), ha=ha, va="top", color=st["accent"], fontsize=34, fontweight="bold", zorder=4)

    if t == "hook":
        if look.get("date"):
            ax.text(x0, H * 0.80, look["date"], ha=ha, va="center", color=st["hi"], fontsize=26, fontweight="bold", zorder=4)
        ax.add_patch(plt.Rectangle((0 if not left else 0, H * 0.45), W * p, 10, fc=st["accent"], zorder=3))
        fs = 46 * (1 + 0.35 * (1 - p))
        ax.text(x0, H * 0.62, _wrap(scene["text"].upper(), 13), ha=ha, va="center", color=st["text"], alpha=min(1, 0.2 + p),
                fontsize=fs, fontweight="bold", linespacing=1.15, zorder=4)
        if scene.get("sub") and p > 0.6:
            ax.text(x0, H * 0.43, _wrap(scene["sub"], 30), ha=ha, va="top", color=st["hi"], fontsize=24, fontweight="bold", zorder=4)
    elif t == "bullets":
        title(scene["title"])
        reveal = anim.get("reveal", len(scene["items"]))
        y = H - 400
        for k, (txt, c) in enumerate(scene["items"][:4]):
            if k >= reveal:
                break
            last = k == reveal - 1
            dx, al = (70 * (1 - p), min(1, 0.15 + p)) if last else (0, 1)
            wrapped = _wrap(txt, 26)
            n = wrapped.count("\n") + 1
            bx = (50 if left or lay == "card" else 60) + dx
            ax.add_patch(plt.Circle((bx + 12, y - 4), 12, color=_color(st, c), alpha=al, zorder=4))
            ax.text(bx + 40, y, wrapped, ha="left", va="top" if n > 1 else "center", color=st["text"], alpha=al,
                    fontsize=26, linespacing=1.2, zorder=4)
            y -= 50 + 40 * n
            if y < H * 0.39:
                break
    elif t == "number":
        title(scene["title"], H - 260)
        if scene.get("num") is not None:
            v = scene["num"] * (0.97 + 0.03 * p)
            txt = scene.get("fmt", "{:,.0f}").format(v)
        else:
            txt = scene["value"]
        ax.text(x0, H * 0.60, txt, ha=ha, va="center", color=_color(st, scene.get("color", "w")), fontsize=76, fontweight="bold", zorder=4)
        if scene.get("sub"):
            ax.text(x0, H * 0.53, _wrap(scene["sub"], 30), ha=ha, va="top", color=st["text"], fontsize=26, zorder=4)
        ser = scene.get("series") or []
        if len(ser) > 3:
            n = max(2, int(len(ser) * p))
            lo, hi = min(ser), max(ser)
            xs = np.linspace(60, W - 60, len(ser))[:n]
            ys = H * 0.38 + (np.array(ser[:n]) - lo) / ((hi - lo) or 1) * H * 0.08
            col = _color(st, scene.get("color", "a"))
            ax.plot(xs, ys, color=col, lw=4, solid_capstyle="round", zorder=4)
            ax.fill_between(xs, H * 0.375, ys, color=col, alpha=0.15, zorder=3)
            ax.add_patch(plt.Circle((xs[-1], ys[-1]), 9, color=col, zorder=5))
    elif t == "candles":
        title(scene["title"], H - 200)
        o = scene["ohlc"]
        n = max(1, int(len(o) * min(1, p / 0.85 if p < 1 else 1)))
        lv_prices = [lv[0] for lv in scene.get("levels", [])]
        lo = min([c[2] for c in o] + lv_prices)
        hi = max([c[1] for c in o] + lv_prices)
        pad = (hi - lo) * 0.06
        lo, hi = lo - pad, hi + pad
        y0, y1, x_0, x_1 = H * 0.38, H * 0.80, 40, W - 150
        Y = lambda v: y0 + (v - lo) / (hi - lo) * (y1 - y0)  # noqa: E731
        ax.add_patch(plt.Rectangle((x_0 - 10, y0 - 10), W - 40 - x_0 + 30, y1 - y0 + 20, fc="#000000", alpha=0.45, ec="none", zorder=2))
        cw = (x_1 - x_0) / len(o)
        for k in range(n):
            op, hg, lw_, cl = o[k]
            col = GREEN if cl >= op else RED
            cx = x_0 + (k + 0.5) * cw
            ax.plot([cx, cx], [Y(lw_), Y(hg)], color=col, lw=1.6, zorder=4)
            ax.add_patch(plt.Rectangle((cx - cw * 0.35, Y(min(op, cl))), cw * 0.7, max(Y(max(op, cl)) - Y(min(op, cl)), 1.5), color=col, zorder=4))
        last = o[n - 1][3]
        ax.plot([x_0, x_1], [Y(last), Y(last)], color=st["hi"], lw=1, ls=":", alpha=0.7, zorder=4)
        ax.text(x_0 + 6, Y(last) + 14, f"Giá {last:,.0f}", va="bottom", color="#000", fontsize=15, fontweight="bold",
                bbox={"boxstyle": "round,pad=0.3", "fc": st["hi"], "ec": "none"}, zorder=6)
        if p > 0.85:
            for price, name, c in scene.get("levels", []):
                ax.plot([x_0, x_1], [Y(price), Y(price)], color=_color(st, c), lw=2, ls="--", zorder=5)
                ax.text(x_1 + 8, Y(price), f"{name} {price:,.0f}", va="center", color=_color(st, c), fontsize=13, fontweight="bold", zorder=6)
        if scene.get("sub"):
            ax.text(W / 2, y0 - 30, _wrap(scene["sub"], 34), ha="center", va="top", color=st["hi"], fontsize=22, fontweight="bold", zorder=4)
    elif t == "bars":
        title(scene["title"])
        items = scene["items"]
        m = max(abs(v) for _, v in items) or 1
        y = H - 420
        mid = W * 0.5
        for name, v in items:
            col = GREEN if v >= 0 else RED
            ln = (W * 0.24) * abs(v) / m * p
            ax.add_patch(plt.Rectangle((mid if v >= 0 else mid - ln, y - 30), ln, 60, color=col, alpha=0.9, zorder=4))
            ax.text(mid - 15 if v >= 0 else mid + 15, y, name, ha="right" if v >= 0 else "left", va="center", color=st["text"], fontsize=26, fontweight="bold", zorder=5)
            ax.text(mid + (ln + 12 if v >= 0 else -ln - 12), y, f"{v * p:+.2f}%", ha="left" if v >= 0 else "right", va="center", color=col, fontsize=24, fontweight="bold", zorder=5)
            y -= 110
        ax.plot([mid, mid], [y + 60, H - 360], color=st["text"], alpha=0.4, lw=2, zorder=3)
    elif t == "chart":
        title(scene["title"], H - 230)
        img = plt.imread(scene["image"])
        ih, iw = img.shape[:2]
        dw = W - 40
        dh = dw * ih / iw
        ax.imshow(img, extent=[20, 20 + dw, H * 0.6 - dh / 2, H * 0.6 + dh / 2], zorder=4)
    elif t == "plan":
        long = scene["side"] == "long"
        col = GREEN if long else RED
        ax.text(x0, H - 220, ("KÈO LONG" if long else "KÈO SHORT"), ha=ha, va="top", color=col, fontsize=58, fontweight="bold", zorder=4)
        if scene.get("sub"):
            ax.text(x0, H - 330, _wrap(scene["sub"], 28), ha=ha, va="top", color=st["text"], fontsize=23, zorder=4)
        rows = [("ENTRY", scene["entry"], st["hi"]), ("STOP LOSS", scene["sl"], RED), ("TP1", scene["tp1"], st["text"]), ("TP2", scene["tp2"], GREEN)]
        reveal = anim.get("reveal", 4)
        y = H - 450
        for k, (name, val, c) in enumerate(rows):
            if k >= reveal:
                break
            dx, al = (90 * (1 - p), min(1, 0.15 + p)) if k == reveal - 1 else (0, 1)
            ax.add_patch(plt.Rectangle((50 + dx, y - 55), W - 100, 105, fc="#000000", alpha=0.4 * al, ec=c, lw=2.5, zorder=3))
            ax.text(80 + dx, y, name, ha="left", va="center", color="#cbd5e1", alpha=al, fontsize=26, fontweight="bold", zorder=4)
            ax.text(W - 80 + dx, y, f"{val:,}", ha="right", va="center", color=c, alpha=al, fontsize=40, fontweight="bold", zorder=4)
            y -= 125
    elif t == "cta":
        ax.text(W / 2, H * 0.68, _wrap(scene["text"].upper(), 13), ha="center", va="center", color=st["text"], fontsize=42, fontweight="bold", zorder=4)
        ax.text(W / 2, H * 0.52, PAGE_NAME, ha="center", va="center", color=st["bg"], fontsize=30 * (1 + 0.08 * (1 - p)), fontweight="bold",
                bbox={"boxstyle": "round,pad=0.6", "fc": st["accent"], "ec": "none"}, zorder=4)
        ax.text(W / 2, H * 0.44, "Góc nhìn cá nhân, không phải lời khuyên đầu tư", ha="center", color="#9ca3af", fontsize=17, zorder=4)
    _label(ax, st, lay, "" if t == "hook" else look.get("date", ""))
    f = Path(tempfile.mkstemp(suffix=".png")[1])
    fig.savefig(f, dpi=100)
    plt.close(fig)
    return f


ANIM_FPS = 15


def keyframes(scene: dict, dur: float) -> list[tuple[dict, float]]:
    """Danh sách (anim, giây) cho 1 cảnh; tổng = dur."""
    f = 1 / ANIM_FPS
    t = scene["type"]
    out: list[tuple[dict, float]] = []

    def sweep(n: int, extra: dict | None = None) -> None:
        for k in range(1, n + 1):
            out.append(({"p": k / n, **(extra or {})}, f))

    if t == "hook":
        sweep(7)
    elif t in ("bullets", "plan"):
        n = 4 if t == "plan" else min(len(scene["items"]), 4)
        gap = max((dur - 0.25) / n, 0.35)
        out.append(({"reveal": 0}, 0.2))
        for k in range(1, n + 1):
            sweep(4, {"reveal": k})
            hold = gap - 4 * f
            if hold > 0:
                out.append(({"reveal": k, "p": 1}, hold))
    elif t in ("number", "bars"):
        sweep(12)
    elif t == "candles":
        sweep(int(min(dur * 0.6, 3.5) * ANIM_FPS))
    elif t == "cta":
        sweep(5)
    used = sum(d for _, d in out)
    if used < dur:
        out.append(({"p": 1}, dur - used))
    else:  # cảnh quá ngắn: co lại cho khớp thời lượng
        k = dur / used
        out = [(a, d * k) for a, d in out]
    return out


# ---------------- giọng đọc ----------------
def spoken_news_intro(when: dt.datetime | None = None) -> str:
    """Câu mở đầu ngắn, tự nhiên; ngày luôn đứng trước nội dung video."""
    now = when or dt.datetime.now()
    return f"Tin tức {bot.WEEKDAYS[now.weekday()]}, ngày {now.day} tháng {now.month} năm {now.year}"


def scenes_with_news_intro(scenes: list[dict], when: dt.datetime | None = None) -> list[dict]:
    """Sao chép danh sách cảnh và chèn ngày vào đầu lời đọc cảnh đầu tiên."""
    prepared = [dict(scene) for scene in scenes]
    if prepared:
        first = prepared[0].get("say", "").strip()
        prepared[0]["say"] = f"{spoken_news_intro(when)}. {first}".strip()
    return prepared


def tts(cfg: dict, text: str) -> Path | None:
    key = cfg.get("GOOGLE_API_KEY")
    if not key:
        return None
    voice = random.choice(["Kore", "Puck", "Charon", "Fenrir", "Aoede"]) if cfg.get("TTS_RANDOM_VOICE") else "Puck"
    for model in ("gemini-3.8-flash-tts", "gemini-3.1-flash-tts-preview", "gemini-2.5-flash-preview-tts"):
        try:
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent", params={"key": key},
                # Chỉ gửi đúng lời đọc: model TTS hay đọc to cả câu hướng dẫn nếu gửi kèm.
                json={"contents": [{"parts": [{"text": text}]}],
                      "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}}},
                timeout=150)
            if r.status_code != 200:
                log.warning("TTS %s lỗi %s", model, r.status_code)
                continue
            raw = base64.b64decode(r.json()["candidates"][0]["content"]["parts"][0]["inlineData"]["data"])
            f = Path(tempfile.mkstemp(suffix=".wav")[1])
            if raw[:4] == b"RIFF":
                f.write_bytes(raw)
            else:
                with wave.open(str(f), "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(24000)
                    w.writeframes(raw)
            return f
        except Exception as e:
            log.warning("TTS %s lỗi: %s", model, e)
    return None


def duration(f: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)], capture_output=True, text=True)
    return float(out.stdout.strip())


# ---------------- phụ đề ----------------
def _ass_time(t: float) -> str:
    h, rem = divmod(max(t, 0), 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _chunks(text: str, max_words: int = 6) -> list[str]:
    out = []
    for part in re.split(r"(?<=[.!?,;:])\s+", text.strip()):
        words = part.split()
        while words:
            out.append(" ".join(words[:max_words]))
            words = words[max_words:]
    return [c for c in out if c]


def _digits(text: str) -> str:
    """Phụ đề hiện số: '63 nghìn không trăm lẻ 8' -> '63,008', '61 nghìn 773' -> '61,773'."""
    def f(m):
        k, r = int(m.group(1)), int(m.group(2) or 0)
        return f"{k * 1000 + r:,}"
    return re.sub(r"\b(\d{1,3}) nghìn(?: không trăm(?: lẻ)?)?(?: (\d{1,3}))?\b", f, text)


def _ass_color(hex_: str) -> str:
    r, g, b = hex_[1:3], hex_[3:5], hex_[5:7]
    return f"&H00{b}{g}{r}".upper()


def build_ass(scenes: list[dict], starts: list[float], durs: list[float], look: dict) -> Path:
    st = STYLES[look["style"]]
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: S,{FONT},50,{_ass_color(st['text'])},&H000000FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,5,2,{look['sub_align']},40,40,{look['sub_margin']},1
Style: K,{FONT},50,{_ass_color(st['hi'])},&H000000FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,5,2,{look['sub_align']},40,40,{look['sub_margin']},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    for sc, t0, d in zip(scenes, starts, durs):
        cs = _chunks(_digits(sc["say"]))
        total = sum(len(c) for c in cs) or 1
        t = t0 + 0.05
        for k, c in enumerate(cs):
            dd = d * len(c) / total
            style = "K" if k % 3 == 1 else "S"
            fx = r"{\fad(60,40)\fscx85\fscy85\t(0,140,\fscx108\fscy108)\t(140,260,\fscx100\fscy100)}"
            lines.append(f"Dialogue: 0,{_ass_time(t)},{_ass_time(t + dd - 0.03)},{style},,0,0,0,,{fx}{c.upper()}")
            t += dd
    f = Path(tempfile.mkstemp(suffix=".ass")[1])
    f.write_text(head + "\n".join(lines) + "\n", encoding="utf-8")
    return f


# ---------------- ghép video ----------------
def make_video(cfg: dict, story: dict, look: dict, out: Path) -> float:
    now = dt.datetime.now()
    look.setdefault("date", bot.full_date(now))
    scenes = scenes_with_news_intro(story["scenes"], now)
    script = " ".join(s["say"] for s in scenes)
    audio = tts(cfg, script)
    if audio is None:
        raise RuntimeError("Không tạo được giọng đọc (TTS lỗi), không làm video kém chất lượng")
    D = duration(audio) + 0.6
    weights = [max(len(s["say"]), 25) for s in scenes]
    durs = [D * w / sum(weights) for w in weights]
    starts = [sum(durs[:i]) for i in range(len(durs))]
    pngs, lists = [], []
    for i, (sc, d) in enumerate(zip(scenes, durs)):
        ln = d + (XFADE if i < len(scenes) - 1 else 0)
        frames = keyframes(sc, ln)
        files = [render_scene(sc, look, i, anim=a) for a, _ in frames]
        pngs += files
        lst = Path(tempfile.mkstemp(suffix=".txt")[1])
        lst.write_text("".join(f"file '{fp}'\nduration {dd:.4f}\n" for fp, (_, dd) in zip(files, frames)) + f"file '{files[-1]}'\n")
        lists.append(lst)
    log.info("Đã vẽ %d khung hình cho %d cảnh", len(pngs), len(scenes))
    ass = build_ass(scenes, starts, durs, look)
    st = STYLES[look["style"]]

    cmd = ["nice", "-n", "19", "ffmpeg", "-y", "-loglevel", "error", "-threads", "1"]
    for i, lst in enumerate(lists):
        cmd += ["-f", "concat", "-safe", "0", "-i", str(lst)]
    cmd += ["-i", str(audio)]
    fc = []
    for i, d in enumerate(durs):
        ln = d + (XFADE if i < len(durs) - 1 else 0)
        frames = int(ln * FPS) + 2
        rate = 0.06 / frames
        z = f"min(1+{rate:.6f}*on,1.06)" if (look["zoom_in"] ^ (i % 2 == 1)) else f"max(1.06-{rate:.6f}*on,1)"
        fc.append(f"[{i}:v]fps={FPS},trim=duration={ln:.3f},setpts=PTS-STARTPTS,scale={int(W * 1.12)}:{int(H * 1.12)},"
                  f"zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={W}x{H}:fps={FPS},setsar=1,format=yuv420p[v{i}]")
    prev = "v0"
    for i in range(1, len(scenes)):
        tr = look["transitions"][(i - 1) % len(look["transitions"])]
        fc.append(f"[{prev}][v{i}]xfade=transition={tr}:duration={XFADE}:offset={starts[i]:.3f}[x{i}]")
        prev = f"x{i}"
    fc.append(f"color=c={st['accent']}:s={W}x10:r={FPS}:d={D:.3f}[bar]")
    fc.append(f"[{prev}][bar]overlay=x='-w+w*t/{D:.3f}':y=0:shortest=1[pb]")
    ass_path = str(ass).replace(":", r"\:")
    fc.append(f"[pb]subtitles='{ass_path}':fontsdir='{FONT_DIR}'[vout]")
    # tiếng "vút" nhỏ ở mỗi lần chuyển cảnh cho video có nhịp
    na = len(lists)
    nw = len(starts) - 1
    if nw > 0:
        fc.append(f"anoisesrc=d=0.45:color=pink:amplitude=0.5:r=44100,highpass=f=700,lowpass=f=7000,"
                  f"afade=t=in:d=0.18,afade=t=out:st=0.18:d=0.27,volume=0.16,asplit={nw}" + "".join(f"[w{k}]" for k in range(nw)))
        for k in range(nw):
            ms = max(int((starts[k + 1] - 0.2) * 1000), 0)
            fc.append(f"[w{k}]adelay={ms}|{ms}[wd{k}]")
        fc.append(f"[{na}:a]aresample=44100,aformat=channel_layouts=stereo[voice]")
        fc.append("[voice]" + "".join(f"[wd{k}]" for k in range(nw)) + f"amix=inputs={nw + 1}:duration=first:normalize=0[aout]")
        amap = "[aout]"
    else:
        amap = f"{na}:a"
    cmd += ["-filter_complex", ";".join(fc), "-map", "[vout]", "-map", amap,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-t", f"{D:.3f}", "-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True)
    for f in pngs + lists + [ass, audio]:
        f.unlink(missing_ok=True)
    return D


def publish_reel(cfg: dict, video: Path, caption: str, kind: str = "reel") -> str:
    page, token = cfg["FB_PAGE_ID"], cfg["FB_PAGE_TOKEN"]
    start = requests.post(f"{bot.GRAPH}/{page}/video_reels", data={"upload_phase": "start", "access_token": token}, timeout=60).json()
    if "video_id" not in start:
        raise RuntimeError(f"Reels start lỗi: {start}")
    vid = start["video_id"]
    data = video.read_bytes()
    up = requests.post(start["upload_url"], headers={"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(len(data))},
                       data=data, timeout=300).json()
    if not up.get("success"):
        raise RuntimeError(f"Reels upload lỗi: {up}")
    fin = requests.post(f"{bot.GRAPH}/{page}/video_reels", data={"upload_phase": "finish", "video_id": vid, "video_state": "PUBLISHED",
                                                                  "description": caption, "access_token": token}, timeout=60).json()
    if not fin.get("success"):
        raise RuntimeError(f"Reels finish lỗi: {fin}")
    bot.log_post(vid, kind)
    log.info("Đã đăng Reels (%s): https://www.facebook.com/reel/%s", kind, vid)
    try:
        publish_story(cfg, video)
    except Exception as e:
        log.warning("Đăng Tin (Story) lỗi: %s", e)
    return vid


def publish_story(cfg: dict, video: Path) -> str:
    """Đăng cùng video lên Tin (Story) của Page: start → upload → finish."""
    page, token = cfg["FB_PAGE_ID"], cfg["FB_PAGE_TOKEN"]
    start = requests.post(f"{bot.GRAPH}/{page}/video_stories", data={"upload_phase": "start", "access_token": token}, timeout=60).json()
    if "video_id" not in start:
        raise RuntimeError(f"Story start lỗi: {start}")
    data = video.read_bytes()
    up = requests.post(start["upload_url"], headers={"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(len(data))},
                       data=data, timeout=300).json()
    if not up.get("success"):
        raise RuntimeError(f"Story upload lỗi: {up}")
    fin = requests.post(f"{bot.GRAPH}/{page}/video_stories", data={"upload_phase": "finish", "video_id": start["video_id"],
                                                                    "access_token": token}, timeout=60).json()
    if not fin.get("success"):
        raise RuntimeError(f"Story finish lỗi: {fin}")
    log.info("Đã đăng Tin (Story) page %s: %s", page, fin.get("post_id") or start["video_id"])
    return fin.get("post_id") or start["video_id"]


def vn_num(x: float) -> str:
    """61690 -> '61 nghìn 690' để giọng đọc tự nhiên."""
    x = int(round(x))
    if x < 1000:
        return str(x)
    k, r = divmod(x, 1000)
    if r == 0:
        return f"{k} nghìn"
    if r < 10:
        return f"{k} nghìn không trăm lẻ {r}"
    if r < 100:
        return f"{k} nghìn không trăm {r}"
    return f"{k} nghìn {r}"


def story_json_ok(story: dict | None, n_min: int = 4) -> bool:
    try:
        sc = story["scenes"]
        return len(sc) >= n_min and all(isinstance(s.get("say"), str) and s["say"].strip() for s in sc)
    except Exception:
        return False


if __name__ == "__main__":  # thử nhanh: python video.py  -> output/test_reel.mp4
    bot.setup_logging()
    look = pick_look({})
    demo = {"scenes": [
        {"type": "hook", "text": "Cá voi vừa xả 2 tỷ đô Bitcoin?", "sub": "Chuyện gì đang xảy ra", "say": "Cá voi vừa xả hai tỷ đô Bitcoin. Anh em cần biết ngay điều này."},
        {"type": "bullets", "title": "Chuyện gì xảy ra", "items": [["Ví lớn chuyển 30 nghìn BTC lên sàn", "a"], ["Giá giảm 2% trong 1 giờ", "r"]], "say": "Một ví lớn vừa chuyển ba mươi nghìn BTC lên sàn, giá giảm hai phần trăm trong một giờ."},
        {"type": "number", "title": "BTC lúc này", "value": "$59,600", "sub": "-2.1% trong 1 giờ", "color": "r", "say": "Bitcoin lúc này 59 nghìn 600 đô."},
        {"type": "cta", "text": "Follow để không lỡ tin nóng", "say": "Follow Page để nhận tin nóng sớm nhất nhé."}]}
    out = bot.OUT / "test_reel.mp4"
    print(look, make_video(bot.config(), demo, look, out), out)
