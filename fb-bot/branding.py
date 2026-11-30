"""Tạo ảnh đại diện + ảnh bìa cho Page vào output/branding/."""
import random
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Circle, Rectangle  # noqa: E402

OUT = Path(__file__).resolve().parent / "output" / "branding"
OUT.mkdir(parents=True, exist_ok=True)
BG, ORANGE, GREEN, RED, WHITE = "#0d1117", "#f7931a", "#26a69a", "#ef5350", "#ffffff"


def candles(ax, n, x0, x1, y0, y1, seed, alpha=1.0, width=0.6):
    random.seed(seed)
    price, data = 50.0, []
    for _ in range(n):
        o = price
        price = max(10, price + random.gauss(0.9, 4))
        data.append((o, price, max(o, price) + random.random() * 3, min(o, price) - random.random() * 3))
    lo, hi = min(d[3] for d in data), max(d[2] for d in data)
    sx, sy = (x1 - x0) / n, (y1 - y0) / (hi - lo)
    for i, (o, c, h, l) in enumerate(data):
        col = GREEN if c >= o else RED
        cx = x0 + (i + 0.5) * sx
        ax.plot([cx, cx], [y0 + (l - lo) * sy, y0 + (h - lo) * sy], color=col, lw=2, alpha=alpha, solid_capstyle="round")
        b0, b1 = sorted([o, c])
        ax.add_patch(Rectangle((cx - sx * width / 2, y0 + (b0 - lo) * sy), sx * width, max((b1 - b0) * sy, 2), color=col, alpha=alpha))


def avatar():
    fig = plt.figure(figsize=(10.24, 10.24), dpi=100)
    ax = fig.add_axes([0, 0, 1, 1]); ax.set_xlim(0, 1024); ax.set_ylim(0, 1024); ax.axis("off")
    fig.patch.set_facecolor(BG)
    ax.add_patch(Circle((512, 512), 470, fill=False, ec=ORANGE, lw=14))
    candles(ax, 9, 270, 754, 470, 780, seed=7)
    ax.text(512, 365, "NHẬT KÝ", ha="center", va="center", color=WHITE, fontsize=82, fontweight="bold")
    ax.text(512, 215, "TRADE", ha="center", va="center", color=ORANGE, fontsize=82, fontweight="bold")
    fig.savefig(OUT / "avatar.png", facecolor=BG)
    plt.close(fig)


def cover():
    fig = plt.figure(figsize=(16.4, 6.24), dpi=100)
    ax = fig.add_axes([0, 0, 1, 1]); ax.set_xlim(0, 1640); ax.set_ylim(0, 624); ax.axis("off")
    fig.patch.set_facecolor(BG)
    candles(ax, 46, 0, 1640, 40, 600, seed=3, alpha=0.18)
    ax.text(820, 380, "Nhật ký Trade crypto", ha="center", va="center", color=WHITE, fontsize=66, fontweight="bold")
    ax.text(820, 280, "Tin crypto  ·  Phân tích BTC  ·  Vùng entry mỗi sáng 7:00", ha="center", va="center", color=ORANGE, fontsize=28)
    ax.text(820, 205, "Góc nhìn cá nhân, không phải lời khuyên đầu tư", ha="center", va="center", color="#8b949e", fontsize=18)
    fig.savefig(OUT / "cover.png", facecolor=BG)
    plt.close(fig)


if __name__ == "__main__":
    avatar()
    cover()
    print(OUT)
