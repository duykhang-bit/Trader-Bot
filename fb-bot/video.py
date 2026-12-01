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


def _label(ax, st: dict, layout: str) -> None:
    x = 40 if layout == "left" else W / 2
    ha = "left" if layout == "left" else "center"
    ax.text(x, H - 95, f"  {st['label']}  ", ha=ha, va="center", color=st["bg"], fontsize=17, fontweight="bold",
            bbox={"boxstyle": "round,pad=0.45", "fc": st["accent"], "ec": "none"}, zorder=5)
    ax.text(W / 2, 45, PAGE_NAME, ha="center", va="center", color=st["text"], alpha=0.55, fontsize=15, zorder=5)


def _wrap(text: str, width: int) -> str:
    return "\n".join(textwrap.wrap(text, width=width)) or text


def _color(st: dict, c: str) -> str:
    return {"g": GREEN, "r": RED, "a": st["accent"], "h": st["hi"], "w": st["text"], "s": "#9ca3af"}.get(c, st["text"])


def render_scene(scene: dict, look: dict, i: int, size: tuple[int, int] = (W, H)) -> Path:
    st = STYLES[look["style"]]
    sw, sh = size
    fig = plt.figure(figsize=(sw / 100, sh / 100), dpi=100)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, W)
    ax.set_ylim(0, H)
    ax.axis("off")
    _bg(ax, st, look["seed"], i)
    lay = look["layout"]
    left = lay == "left"
    x0, ha = (50, "left") if left else (W / 2, "center")
    if lay == "card" and scene["type"] not in ("hook", "chart"):
        ax.add_patch(plt.Rectangle((30, 260), W - 60, H - 470, fc="#000000", alpha=0.35, ec=st["accent"], lw=2, zorder=2))
    t = scene["type"]
    if t == "hook":
        ax.add_patch(plt.Rectangle((0, H * 0.45), W, 10, fc=st["accent"], zorder=3))
        ax.text(x0, H * 0.62, _wrap(scene["text"].upper(), 13), ha=ha, va="center", color=st["text"],
                fontsize=46, fontweight="bold", linespacing=1.15, zorder=4)
        if scene.get("sub"):
            ax.text(x0, H * 0.43, _wrap(scene["sub"], 30), ha=ha, va="top", color=st["hi"], fontsize=24, fontweight="bold", zorder=4)
    elif t == "bullets":
        ax.text(x0, H - 220, _wrap(scene["title"].upper(), 20), ha=ha, va="top", color=st["accent"], fontsize=34, fontweight="bold", zorder=4)
        y = H - 430
        for k, (txt, c) in enumerate(scene["items"][:4]):
            wrapped = _wrap(txt, 24)
            n = wrapped.count("\n") + 1
            bx = 50 if left or lay == "card" else 60
            ax.add_patch(plt.Circle((bx + 12, y - 4), 12, color=_color(st, c), zorder=4))
            ax.text(bx + 40, y, wrapped, ha="left", va="top" if n > 1 else "center", color=st["text"], fontsize=27, linespacing=1.2, zorder=4)
            y -= 60 + 42 * n
            if y < H * 0.38:
                break
    elif t == "number":
        ax.text(x0, H - 260, _wrap(scene["title"].upper(), 20), ha=ha, va="top", color=st["accent"], fontsize=34, fontweight="bold", zorder=4)
        ax.text(x0, H * 0.58, scene["value"], ha=ha, va="center", color=_color(st, scene.get("color", "w")), fontsize=76, fontweight="bold", zorder=4)
        if scene.get("sub"):
            ax.text(x0, H * 0.50, _wrap(scene["sub"], 28), ha=ha, va="top", color=st["text"], fontsize=28, zorder=4)
    elif t == "chart":
        ax.text(W / 2, H - 230, scene["title"].upper(), ha="center", va="top", color=st["accent"], fontsize=34, fontweight="bold", zorder=4)
        img = plt.imread(scene["image"])
        ih, iw = img.shape[:2]
        dw = W - 40
        dh = dw * ih / iw
        ax.imshow(img, extent=[20, 20 + dw, H * 0.6 - dh / 2, H * 0.6 + dh / 2], zorder=4)
        if scene.get("sub"):
            ax.text(W / 2, H * 0.6 - dh / 2 - 30, _wrap(scene["sub"], 30), ha="center", va="top", color=st["hi"], fontsize=25, fontweight="bold", zorder=4)
    elif t == "plan":
        long = scene["side"] == "long"
        col = GREEN if long else RED
        ax.text(x0, H - 220, ("KÈO LONG" if long else "KÈO SHORT"), ha=ha, va="top", color=col, fontsize=58, fontweight="bold", zorder=4)
        if scene.get("sub"):
            ax.text(x0, H - 330, _wrap(scene["sub"], 28), ha=ha, va="top", color=st["text"], fontsize=23, zorder=4)
        rows = [("ENTRY", scene["entry"], st["hi"]), ("STOP LOSS", scene["sl"], RED), ("TP1", scene["tp1"], st["text"]), ("TP2", scene["tp2"], GREEN)]
        y = H - 450
        for name, val, c in rows:
            ax.add_patch(plt.Rectangle((50, y - 55), W - 100, 105, fc="#000000", alpha=0.4, ec=c, lw=2.5, zorder=3))
            ax.text(80, y, name, ha="left", va="center", color="#cbd5e1", fontsize=26, fontweight="bold", zorder=4)
            ax.text(W - 80, y, f"{val:,}", ha="right", va="center", color=c, fontsize=40, fontweight="bold", zorder=4)
            y -= 125
    elif t == "cta":
        ax.text(W / 2, H * 0.68, _wrap(scene["text"].upper(), 13), ha="center", va="center", color=st["text"], fontsize=42, fontweight="bold", zorder=4)
        ax.text(W / 2, H * 0.52, PAGE_NAME, ha="center", va="center", color=st["bg"], fontsize=30, fontweight="bold",
                bbox={"boxstyle": "round,pad=0.6", "fc": st["accent"], "ec": "none"}, zorder=4)
        ax.text(W / 2, H * 0.44, "Góc nhìn cá nhân, không phải lời khuyên đầu tư", ha="center", color="#9ca3af", fontsize=17, zorder=4)
    _label(ax, st, lay)
    f = Path(tempfile.mkstemp(suffix=".png")[1])
    fig.savefig(f, dpi=100)
    plt.close(fig)
    return f


# ---------------- giọng đọc ----------------
def tts(cfg: dict, text: str) -> Path | None:
    key = cfg.get("GOOGLE_API_KEY")
    if not key:
        return None
    voice = random.choice(["Kore", "Puck", "Charon", "Fenrir", "Aoede"]) if cfg.get("TTS_RANDOM_VOICE") else "Puck"
    for model in ("gemini-3.8-flash-tts", "gemini-3.1-flash-tts-preview", "gemini-2.5-flash-preview-tts"):
        try:
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent", params={"key": key},
                json={"contents": [{"parts": [{"text": "Đọc tiếng Việt như MC TikTok tin tức: nhanh, nhiều năng lượng, nhấn mạnh từ khóa, ngắt nghỉ tự nhiên: " + text}]}],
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
        cs = _chunks(sc["say"])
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
    scenes = story["scenes"]
    script = " ".join(s["say"] for s in scenes)
    audio = tts(cfg, script)
    if audio is None:
        raise RuntimeError("Không tạo được giọng đọc (TTS lỗi), không làm video kém chất lượng")
    D = duration(audio) + 0.6
    weights = [max(len(s["say"]), 25) for s in scenes]
    durs = [D * w / sum(weights) for w in weights]
    starts = [sum(durs[:i]) for i in range(len(durs))]
    pngs = [render_scene(s, look, i) for i, s in enumerate(scenes)]
    ass = build_ass(scenes, starts, durs, look)
    st = STYLES[look["style"]]

    cmd = ["nice", "-n", "19", "ffmpeg", "-y", "-loglevel", "error", "-threads", "1"]
    for i, (p, d) in enumerate(zip(pngs, durs)):
        ln = d + (XFADE if i < len(pngs) - 1 else 0)
        cmd += ["-loop", "1", "-framerate", str(FPS), "-t", f"{ln:.3f}", "-i", str(p)]
    cmd += ["-i", str(audio)]
    fc = []
    for i, d in enumerate(durs):
        frames = int((d + XFADE) * FPS) + 2
        rate = 0.10 / frames
        z = f"min(1+{rate:.6f}*on,1.10)" if (look["zoom_in"] ^ (i % 2 == 1)) else f"max(1.10-{rate:.6f}*on,1)"
        fc.append(f"[{i}:v]scale={int(W * 1.25)}:{int(H * 1.25)},zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={W}x{H}:fps={FPS},setsar=1,format=yuv420p[v{i}]")
    prev = "v0"
    for i in range(1, len(pngs)):
        tr = look["transitions"][(i - 1) % len(look["transitions"])]
        fc.append(f"[{prev}][v{i}]xfade=transition={tr}:duration={XFADE}:offset={starts[i]:.3f}[x{i}]")
        prev = f"x{i}"
    fc.append(f"color=c={st['accent']}:s={W}x10:r={FPS}:d={D:.3f}[bar]")
    fc.append(f"[{prev}][bar]overlay=x='-w+w*t/{D:.3f}':y=0:shortest=1[pb]")
    ass_path = str(ass).replace(":", r"\:")
    fc.append(f"[pb]subtitles='{ass_path}':fontsdir='{FONT_DIR}'[vout]")
    cmd += ["-filter_complex", ";".join(fc), "-map", "[vout]", "-map", f"{len(pngs)}:a",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-af", "apad", "-t", f"{D:.3f}", "-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True)
    for f in pngs + [ass, audio]:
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
    return vid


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
