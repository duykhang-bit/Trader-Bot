"""Page "Tin tức toàn cầu mỗi ngày": bản tin Việt Nam + thế giới kèm ảnh và Reels.
Luật nội dung: NEWS_RULES.md (nạp vào mọi prompt AI). Tách hẳn khỏi Page crypto:
token/ID riêng (FB_NEWS_PAGE_ID / FB_NEWS_PAGE_TOKEN), state và thư mục output riêng.

  python news_page.py setup              # lấy token Page từ FB_USER_TOKEN, ghi .env (không in token)
  python news_page.py branding [--dry]   # tạo + đặt ảnh đại diện / ảnh bìa
  python news_page.py digest [--dry]     # bản tin 5 tin (≥2 VN, ≥2 thế giới) + ảnh + Reels
  python news_page.py breaking [--dry]   # tin nóng (tối đa 3/ngày) + ảnh + Reels
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import re
import sys
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

import bot
import cards
import video
from bot import log

PAGE_NAME = "Tin tức toàn cầu mỗi ngày"
LOGO = "TT"
ACCENT = "#1d9bf0"
RULES_FILE = bot.ROOT / "NEWS_RULES.md"
OUT = bot.OUT / "news"
STATE = OUT / "state.json"
FEEDS = [  # (url, nhóm)
    ("https://vnexpress.net/rss/tin-moi-nhat.rss", "VN"),
    ("https://thanhnien.vn/rss/home.rss", "VN"),
    ("https://news.google.com/rss?hl=vi&gl=VN&ceid=VN:vi", "VN"),
    ("https://vnexpress.net/rss/the-gioi.rss", "WORLD"),
    ("https://thanhnien.vn/rss/the-gioi.rss", "WORLD"),
    ("https://feeds.bbci.co.uk/news/world/rss.xml", "WORLD"),
    ("https://www.aljazeera.com/xml/rss/all.xml", "WORLD"),
]
DIGEST_AGE_H = 14
BREAKING_AGE_MIN = 90
BREAKING_MAX_PER_DAY = 3
BREAKING_MIN_GAP_MIN = 150
BREAKING_MIN_SCORE = 9
QUIET_HOURS = range(0, 6)
SOURCE_NAMES = {"vnexpress.net": "VnExpress", "thanhnien.vn": "Thanh Niên", "bbci.co.uk": "BBC",
                "aljazeera.com": "Al Jazeera", "news.google.com": "Google News"}
BANNED = ("sốc", "kinh hoàng", "chấn động", "không thể tin", "like và share", "👇", "💬")
# Nhãn video cho Page tin tức (thay nhãn crypto)
VIDEO_LABELS = {"breaking": "TIN NÓNG", "neon": "TIN THẾ GIỚI", "gold": "BẢN TIN", "ocean": "TIN TỨC",
                "matrix": "THỜI SỰ", "sunset": "TIN MỚI", "ice": "TOÀN CẦU"}


# ---------------- setup chung ----------------
def config() -> dict:
    cfg = bot.config()
    if not cfg.get("FB_NEWS_PAGE_ID") or not cfg.get("FB_NEWS_PAGE_TOKEN"):
        raise SystemExit("Thiếu FB_NEWS_PAGE_ID / FB_NEWS_PAGE_TOKEN trong .env — chạy: python news_page.py setup")
    # Các hàm đăng dùng FB_PAGE_ID/FB_PAGE_TOKEN: trỏ sang Page tin tức trong process này.
    cfg = {**cfg, "FB_PAGE_ID": cfg["FB_NEWS_PAGE_ID"], "FB_PAGE_TOKEN": cfg["FB_NEWS_PAGE_TOKEN"]}
    return cfg


def brand_modules() -> None:
    """Đổi tên Page và nhãn hiển thị trong ảnh/video của process này sang Page tin tức."""
    video.PAGE_NAME = PAGE_NAME
    for k, lab in VIDEO_LABELS.items():
        if k in video.STYLES:
            video.STYLES[k] = {**video.STYLES[k], "label": lab}


def rules() -> str:
    return RULES_FILE.read_text(encoding="utf-8") if RULES_FILE.exists() else ""


def ai(cfg: dict, prompt: str, **kw) -> str | None:
    full = "QUY TẮC NỘI DUNG BẮT BUỘC CỦA PAGE (phải tuân theo 100%):\n" + rules() + "\n\n=== YÊU CẦU ===\n" + prompt
    return bot.gemini(cfg, full, rules=False, **kw)


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def save_state(st: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    tmp.replace(STATE)


def day_dir() -> Path:
    d = OUT / dt.date.today().isoformat()
    d.mkdir(parents=True, exist_ok=True)
    return d


def log_post(pid: str, kind: str) -> None:
    f = day_dir() / "posted.json"
    rows = json.loads(f.read_text()) if f.exists() else []
    rows.append({"post_id": pid, "at": dt.datetime.now().isoformat(timespec="seconds"), "kind": kind})
    f.write_text(json.dumps(rows, ensure_ascii=False, indent=1))


# ---------------- Facebook ----------------
def _fb(r: requests.Response) -> dict:
    body = r.json()
    if "error" in body:
        raise RuntimeError(f"Facebook lỗi: {body['error'].get('message')}")
    return body


def publish_photo(cfg: dict, text: str, img: bytes | None, kind: str) -> str:
    page, token = cfg["FB_PAGE_ID"], cfg["FB_PAGE_TOKEN"]
    if img:
        body = _fb(requests.post(f"{bot.GRAPH}/{page}/photos", data={"message": text, "access_token": token},
                                 files={"source": ("tin-tuc.png", img)}, timeout=120))
        pid = body.get("post_id") or body["id"]
    else:
        pid = _fb(requests.post(f"{bot.GRAPH}/{page}/feed", data={"message": text, "access_token": token}, timeout=60))["id"]
    log_post(pid, kind)
    log.info("[News] Đã đăng bài (%s): https://www.facebook.com/%s", kind, pid)
    return pid


def publish_reel(cfg: dict, vfile: Path, caption: str, kind: str) -> str:
    page, token = cfg["FB_PAGE_ID"], cfg["FB_PAGE_TOKEN"]
    start = requests.post(f"{bot.GRAPH}/{page}/video_reels", data={"upload_phase": "start", "access_token": token}, timeout=60).json()
    if "video_id" not in start:
        raise RuntimeError(f"Reels start lỗi: {start}")
    data = vfile.read_bytes()
    up = requests.post(start["upload_url"], headers={"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(len(data))},
                       data=data, timeout=300).json()
    if not up.get("success"):
        raise RuntimeError(f"Reels upload lỗi: {up}")
    fin = requests.post(f"{bot.GRAPH}/{page}/video_reels", data={"upload_phase": "finish", "video_id": start["video_id"],
                        "video_state": "PUBLISHED", "description": caption, "access_token": token}, timeout=60).json()
    if not fin.get("success"):
        raise RuntimeError(f"Reels finish lỗi: {fin}")
    log_post(start["video_id"], kind)
    log.info("[News] Đã đăng Reels (%s): https://www.facebook.com/reel/%s", kind, start["video_id"])
    try:
        log_post(video.publish_story(cfg, vfile), kind.replace("_reel", "") + "_story")
    except Exception as e:
        log.warning("[News] Đăng Tin (Story) lỗi: %s", e)
    return start["video_id"]


# ---------------- tin RSS ----------------
def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(s or ""))).strip()


def fetch_items(max_age_min: int) -> list[dict]:
    now = dt.datetime.now(dt.timezone.utc)
    items = {}
    for url, group in FEEDS:
        try:
            root = ET.fromstring(requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"}).content)
        except Exception as e:
            log.warning("[News] RSS lỗi %s: %s", url[:50], e)
            continue
        for it in root.iter("item"):
            title = _clean(it.findtext("title"))
            try:
                when = parsedate_to_datetime(it.findtext("pubDate"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=dt.timezone.utc)
            except Exception:
                continue
            dom = url.split("/")[2].replace("www.", "").replace("feeds.", "")
            source = _clean(it.findtext("source")) or SOURCE_NAMES.get(dom, dom)
            if title.endswith(" - " + source):
                title = title[: -len(source) - 3]
            age = (now - when).total_seconds() / 60
            if not title or age > max_age_min or age < -10:
                continue
            key = hashlib.md5(title.lower()[:80].encode()).hexdigest()[:12]
            items.setdefault(key, {"id": key, "title": title, "source": source, "group": group,
                                   "desc": _clean(it.findtext("description"))[:450], "age_min": int(age),
                                   "link": (it.findtext("link") or "").strip()})
    return sorted(items.values(), key=lambda x: x["age_min"])


def numbers_ok(text: str, src: str) -> bool:
    """Mọi con số ≥ 2 chữ số trong bài phải có trong dữ liệu tin (trừ ngày/giờ đầu bài)."""
    allowed = {re.sub(r"[^\d]", "", n) for n in re.findall(r"\d[\d.,]*", src)}
    today = dt.datetime.now()
    allowed |= {today.strftime(f) for f in ("%d", "%m", "%Y", "%H", "%M")} | {str(today.day), str(today.month)}
    for n in re.findall(r"\d[\d.,]*\d|\d{2,}", text):
        if re.sub(r"[^\d]", "", n) not in allowed:
            log.warning("[News] Bài có số %s không có trong dữ liệu", n)
            return False
    return True


def spaced(head: str, post: str, marker: str) -> str:
    """Dòng ngày đúng y + mỗi khối tin cách nhau 1 dòng trống (dễ đọc trên điện thoại)."""
    lines = [ln.rstrip() for ln in post.strip().splitlines() if ln.strip()]
    if lines and marker in lines[0]:
        lines = lines[1:]
    return "\n\n".join([head] + lines)


def clean_ok(text: str) -> bool:
    low = text.lower()
    return not any(b in low for b in BANNED)


# ---------------- video ----------------
def story_for(cfg: dict, post: str, st: dict, title: str) -> dict | None:
    hooks = "\n".join("- " + h for h in st.get("hooks", [])[-15:]) or "(chưa có)"
    raw = ai(cfg, f"""Từ BÀI dưới đây, viết kịch bản video Reels dọc 30-50 giây, tiếng Việt, cho Page tin tức.
Hook phải KHÁC HẲN các hook đã dùng:
{hooks}
Trả về JSON đúng dạng:
{{"card_headline": "1 câu tiếng Việt 15-30 từ kiểu tiêu đề báo, nêu đúng tin quan trọng nhất, không emoji",
 "photo_queries": ["3 từ khoá TIẾNG ANH tìm ảnh Wikimedia: tên người / tổ chức / quốc kỳ / thành phố / toà nhà cụ thể trong tin, vd 'Flag of Vietnam', 'Hanoi', 'United Nations headquarters'"],
 "hook": "câu hook ≤ 9 từ (chữ to trên màn hình)", "hook_sub": "≤ 7 từ",
 "hook_say": "câu đầu: nêu THẲNG tin quan trọng nhất, 1-2 câu ngắn",
 "stories": [{{"title": "≤ 8 từ", "points": ["2 ý ≤ 10 từ, có tên/số cụ thể"], "say": "lời đọc 2 câu kể tin này"}}],
 "cta": "≤ 6 từ mời follow", "cta_say": "1 câu ngắn mời follow Page {PAGE_NAME}"}}
"stories" gồm 3-4 tin trong bài (ngoài tin ở hook).
{bot.SPOKEN_STYLE}
Không đọc tiêu đề mục, không emoji, số đọc kiểu tiếng Việt. Chỉ dùng chi tiết có trong bài.
BÀI:
{post}""", temperature=0.9, json_mode=True)
    j = bot.extract_json(raw)
    if not j or not all(j.get(k) for k in ("hook", "hook_say", "stories", "cta", "cta_say")):
        return None
    stories = [s for s in j["stories"] if isinstance(s, dict) and s.get("say") and s.get("points")][:4]
    if len(stories) < 2:
        return None
    says = [j["hook_say"], j["cta_say"]] + [s["say"] for s in stories]
    bad = bot.spoken_filler(says)
    if bad:
        log.warning("[News] Lời đọc có câu sáo '%s', viết lại", bad)
        j2 = bot.extract_json(ai(cfg, f"Viết lại JSON sau, GIỮ NGUYÊN cấu trúc và dữ kiện, chỉ sửa các lời đọc (hook_say, stories[].say, cta_say): bỏ cụm '{bad}' và mọi câu dẫn.\n{bot.SPOKEN_STYLE}\n{json.dumps(j, ensure_ascii=False)}", temperature=0.5, json_mode=True))
        if j2 and j2.get("stories"):
            j = j2
            stories = [s for s in j["stories"] if isinstance(s, dict) and s.get("say") and s.get("points")][:4] or stories
    colors = ["a", "h", "g", "a"]
    scenes = [{"type": "hook", "text": j["hook"], "sub": j.get("hook_sub", ""), "say": j["hook_say"]}]
    for n, s in enumerate(stories):
        scenes.append({"type": "bullets", "title": str(s.get("title", ""))[:40],
                       "items": [[str(x), colors[n % 4]] for x in s["points"][:3]], "say": s["say"]})
    scenes.append({"type": "cta", "text": j["cta"], "say": j["cta_say"]})
    return {"hook": j["hook"], "card_headline": j.get("card_headline") or title,
            "photo_queries": [q for q in j.get("photo_queries", []) if isinstance(q, str)][:3], "scenes": scenes}


def media(cfg: dict, post: str, story: dict | None, tag: str, fallback_headline: str) -> tuple[str, bytes | None, dict | None]:
    headline = (story or {}).get("card_headline") or fallback_headline
    queries = (story or {}).get("photo_queries") or []
    if not queries:
        m = cards.card_meta(cfg, post)
        queries = m["photo_queries"]
        headline = headline or m["headline"]
    photos = cards.photos_for(queries + ["Flag of Vietnam", "Earth from space"])
    img = cards.news_card(headline, photos, accent=ACCENT, tag=tag, date=bot.full_date(), logo=LOGO, page_name=PAGE_NAME)
    if photos:
        post = cards.add_credit(post, photos) if "⚠" in post else post + "\n" + cards.credit_line(photos)
        if story:
            story["scenes"][0]["photo"] = photos[0]["path"]
            if len(photos) > 1 and len(story["scenes"]) > 1:
                story["scenes"][1]["photo"] = photos[1]["path"]
    return post, img, story


def render_and_publish(cfg: dict, st: dict, post: str, story: dict | None, img: bytes | None,
                       name: str, kind: str, caption_head: str, dry: bool) -> None:
    d = day_dir()
    (d / f"{name}.txt").write_text(post)
    if img:
        (d / f"{name}.png").write_bytes(img)
    vfile = d / f"{name}.mp4"
    look = video.pick_look(st, prefer="breaking" if kind == "breaking" else None)
    if story:
        try:
            video.make_video(cfg, story, look, vfile)
        except Exception as e:
            log.warning("[News] Làm video lỗi: %s", e)
            story = None
    if dry:
        print(post)
        print("ảnh:", d / f"{name}.png" if img else "không có", "| video:", vfile if story else "không có", look["style"])
        return
    publish_photo(cfg, post, img, kind)
    if story:
        video.remember_look(st, look, story["hook"])
        save_state(st)
        caption = f"{caption_head}\n📅 {bot.full_date()}\n\nĐọc đầy đủ trên Page {PAGE_NAME}.\n#TinTuc #TinNong #VietNam #TheGioi"
        try:
            publish_reel(cfg, vfile, caption, kind + "_reel")
        except Exception as e:
            log.warning("[News] Đăng Reels lỗi: %s", e)


# ---------------- bản tin ----------------
def run_digest(dry: bool) -> int:
    bot.setup_logging()
    cfg = config()
    brand_modules()
    st = load_state()
    used = set(st.get("used", []))
    items = [i for i in fetch_items(DIGEST_AGE_H * 60) if i["id"] not in used]
    vn = [i for i in items if i["group"] == "VN"][:30]
    world = [i for i in items if i["group"] == "WORLD"][:30]
    if len(vn) < 2 or len(world) < 2:
        log.warning("[News] Không đủ tin (VN %d, thế giới %d)", len(vn), len(world))
        return 1
    cands = vn + world
    lst = "\n".join(f"{n}. [{c['group']}, {c['source']}, {c['age_min']} phút trước] {c['title']} — {c['desc'][:220]}"
                    for n, c in enumerate(cands))
    prev = "\n".join("- " + t for t in st.get("titles", [])[-40:]) or "(chưa có)"
    j = bot.extract_json(ai(cfg, f"""Bạn là biên tập viên bản tin. Chọn đúng 5 tin QUAN TRỌNG NHẤT, ít nhất 2 tin nhóm VN và ít nhất 2 tin nhóm WORLD.
Ưu tiên tin ảnh hưởng nhiều người (chính sách, kinh tế, giá cả, thiên tai, giao thông, y tế, giáo dục, xung đột lớn, ngoại giao).
Không chọn tin vặt, showbiz câu view, quảng cáo, và KHÔNG chọn tin trùng sự kiện với các tin đã đăng:
{prev}
DANH SÁCH:
{lst}
Trả JSON: {{"picks": [5 số thứ tự, tin quan trọng nhất đứng đầu]}}""", temperature=0.2, json_mode=True))
    picks = [p for p in (j or {}).get("picks", []) if isinstance(p, int) and 0 <= p < len(cands)][:5]
    chosen = [cands[p] for p in dict.fromkeys(picks)]
    if sum(c["group"] == "VN" for c in chosen) < 2 or sum(c["group"] == "WORLD" for c in chosen) < 2 or len(chosen) < 4:
        log.warning("[News] AI chọn tin không đạt (%s), dùng chọn mặc định", picks)
        chosen = vn[:3] + world[:2]
    data = [{"nhóm": c["group"], "tiêu đề": c["title"], "nguồn": c["source"], "tóm tắt": c["desc"]} for c in chosen]
    now = dt.datetime.now()
    session = "sáng" if now.hour < 11 else ("trưa" if now.hour < 16 else "tối")
    head = f"🗞 BẢN TIN {session.upper()} · {bot.full_date(now)}"
    src = json.dumps(data, ensure_ascii=False)
    post = ai(cfg, f"""Viết 1 bài Facebook BẢN TIN tiếng Việt cho Page "{PAGE_NAME}" từ DỮ LIỆU (đúng {len(chosen)} tin, giữ thứ tự).
Bố cục:
- Dòng 1 đúng y: "{head}"
- 1 câu mở ngắn, đúng sự thật, khác các bài trước, nêu tin quan trọng nhất.
- Mỗi tin 1 khối cách nhau 1 dòng trống: emoji (🇻🇳 CHỈ cho tin xảy ra ở Việt Nam, 🌍 hoặc cờ nước cho tin nước ngoài) + tiêu đề ngắn viết lại; 1-3 câu tóm tắt bằng lời mình; "(Nguồn: <tên nguồn>)".
- Khối "🇻🇳 Ảnh hưởng tới người Việt:" 1-3 gạch đầu dòng, chọn 1-2 tin trong bài có liên quan rõ tới đời sống người Việt (giá cả, xăng dầu, tỷ giá, việc làm, du lịch, xuất khẩu, an toàn...) và giải thích NGẮN cơ chế ảnh hưởng bằng lời thường. Chỉ nêu ảnh hưởng hợp lý, có thể xảy ra; dùng "có thể". KHÔNG đưa con số nào không có trong dữ liệu. Không có tin nào liên quan thì bỏ khối này.
- 3-6 hashtag cuối bài.
Chỉ dùng chi tiết có trong dữ liệu. Không bình luận chính trị. Tối đa 2000 ký tự. Chỉ trả về nội dung bài.
DỮ LIỆU:
{json.dumps(data, ensure_ascii=False, indent=1)}""",
              check=lambda t: 400 < len(t) < 2900 and clean_ok(t) and numbers_ok(t, src)
              and sum(1 for c in chosen if c["source"].split()[0].lower() in t.lower()) >= len(chosen) - 1)
    if not post:
        log.warning("[News] AI không viết được bản tin đạt chuẩn")
        return 1
    post = spaced(head, post, "BẢN TIN")
    story = story_for(cfg, post, st, chosen[0]["title"]) or story_for(cfg, post, st, chosen[0]["title"])
    if not story:
        log.warning("[News] AI không viết được kịch bản video, bài này không có Reels")
    post, img, story = media(cfg, post, story, f"BẢN TIN {session.upper()}", chosen[0]["title"])
    name = f"digest_{now:%H%M}"
    render_and_publish(cfg, st, post, story, img, name, "digest", f"🗞 Bản tin {session}: {chosen[0]['title']}", dry)
    if not dry:
        st = load_state()
        st["used"] = (st.get("used", []) + [c["id"] for c in chosen])[-3000:]
        st["titles"] = (st.get("titles", []) + [c["title"] for c in chosen])[-200:]
        st["week"] = (st.get("week", []) + [{"date": dt.date.today().isoformat(), "title": c["title"],
                                             "desc": c["desc"], "source": c["source"]} for c in chosen])[-60:]
        save_state(st)
    return 0


# ---------------- trắc nghiệm tuần ----------------
def run_quiz(dry: bool) -> int:
    bot.setup_logging()
    cfg = config()
    st = load_state()
    since = (dt.date.today() - dt.timedelta(days=7)).isoformat()
    week = [w for w in st.get("week", []) if w["date"] >= since]
    if len(week) < 5:
        log.info("[News] Tuần này chưa đủ tin để làm trắc nghiệm (%d)", len(week))
        return 0
    src = json.dumps(week[-25:], ensure_ascii=False)
    head = f"🧠 ĐÚNG HAY SAI? · Tin tuần qua · {bot.full_date()}"
    post = ai(cfg, f"""Viết 1 bài Facebook "Đúng hay sai?" tiếng Việt từ các tin TUẦN QUA trong DỮ LIỆU.
Bố cục (mỗi mục cách 1 dòng trống):
- Dòng 1 đúng y: "{head}"
- 1 câu mở ngắn: thử xem tuần qua mình nắm tin tới đâu.
- 3 câu khẳng định đánh số 1️⃣ 2️⃣ 3️⃣, mỗi câu về 1 tin khác nhau. Có câu ĐÚNG và có câu SAI (câu SAI là đổi 1 chi tiết của tin thật).
- Dòng "👉 Đáp án:" rồi 3 dòng: "1️⃣ Đúng/Sai — giải thích 1 câu theo đúng tin (Nguồn: ...)".
- 3-5 hashtag.
Chỉ dùng chi tiết có trong dữ liệu. Không kêu gọi bình luận. Tối đa 1500 ký tự. Chỉ trả về nội dung bài.
DỮ LIỆU:
{src}""", check=lambda t: "Đáp án" in t and 300 < len(t) < 2200 and clean_ok(t) and numbers_ok(t, src))
    if not post:
        log.warning("[News] AI không viết được bài trắc nghiệm đạt chuẩn")
        return 1
    post = spaced(head, post, "ĐÚNG HAY SAI")
    img = cards.news_card("Đúng hay sai? 3 câu hỏi về tin tức tuần qua", [], accent="#a855f7", tag="TRẮC NGHIỆM",
                          date=bot.full_date(), logo=LOGO, page_name=PAGE_NAME)
    (day_dir() / "quiz.txt").write_text(post)
    if dry:
        print(post)
        return 0
    publish_photo(cfg, post, img, "quiz")
    return 0


# ---------------- tin nóng ----------------
def run_breaking(dry: bool) -> int:
    bot.setup_logging()
    cfg = config()
    brand_modules()
    st = load_state()
    now = dt.datetime.now()
    seen = set(st.get("seen", []))
    items = fetch_items(BREAKING_AGE_MIN)
    new = [i for i in items if i["id"] not in seen and i["id"] not in set(st.get("used", []))]
    first = "seen" not in st
    st["seen"] = (list(seen) + [i["id"] for i in new])[-5000:]
    if first and not dry:
        save_state(st)
        log.info("[News] Lần đầu: ghi nhận %d tin, từ lượt sau mới xét tin nóng", len(new))
        return 0
    recent = [dt.datetime.fromisoformat(b["at"]) for b in st.get("breaking", [])]
    today = [t for t in recent if t.date() == now.date()]
    if not dry and (now.hour in QUIET_HOURS or len(today) >= BREAKING_MAX_PER_DAY
                    or (recent and (now - max(recent)).total_seconds() < BREAKING_MIN_GAP_MIN * 60)):
        save_state(st)
        return 0
    if not new:
        save_state(st)
        return 0
    cands = new[:40]
    lst = "\n".join(f"{n}. [{c['group']}, {c['source']}, {c['age_min']} phút trước] {c['title']} — {c['desc'][:200]}"
                    for n, c in enumerate(cands))
    prev = "\n".join("- " + t for t in st.get("titles", [])[-40:]) or "(chưa có)"
    j = bot.extract_json(ai(cfg, f"""Chọn 1 TIN NÓNG thật sự lớn từ danh sách (Việt Nam hoặc thế giới).
9-10 điểm = ảnh hưởng rất nhiều người hoặc sự kiện lịch sử: thiên tai/thảm hoạ lớn, chiến sự leo thang, chính sách lớn của nhà nước,
tai nạn nghiêm trọng, nguyên thủ qua đời/từ chức, sự kiện kinh tế lớn. 7-8 = tin thường, KHÔNG đăng. Không chọn tin trùng sự kiện đã đăng:
{prev}
DANH SÁCH:
{lst}
Trả JSON: {{"pick": số thứ tự hoặc -1, "score": 0-10, "related": [số thứ tự tin khác cùng sự kiện]}}""", temperature=0.2, json_mode=True))
    if not j or not isinstance(j.get("pick"), int) or not (0 <= j["pick"] < len(cands)) or int(j.get("score", 0)) < BREAKING_MIN_SCORE:
        save_state(st)
        log.info("[News] Không có tin nóng đủ lớn (%s)", (j or {}).get("score"))
        return 0
    pick = cands[j["pick"]]
    rel = [cands[r] for r in j.get("related", []) if isinstance(r, int) and 0 <= r < len(cands) and r != j["pick"]][:3]
    data = [{"tiêu đề": c["title"], "nguồn": c["source"], "tóm tắt": c["desc"], "phút_trước": c["age_min"]} for c in [pick] + rel]
    src = json.dumps(data, ensure_ascii=False)
    head = f"🚨 TIN NÓNG · {bot.full_date(now)}"
    post = ai(cfg, f"""Viết 1 bài Facebook TIN NÓNG tiếng Việt cho Page "{PAGE_NAME}" từ DỮ LIỆU.
Bố cục (mỗi mục cách 1 dòng trống):
- Dòng 1 đúng y: "{head}"
- 1 câu nêu thẳng sự việc chính.
- "📰 Diễn biến:" 2-4 dòng, chỉ dùng chi tiết trong dữ liệu.
- "📌 Vì sao đáng chú ý:" 1-2 câu, giải thích ảnh hưởng, không bình luận phe phái.
- "🔎 Nguồn: ..." tên các nguồn.
- 3-5 hashtag.
Tối đa 1200 ký tự. Chỉ trả về nội dung bài.
DỮ LIỆU:
{json.dumps(data, ensure_ascii=False, indent=1)}""",
              check=lambda t: 250 < len(t) < 2000 and clean_ok(t) and numbers_ok(t, src))
    if not post:
        save_state(st)
        log.warning("[News] AI không viết được tin nóng đạt chuẩn")
        return 1
    post = spaced(head, post, "TIN NÓNG")
    story = story_for(cfg, post, st, pick["title"]) or story_for(cfg, post, st, pick["title"])
    if not story:
        log.warning("[News] AI không viết được kịch bản video, tin này không có Reels")
    post, img, story = media(cfg, post, story, "TIN NÓNG", pick["title"])
    render_and_publish(cfg, st, post, story, img, f"breaking_{now:%H%M}", "breaking", f"🚨 {pick['title']}", dry)
    if not dry:
        st = load_state()
        st.setdefault("breaking", []).append({"at": now.isoformat(timespec="seconds"), "title": pick["title"]})
        st["breaking"] = st["breaking"][-100:]
        st["used"] = (st.get("used", []) + [pick["id"]] + [r["id"] for r in rel])[-3000:]
        st["titles"] = (st.get("titles", []) + [pick["title"]])[-200:]
        st["seen"] = st.get("seen", []) + [i["id"] for i in new if i["id"] not in st.get("seen", [])]
        save_state(st)
    return 0


# ---------------- thiết lập ----------------
def setup() -> int:
    """Lấy token Page tin tức từ FB_USER_TOKEN và ghi vào .env. Không in token."""
    bot.setup_logging()
    cfg = bot.config()
    r = requests.get(f"{bot.GRAPH}/me/accounts", params={"fields": "id,name,access_token", "limit": 100,
                                                           "access_token": cfg.get("FB_USER_TOKEN", "")}, timeout=30).json()
    page = next((p for p in r.get("data", []) if p.get("name") == PAGE_NAME), None)
    if not page:
        print("Không tìm thấy Page", PAGE_NAME, r.get("error", {}).get("message", ""))
        return 1
    env = bot.ROOT / ".env"
    lines = [ln for ln in env.read_text().splitlines() if not ln.startswith(("FB_NEWS_PAGE_ID=", "FB_NEWS_PAGE_TOKEN="))]
    lines += [f"FB_NEWS_PAGE_ID={page['id']}", f"FB_NEWS_PAGE_TOKEN={page['access_token']}"]
    env.write_text("\n".join(lines) + "\n")
    env.chmod(0o600)
    print("Đã lưu token Page", page["name"], page["id"], "vào .env")
    return 0


def make_branding() -> tuple[Path, Path]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Circle, Ellipse
    out = OUT / "branding"
    out.mkdir(parents=True, exist_ok=True)
    bg, blue, red, gold, white = "#0b1220", ACCENT, "#da251d", "#ffcd00", "#ffffff"

    def globe(ax, cx, cy, r, alpha=1.0):
        ax.add_patch(Circle((cx, cy), r, fill=False, ec=blue, lw=r / 28, alpha=alpha))
        for k in (0.35, 0.7):
            ax.add_patch(Ellipse((cx, cy), 2 * r * k, 2 * r, fill=False, ec=blue, lw=r / 60, alpha=alpha))
        for y in (-0.5, 0, 0.5):
            w = 2 * r * (1 - y * y) ** 0.5
            ax.add_patch(Ellipse((cx, cy + y * r), w, r / 9, fill=False, ec=blue, lw=r / 70, alpha=alpha))

    fig = plt.figure(figsize=(10.24, 10.24), dpi=100)
    ax = fig.add_axes([0, 0, 1, 1]); ax.set_xlim(0, 1024); ax.set_ylim(0, 1024); ax.axis("off")
    fig.patch.set_facecolor(bg)
    globe(ax, 512, 600, 260)
    ax.text(512, 600, "★", ha="center", va="center", color=gold, fontsize=150)
    ax.text(512, 250, "TIN TỨC", ha="center", va="center", color=white, fontsize=96, fontweight="bold")
    ax.text(512, 135, "MỖI NGÀY", ha="center", va="center", color=red, fontsize=60, fontweight="bold")
    avatar = out / "avatar.png"; fig.savefig(avatar, facecolor=bg); plt.close(fig)

    fig = plt.figure(figsize=(16.4, 6.24), dpi=100)
    ax = fig.add_axes([0, 0, 1, 1]); ax.set_xlim(0, 1640); ax.set_ylim(0, 624); ax.axis("off")
    fig.patch.set_facecolor(bg)
    globe(ax, 1380, 312, 330, alpha=0.25)
    globe(ax, 210, 312, 210, alpha=0.18)
    ax.text(820, 390, PAGE_NAME, ha="center", va="center", color=white, fontsize=62, fontweight="bold")
    ax.text(820, 290, "Việt Nam  ·  Thế giới  ·  Bản tin 7:40 · 12:10 · 19:10", ha="center", va="center", color=blue, fontsize=26)
    ax.text(820, 215, "Tóm tắt ngắn gọn, đúng nguồn, mỗi ngày", ha="center", va="center", color="#9ca3af", fontsize=20)
    cover = out / "cover.png"; fig.savefig(cover, facecolor=bg); plt.close(fig)
    return avatar, cover


def branding(dry: bool) -> int:
    bot.setup_logging()
    avatar, cover = make_branding()
    print("Ảnh:", avatar, cover)
    if dry:
        return 0
    cfg = config()
    page, token = cfg["FB_PAGE_ID"], cfg["FB_PAGE_TOKEN"]
    ok = True
    with avatar.open("rb") as f:
        r = requests.post(f"{bot.GRAPH}/{page}/picture", data={"access_token": token}, files={"source": f}, timeout=120).json()
    if "error" in r:
        ok = False; print("Đặt ảnh đại diện lỗi:", r["error"].get("message"))
    else:
        print("Đã đặt ảnh đại diện")
    with cover.open("rb") as f:
        ph = requests.post(f"{bot.GRAPH}/{page}/photos", data={"published": "false", "access_token": token},
                           files={"source": f}, timeout=120).json()
    if "id" in ph:
        r = requests.post(f"{bot.GRAPH}/{page}", data={"cover": ph["id"], "access_token": token}, timeout=60).json()
        if "error" in r:
            ok = False; print("Đặt ảnh bìa lỗi:", r["error"].get("message"))
        else:
            print("Đã đặt ảnh bìa")
    else:
        ok = False; print("Tải ảnh bìa lỗi:", ph.get("error", {}).get("message"))
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("job", choices=["setup", "branding", "digest", "breaking", "quiz"])
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    if a.job == "setup":
        return setup()
    if a.job == "branding":
        return branding(a.dry)
    if a.job == "quiz":
        return run_quiz(a.dry)
    return run_digest(a.dry) if a.job == "digest" else run_breaking(a.dry)


if __name__ == "__main__":
    sys.exit(main())
