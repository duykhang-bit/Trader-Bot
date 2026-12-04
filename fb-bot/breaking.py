"""Tin nóng: mỗi 10 phút quét tin mới (crypto, vĩ mô, chiến tranh, Trump, thuế quan...).
Có tin đủ quan trọng thì đăng ngay 1 bài viết + 1 video Reels, không chờ 7h sáng.

  python breaking.py          # chạy 1 lượt (systemd timer gọi mỗi 10 phút)
  python breaking.py --dry    # chỉ tạo bài + video, không đăng
"""
import argparse
import datetime as dt
import hashlib
import html
import json
import re
import sys
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

import requests

import bot
import video
from auto import DISCLAIMER, futures_klines, load_state, save_state
from bot import log

FEEDS = [
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
    "https://decrypt.co/feed",
    "https://www.theblock.co/rss.xml",
    "https://news.google.com/rss/search?q=bitcoin+OR+crypto+OR+Fed+OR+tariff+OR+Trump+OR+war+OR+sanctions+when:2h&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=bitcoin+OR+%22ti%E1%BB%81n+s%E1%BB%91%22+OR+%22chi%E1%BA%BFn+tranh%22+OR+Trump+OR+Fed+OR+%22thu%E1%BA%BF+quan%22+when:2h&hl=vi&gl=VN&ceid=VN:vi",
]
KEYWORDS = (
    "bitcoin", "btc", "crypto", "ethereum", "ether", "stablecoin", "sec ", "etf", "fed", "powell", "rate", "inflation", "cpi",
    "tariff", "trump", "war", "iran", "israel", "russia", "ukraine", "china", "taiwan", "sanction", "hack", "exploit", "binance",
    "coinbase", "blackrock", "treasury", "recession", "jobs", "payroll", "missile", "strike", "ceasefire", "oil", "opec", "liquidat",
    "tiền số", "tiền mã hóa", "tiền ảo", "chiến tranh", "thuế", "lãi suất", "lạm phát", "xung đột", "tên lửa", "ngừng bắn", "trừng phạt",
)
MAX_PER_DAY = 6
MAX_PER_DAY_BIG_MOVE = 12  # BTC biến động mạnh thì được vượt trần và bỏ qua nhịp rải đều
DAY_START_H, DAY_END_H = 6, 24  # rải đều hạn mức trong khung 6h-24h, không dồn vào buổi trưa
BIG_MOVE_1H = 3.0   # % trong 1 giờ
BIG_MOVE_24H = 7.0  # % trong 24 giờ
MIN_GAP_MIN = 90
MIN_GAP_BIG_MOVE_MIN = 30
QUIET_HOURS = range(1, 6)  # 1h-5h59 sáng không đăng
MIN_SCORE = 9  # chỉ tin tác động lớn; 7-8 điểm là tin thường, không đăng
MAX_AGE_MIN = 120


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(s or ""))).strip()


def fetch_items() -> list[dict]:
    items = []
    now = dt.datetime.now(dt.timezone.utc)
    for url in FEEDS:
        try:
            root = ET.fromstring(requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"}).content)
        except Exception as e:
            log.warning("RSS lỗi %s: %s", url[:50], e)
            continue
        for it in root.iter("item"):
            title = _clean(it.findtext("title"))
            try:
                when = parsedate_to_datetime(it.findtext("pubDate"))
            except Exception:
                continue
            source = _clean(it.findtext("source")) or url.split("/")[2].replace("www.", "")
            if title.endswith(" - " + source):
                title = title[: -len(source) - 3]
            age = (now - when).total_seconds() / 60
            if not title or age > MAX_AGE_MIN or age < -10:
                continue
            items.append({"id": hashlib.md5(title.lower()[:80].encode()).hexdigest()[:12], "title": title, "source": source,
                          "desc": _clean(it.findtext("description"))[:400], "age_min": int(age), "link": it.findtext("link") or ""})
    uniq = {}
    for i in items:
        uniq.setdefault(i["id"], i)
    return list(uniq.values())


NOISE = ("prediction market", "price range on", "price at ", "vote:", "sponsored", "giveaway", "airdrop")
NOISE_SOURCES = ("robinhood",)


def relevant(i: dict) -> bool:
    t = (i["title"] + " " + i["desc"]).lower()
    if any(n in t for n in NOISE) or i["source"].lower().startswith(NOISE_SOURCES):
        return False
    return any(k in t for k in KEYWORDS)


CHART: dict = {}  # dữ liệu vẽ chart cho video (không đưa vào prompt AI)


def btc_snapshot() -> dict:
    k = futures_klines("5m", None, 300)
    last = float(k["close"].iloc[-1])
    h1 = float(k["close"].iloc[-13])
    h24 = float(k["close"].iloc[-288]) if len(k) >= 288 else float(k["close"].iloc[0])
    CHART["series"] = [float(x) for x in k["close"].iloc[-72:]]
    k15 = futures_klines("15m", None, 64)
    CHART["ohlc"] = [tuple(map(float, r)) for r in k15[["open", "high", "low", "close"]].itertuples(index=False)]
    return {"price": round(last), "chg_1h": round((last - h1) / h1 * 100, 2), "chg_24h": round((last - h24) / h24 * 100, 2)}


def big_move() -> bool:
    try:
        b = btc_snapshot()
    except Exception as e:
        log.warning("Không đọc được biến động BTC: %s", e)
        return False
    return abs(b["chg_1h"]) >= BIG_MOVE_1H or abs(b["chg_24h"]) >= BIG_MOVE_24H
def can_post(st: dict, big: bool = False) -> tuple[bool, str]:
    now = dt.datetime.now()
    if now.hour in QUIET_HOURS:
        return False, "giờ nghỉ đêm"
    recent = [dt.datetime.fromisoformat(b["at"]) for b in st.get("breaking", [])]
    today = [t for t in recent if t.date() == now.date()]
    cap = MAX_PER_DAY_BIG_MOVE if big else MAX_PER_DAY
    if len(today) >= cap:
        return False, f"đã đủ {cap} tin nóng hôm nay"
    if not big:
        frac = min(1.0, max(0.0, (now.hour + now.minute / 60 - DAY_START_H) / (DAY_END_H - DAY_START_H)))
        allowed = max(1, -(-MAX_PER_DAY * frac // 1))  # làm tròn lên: hạn mức mở dần theo giờ
        if len(today) >= allowed:
            return False, f"rải đều trong ngày: giờ này tối đa {int(allowed)} tin, đã đăng {len(today)}"
    gap = MIN_GAP_BIG_MOVE_MIN if big else MIN_GAP_MIN
    if recent and (now - max(recent)).total_seconds() < gap * 60:
        return False, "vừa đăng tin nóng gần đây"
    return True, ""


def choose(cfg: dict, cands: list[dict], posted: list[dict]) -> dict | None:
    lst = "\n".join(f"{n}. [{c['source']}, {c['age_min']} phút trước] {c['title']} — {c['desc'][:200]}" for n, c in enumerate(cands))
    prev = "\n".join(f"- {p['title']} (key: {p.get('key')})" for p in posted[-15:]) or "(chưa có)"
    raw = bot.gemini(cfg, f"""Bạn là biên tập viên tin tức cho Page crypto Việt Nam. Chọn 1 tin QUAN TRỌNG NHẤT với người trade crypto từ danh sách.
Thang điểm: 9-10 = tác động lớn tới thị trường (chiến tranh/xung đột leo thang, Fed/lãi suất bất ngờ, Trump/thuế quan lớn, ETF/SEC quyết định lớn,
hack/sàn sập trên 100 triệu đô, BTC biến động mạnh trên 4%, số liệu vĩ mô lệch dự báo lớn); 7-8 = đáng chú ý nhưng KHÔNG đăng; dưới 7 = tin vặt, quảng cáo, dự án nhỏ, ý kiến cá nhân.
KHÔNG chọn tin trùng sự kiện với các tin đã đăng dưới đây. KHÔNG chọn tin chỉ là công bố số liệu lịch vĩ mô Mỹ (NFP, CPI, PPI, thất nghiệp, GDP...) vì bot khác đã đăng loại này.
TIN ĐÃ ĐĂNG GẦN ĐÂY:
{prev}

DANH SÁCH TIN MỚI:
{lst}

Trả về JSON: {{"pick": số thứ tự hoặc -1 nếu không có tin nào >= 9 điểm, "score": 0-10, "key": "slug ngắn tiếng Anh của sự kiện", "related": [số thứ tự các tin khác cùng sự kiện], "why": "1 câu"}}""",
                     temperature=0.2, json_mode=True, rules=False)
    j = bot.extract_json(raw)
    if not j or not isinstance(j.get("pick"), int) or not (0 <= j["pick"] < len(cands)):
        return None
    if int(j.get("score", 0)) < MIN_SCORE:
        log.info("Tin tốt nhất chỉ %s điểm: %s", j.get("score"), cands[j["pick"]]["title"])
        return None
    if any(p.get("key") == j.get("key") for p in posted[-30:]):
        return None
    j["item"] = cands[j["pick"]]
    j["related_items"] = [cands[r] for r in j.get("related", []) if isinstance(r, int) and 0 <= r < len(cands) and r != j["pick"]][:4]
    return j


def tidy(t: str) -> str:
    t = re.sub(r"(\d)(triệu|tỷ|nghìn|USD)", r"\1 \2", t)
    return "\n".join(line.rstrip() for line in t.splitlines()).strip()


def numbers_ok(text: str, allowed_src: str, btc: dict) -> bool:
    """Không cho AI tự bịa mức giá: mọi số có $ phải là giá BTC hoặc có trong dữ liệu tin."""
    allowed = {re.sub(r"[^\d]", "", n) for n in re.findall(r"\d[\d,.]*", allowed_src)} | {str(btc["price"])}
    for n in re.findall(r"\$\s?(\d[\d,.]*)", text):
        if re.sub(r"[^\d]", "", n) not in allowed:
            log.warning("Bài có số $%s không có trong dữ liệu", n)
            return False
    return True


BANNED = ("chắc chắn", "100%", "x10", "x100", "kèo thơm", "không thể thua", "làm giàu nhanh")


def write_post(cfg: dict, pick: dict, btc: dict) -> str | None:
    facts = [pick["item"]] + pick["related_items"]
    data = {"tin": [{"title": f["title"], "source": f["source"], "tóm tắt": f["desc"], "phút_trước": f["age_min"]} for f in facts], "btc": btc}
    now = dt.datetime.now()
    fresh, angle = bot.freshness("breaking")
    text = bot.gemini(cfg, fresh + f"""Viết 1 bài Facebook TIN NÓNG tiếng Việt cho Page, xưng "mình", gọi "anh em", từ DỮ LIỆU. Bài phải GIÚP ÍCH cho người xem.
Bố cục (mỗi mục cách 1 dòng trống):
- Dòng 1: "🚨 TIN NÓNG · {bot.full_date(now)}"
- 1 câu hook mạnh, đúng sự thật.
- "📰 Chuyện gì vừa xảy ra:" 2-4 dòng, CHỈ dùng sự kiện trong dữ liệu, có tên nguồn.
- "🌍 Vì sao quan trọng với crypto:" 2-3 ý, giải thích cơ chế dễ hiểu (dòng tiền, USD, lợi suất, khẩu vị rủi ro...).
- "₿ BTC lúc này: ${btc['price']:,} ({btc['chg_1h']:+}% 1 giờ, {btc['chg_24h']:+}% 24 giờ)" (chép đúng y).
- "🧭 Anh em nên làm gì:" 2-3 hành động cụ thể, an toàn. KHÔNG tự đưa ra mức giá, stop loss hay mục tiêu giá cụ thể nào (không có trong dữ liệu).
- "🔎 Nguồn: ..." tên các nguồn.
- Dòng "{DISCLAIMER}"
- 4-6 hashtag.
Tối đa 1600 ký tự. Chỉ trả về nội dung bài.

DỮ LIỆU:
{json.dumps(data, ensure_ascii=False, indent=1)}""",
                      check=lambda t: f"{btc['price']:,}" in t and "⚠" in t and 400 < len(t) < 2600 and not any(b in t.lower() for b in BANNED)
                      and numbers_ok(t, json.dumps(data, ensure_ascii=False), btc))
    if not text:
        return None
    bot.remember_fresh("breaking", angle, text)
    lines = tidy(text).splitlines()
    head = f"🚨 TIN NÓNG · {bot.full_date(now)}"
    if lines and "TIN NÓNG" in lines[0]:
        lines[0] = head
    else:
        lines = [head, ""] + lines
    return "\n".join(lines)


def video_story(cfg: dict, post: str, btc: dict, state: dict) -> dict | None:
    hooks = "\n".join("- " + h for h in state.get("hooks", [])[-15:]) or "(chưa có)"
    raw = bot.gemini(cfg, f"""Từ BÀI TIN NÓNG dưới đây, viết kịch bản video Reels dọc 30-50 giây, tiếng Việt, cuốn hút, giúp ích người xem.
Video phải sinh động, mới mẻ, khác video trước. Câu hook phải KHÁC HẲN các hook đã dùng:
{hooks}

Trả về JSON đúng dạng:
{{"card_headline": "1 câu tiếng Việt 15-30 từ kiểu tiêu đề báo, nêu đúng sự kiện + con số chính, không emoji",
 "photo_queries": ["3 từ khoá TIẾNG ANH tìm ảnh Wikimedia: tên người / tổ chức / quốc kỳ / toà nhà / vật thể cụ thể trong tin, vd 'Donald Trump', 'Flag of Iran', 'Binance logo', 'Bitcoin coin'"],
 "hook": "câu hook ≤ 9 từ (hiện chữ to trên màn hình)", "hook_sub": "≤ 7 từ",
 "hook_say": "câu đầu video: nêu thẳng sự việc + con số chính, 1-2 câu ngắn, KHÔNG úp mở",
 "what": ["3 ý ≤ 10 từ: chuyện gì xảy ra, có tên/con số cụ thể từ bài"], "what_say": "lời đọc kể chi tiết sự việc, 2-3 câu",
 "facts": ["2-3 con số / chi tiết đáng chú ý nhất trong bài, ≤ 8 từ, phải có số"], "facts_say": "lời đọc giải thích ý nghĩa các con số",
 "why": ["3 ý ≤ 10 từ: vì sao quan trọng với crypto (cơ chế)"], "why_say": "lời đọc giải thích cơ chế, 2-3 câu",
 "btc_say": "1 câu đọc giá BTC lúc này ({video.vn_num(btc['price'])} đô, {'tăng' if btc['chg_1h'] >= 0 else 'giảm'} {abs(btc['chg_1h'])} phần trăm 1 giờ)",
 "todo": ["2-3 việc anh em nên làm ≤ 9 từ"], "todo_say": "lời đọc",
 "cta": "≤ 6 từ kêu follow", "cta_say": "1 câu ngắn kêu follow Page, không rao"}}
{bot.SPOKEN_STYLE}
Không đọc tiêu đề mục, không emoji, số đọc kiểu tiếng Việt.
KHÔNG tự đưa ra mức giá, stop loss, mục tiêu giá nào ngoài giá BTC đã cho.

BÀI TIN NÓNG:
{post}""", temperature=0.9, json_mode=True)
    j = bot.extract_json(raw)
    if j:
        says = [str(v) for kk, v in j.items() if kk.endswith("_say")]
        bad = bot.spoken_filler(says) or ("lời đọc quá dài, cắt gọn" if bot.spoken_too_long(says) else None) \
            or ("what_say đang nhắc lại hook_say, phải kể thêm chi tiết MỚI (ai, ở đâu, vì sao)" if bot.spoken_repeats(str(j.get("hook_say", "")), str(j.get("what_say", ""))) else None)
        if bad:
            log.warning("Lời đọc còn câu sáo rỗng '%s', viết lại", bad)
            raw2 = bot.gemini(cfg, f"Viết lại JSON sau, GIỮ NGUYÊN cấu trúc và dữ kiện, chỉ sửa các trường *_say: bỏ cụm '{bad}' và mọi câu dẫn/úp mở, câu đầu nêu thẳng sự việc.\n{bot.SPOKEN_STYLE}\n{json.dumps(j, ensure_ascii=False)}", temperature=0.5, json_mode=True)
            j = bot.extract_json(raw2) or j
    need = ("hook", "hook_say", "what", "what_say", "facts", "facts_say", "why", "why_say", "btc_say", "todo", "todo_say", "cta", "cta_say")
    if not j or not all(j.get(k) for k in need):
        return None
    col = "g" if btc["chg_1h"] >= 0 else "r"
    return {"hook": j["hook"], "card_headline": j.get("card_headline") or j["hook"], "photo_queries": j.get("photo_queries") or [], "scenes": [
        {"type": "hook", "text": j["hook"], "sub": j.get("hook_sub", ""), "say": j["hook_say"]},
        {"type": "bullets", "title": "Chuyện gì xảy ra", "items": [[x, "a"] for x in j["what"][:3]], "say": j["what_say"]},
        {"type": "bullets", "title": "Con số đáng chú ý", "items": [[x, "h"] for x in j["facts"][:3]], "say": j["facts_say"]},
        {"type": "bullets", "title": "Vì sao quan trọng", "items": [[x, "a"] for x in j["why"][:3]], "say": j["why_say"]},
        {"type": "number", "title": "BTC lúc này", "value": f"${btc['price']:,}", "num": btc["price"], "fmt": "${:,.0f}",
         "sub": f"{btc['chg_1h']:+.2f}% 1 giờ · {btc['chg_24h']:+.2f}% 24 giờ", "series": CHART.get("series", []),
         "color": col, "say": j["btc_say"]},
        {"type": "candles", "title": "BTC 16 giờ qua (nến 15 phút)", "ohlc": CHART.get("ohlc", []), "levels": [],
         "sub": "Giá phản ứng thế nào với tin", "say": f"Trong 24 giờ qua BTC {'tăng' if btc['chg_24h'] >= 0 else 'giảm'} {str(abs(round(btc['chg_24h'], 1))).replace('.', ' phẩy ')} phần trăm."},
        {"type": "bullets", "title": "Anh em nên làm gì", "items": [[x, "g"] for x in j["todo"][:3]], "say": j["todo_say"]},
        {"type": "cta", "text": j["cta"], "say": j["cta_say"]},
    ]}


def card(cfg: dict, post: str, story: dict | None) -> tuple[bytes | None, list[dict]]:
    import cards

    if story:
        return cards.make_card(cfg, post, "TIN NÓNG", accent="#ff3b30", headline=story["card_headline"], queries=story["photo_queries"])
    return cards.make_card(cfg, post, "TIN NÓNG", accent="#ff3b30")


def run(dry: bool) -> int:
    bot.setup_logging()
    cfg = bot.config()
    st = load_state()
    first = "news_seen" not in st
    seen = set(st.get("news_seen", []))
    items = fetch_items()
    new = [i for i in items if i["id"] not in seen]
    st["news_seen"] = (list(seen) + [i["id"] for i in new])[-4000:]
    if first and not dry:
        save_state(st)
        log.info("Lần đầu: ghi nhận %d tin hiện có, từ lượt sau mới đăng tin mới", len(new))
        return 0
    cands = sorted([i for i in new if relevant(i)], key=lambda x: x["age_min"])[:40]
    if not cands:
        save_state(st)
        return 0
    if not dry and big_move() and not bot.has_posted("daily") and dt.datetime.now().hour not in QUIET_HOURS:
        # BTC biến động mạnh mà hôm nay chưa có kèo: đăng bản tin + kèo Auto Liq Zone ngay, không chờ 7h (vẫn 1 kèo/ngày)
        log.info("BTC biến động mạnh, hôm nay chưa có kèo: đăng kèo ngay")
        try:
            bot.publish_day(cfg, bot.generate(cfg))
        except Exception as e:
            log.warning("Đăng kèo sớm lỗi: %s", e)
    ok, why = can_post(st)
    if not ok and big_move():
        ok, why = can_post(st, big=True)
        if ok:
            log.info("BTC biến động mạnh: vượt trần tin nóng trong ngày")
    if not ok and not dry:
        # tin vẫn được giữ lại để lượt sau xét (không đánh dấu đã xem)
        st["news_seen"] = list(seen) + [i["id"] for i in new if i not in cands]
        save_state(st)
        log.info("Có %d tin mới nhưng chưa đăng: %s", len(cands), why)
        return 0
    pick = choose(cfg, cands, st.get("breaking", []))
    save_state(st)
    if not pick:
        log.info("%d tin mới, không tin nào đủ quan trọng", len(cands))
        return 0
    log.info("Tin nóng (%s điểm): %s", pick.get("score"), pick["item"]["title"])
    btc = btc_snapshot()
    post = write_post(cfg, pick, btc)
    if not post:
        log.warning("AI không viết được bài đạt chuẩn, bỏ tin này")
        return 1
    story = video_story(cfg, post, btc, st)
    look = video.pick_look(st, prefer="breaking")
    day = bot.today_dir()
    stamp = dt.datetime.now().strftime("%H%M")
    img, photos = card(cfg, post, story)
    if photos:
        import cards

        post = cards.add_credit(post, photos)
        if story:
            story["scenes"][0]["photo"] = photos[0]["path"]
            if len(photos) > 1 and len(story["scenes"]) > 1:
                story["scenes"][1]["photo"] = photos[1]["path"]
    (day / f"breaking_{stamp}.txt").write_text(post)
    vfile = day / f"breaking_{stamp}.mp4"
    if story:
        try:
            video.make_video(cfg, story, look, vfile)
        except Exception as e:
            log.warning("Làm video tin nóng lỗi: %s", e)
            story = None
    if dry:
        print(post)
        print("video:", vfile if story else "không có", look["style"])
        return 0
    pid = bot.publish_free(cfg, post, [("tin-nong.png", img)] if img else [], kind="breaking")
    rec = {"at": dt.datetime.now().isoformat(timespec="seconds"), "title": pick["item"]["title"], "key": pick.get("key"), "post_id": pid}
    st = load_state()
    st.setdefault("breaking", []).append(rec)
    st["breaking"] = st["breaking"][-100:]
    if story:
        video.remember_look(st, look, story["hook"])
    save_state(st)
    if story:
        caption = post.split("\n\n")[1] if "\n\n" in post else story["hook"]
        caption = f"🚨 {caption}\n📅 {bot.full_date()}\n\nĐọc phân tích đầy đủ trên Page {bot.PAGE_NAME}.\n{DISCLAIMER}\n#TinNong #Bitcoin #Crypto #NhatKyTrade"
        video.publish_reel(cfg, vfile, caption, kind="breaking_reel")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    try:
        sys.exit(run(ap.parse_args().dry))
    except Exception:
        log.exception("breaking lỗi")
        sys.exit(1)
