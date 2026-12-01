"""Trang điều khiển bot Facebook. Có mật khẩu nếu đặt FB_WEB_PASSWORD trong .env."""
import hmac
import os
import secrets
import threading

from flask import Flask, redirect, request, send_file, session, url_for

import bot

app = Flask(__name__)
CFG = bot.config()
PASSWORD = CFG.get("FB_WEB_PASSWORD", "")


def _dashboard_secret() -> str | None:
    """Dùng chung khóa phiên với dashboard 5555: đã đăng nhập 5555 thì vào 5556 không phải nhập lại mật khẩu."""
    try:
        import sys

        sys.path.insert(0, str(bot.TRADING_BOT_DIR))
        import config as tb_config

        return getattr(tb_config, "WEB_SECRET_KEY", None)
    except Exception:
        return None


app.secret_key = _dashboard_secret() or CFG.get("FB_WEB_SECRET") or secrets.token_hex(32)
from datetime import timedelta  # noqa: E402

app.permanent_session_lifetime = timedelta(days=365)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_REFRESH_EACH_REQUEST=True)
app.config["MAX_CONTENT_LENGTH"] = 60 * 1024 * 1024

LOGIN = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Đăng nhập</title><body style="font-family:system-ui;background:#18191a;color:#e4e6eb;display:flex;justify-content:center;padding-top:15vh">
<form method="post"><h2>🤖 Bot Nhật ký Trade crypto</h2>{err}
<input type="password" name="password" placeholder="Mật khẩu (giống dashboard 5555)" autofocus
 style="padding:12px;font-size:16px;border-radius:8px;border:0;width:260px;display:block;margin-bottom:10px">
<button style="padding:12px 20px;font-size:16px;border:0;border-radius:8px;background:#1877f2;color:#fff">Đăng nhập</button></form>"""


@app.before_request
def require_login():
    if PASSWORD and not (session.get("ok") or session.get("authenticated")) and request.endpoint not in ("login", "static"):
        return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    err = ""
    if request.method == "POST":
        if hmac.compare_digest(request.form.get("password", ""), PASSWORD):
            session["ok"] = True
            session["authenticated"] = True  # đăng nhập luôn cả dashboard 5555
            session.permanent = True
            return redirect(url_for("home"))
        err = '<p style="color:#ff6b6b">Sai mật khẩu</p>'
    return LOGIN.format(err=err)

lock = threading.Lock()  # tránh bấm 2 lần đăng trùng
state = {"msg": "", "ok": True}

PAGE = """<!doctype html><html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bot Nhật ký Trade crypto</title>
<style>
body{{font-family:-apple-system,system-ui,sans-serif;background:#18191a;color:#e4e6eb;max-width:860px;margin:0 auto;padding:20px}}
h1{{font-size:22px}} .card{{background:#242526;border-radius:10px;padding:16px;margin:14px 0}}
textarea{{width:100%;min-height:380px;background:#3a3b3c;color:#e4e6eb;border:0;border-radius:8px;padding:10px;font-size:14px;box-sizing:border-box}}
img{{width:100%;border-radius:8px}} .row{{display:flex;gap:10px;flex-wrap:wrap}}
button{{border:0;border-radius:8px;padding:12px 20px;font-size:16px;font-weight:600;cursor:pointer}}
.post{{background:#1877f2;color:#fff}} .gen{{background:#3a3b3c;color:#e4e6eb}}
.msg{{padding:10px;border-radius:8px}} .ok{{background:#1e4620}} .err{{background:#5c1e1e}}
a{{color:#4599ff}} small{{color:#b0b3b8}}
</style></head><body>
<h1>🤖 Bot Nhật ký Trade crypto</h1>
<small>Lịch tự động (giờ VN): TIN NÓNG (crypto, vĩ mô, chiến tranh, Trump...) quét mỗi 10 phút, có tin quan trọng là đăng ngay bài + video · 7:00 bản tin + kèo · 7:20 Reels · 12:00 T2/T4/T6 bài kiến thức · 21:00 chấm kèo (CN kèm tổng kết tuần) · tin vĩ mô HIGH đăng ngay khi ra · bình luận mới báo Telegram. Bài ngày {day}.</small>
{msg}
<form method="post" class="card">
<div class="row" style="margin-bottom:12px">
<button class="post" formaction="/publish" onclick="return confirm('Đăng bài này lên Page?')">📤 Đăng lên Page</button>
<button class="gen" formaction="/generate">🔄 Tạo bài mới (giá + tin mới nhất)</button>
</div>
<textarea name="text">{text}</textarea>
<small>Sửa chữ thoải mái trước khi bấm Đăng. Tạo bài mới sẽ ghi đè nội dung đang sửa.</small>
</form>
<div class="card">{img}</div>
<form method="post" action="/custom" enctype="multipart/form-data" class="card">
<b>✍️ Đăng bài tự viết</b><br><small>Viết nội dung, chọn ảnh (được chọn nhiều ảnh, hoặc không chọn), rồi bấm Đăng.</small>
<textarea name="text" style="min-height:200px;margin-top:10px" placeholder="Nội dung bài viết..."></textarea>
<input type="file" name="images" accept="image/*" multiple style="margin:12px 0;display:block">
<button class="post" onclick="return confirm('Đăng bài tự viết lên Page?')">📤 Đăng bài tự viết</button>
</form>
<div class="card"><b>Đã đăng hôm nay</b><br>{posted}</div>
<div class="card"><b>🎬 Video hôm nay</b><br>{videos}</div>
<div class="card"><b>🖼️ Ảnh cho Page</b><br>
<a href="/branding/avatar.png">⬇️ Tải ảnh đại diện</a> · <a href="/branding/cover.png">⬇️ Tải ảnh bìa</a></div>
</body></html>"""


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@app.get("/")
def home():
    day = bot.today_dir()
    f = day / "post.txt"
    text = f.read_text() if f.exists() else "(Chưa có bài hôm nay, bấm Tạo bài mới)"
    img = '<img src="/chart?v={}">'.format(int((day / "chart.png").stat().st_mtime)) if (day / "chart.png").exists() else "Chưa có chart"
    posted = "<br>".join(
        f'{p["at"][11:16]} · <a href="https://www.facebook.com/{p["post_id"]}" target="_blank">xem bài</a>' for p in bot.posts_log(day)
    ) or "Chưa đăng bài nào"
    msg = f'<div class="msg {"ok" if state["ok"] else "err"}">{state["msg"]}</div>' if state["msg"] else ""
    state["msg"] = ""
    vids = sorted(day.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
    videos = "".join(f'<div style="margin:8px 0"><small>{v.name}</small><br><video src="/video/{v.name}" controls playsinline style="width:260px;border-radius:8px"></video></div>' for v in vids) or "Chưa có video"
    return PAGE.format(day=day.name, msg=msg, text=esc(text), img=img, posted=posted, videos=videos)


@app.get("/chart")
def chart_img():
    return send_file(bot.today_dir() / "chart.png", mimetype="image/png", max_age=0)


@app.post("/generate")
def generate():
    with lock:
        try:
            bot.generate(bot.config())
            state.update(ok=True, msg="Đã tạo bài mới.")
        except Exception as e:
            state.update(ok=False, msg=f"Lỗi tạo bài: {esc(str(e))}")
    return redirect(url_for("home"))


@app.post("/publish")
def publish():
    if not lock.acquire(blocking=False):
        state.update(ok=False, msg="Đang xử lý, đợi chút rồi thử lại.")
        return redirect(url_for("home"))
    try:
        day = bot.today_dir()
        if not (day / "chart.png").exists():
            bot.generate(bot.config())
        text = request.form.get("text", "").replace("\r\n", "\n").strip()
        if text:
            (day / "post.txt").write_text(text)
        pid = bot.publish_day(bot.config(), day, text or None)
        state.update(ok=True, msg=f'✅ Đã đăng! <a href="https://www.facebook.com/{pid}" target="_blank">Xem bài</a>')
    except Exception as e:
        state.update(ok=False, msg=f"Lỗi đăng bài: {esc(str(e))}")
    finally:
        lock.release()
    return redirect(url_for("home"))


@app.get("/video/<name>")
def video_file(name):
    f = bot.today_dir() / name
    if not name.endswith(".mp4") or "/" in name or not f.exists():
        return "Không có", 404
    return send_file(f, mimetype="video/mp4", max_age=0)


@app.get("/branding/<name>")
def branding(name):
    if name not in ("avatar.png", "cover.png"):
        return "Không có", 404
    return send_file(bot.OUT / "branding" / name, as_attachment=True, download_name=f"NhatKyTrade-{name}")


@app.post("/custom")
def custom():
    text = request.form.get("text", "").replace("\r\n", "\n").strip()
    images = [(f.filename or "img.jpg", f.read()) for f in request.files.getlist("images") if f and f.filename]
    if not text and not images:
        state.update(ok=False, msg="Chưa có nội dung hoặc ảnh.")
        return redirect(url_for("home"))
    if len(images) > 10:
        state.update(ok=False, msg="Tối đa 10 ảnh một bài.")
        return redirect(url_for("home"))
    if not lock.acquire(blocking=False):
        state.update(ok=False, msg="Đang xử lý, đợi chút rồi thử lại.")
        return redirect(url_for("home"))
    try:
        pid = bot.publish_free(bot.config(), text, images)
        state.update(ok=True, msg=f'✅ Đã đăng bài tự viết! <a href="https://www.facebook.com/{pid}" target="_blank">Xem bài</a>')
    except Exception as e:
        state.update(ok=False, msg=f"Lỗi đăng bài: {esc(str(e))}")
    finally:
        lock.release()
    return redirect(url_for("home"))


if __name__ == "__main__":
    bot.setup_logging()
    app.run(host=os.environ.get("FB_WEB_HOST", "127.0.0.1"), port=int(os.environ.get("FB_WEB_PORT", 5055)))
