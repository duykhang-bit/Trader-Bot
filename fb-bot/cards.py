"""Ảnh bài đăng kiểu báo tin: tiêu đề chữ to phía trên + 1-2 ảnh thật phía dưới.

Ảnh thật lấy từ Wikimedia Commons (giấy phép tự do: Public domain / CC0 / CC BY / CC BY-SA), có ghi nguồn tác giả.
"""
import hashlib
import json
import re
from pathlib import Path

import matplotlib
import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

import bot
from bot import PAGE_NAME, log

FONT_DIR = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
BOLD = str(FONT_DIR / "DejaVuSans-Bold.ttf")
REG = str(FONT_DIR / "DejaVuSans.ttf")
PHOTOS = bot.OUT / "photos"
UA = {"User-Agent": "NhatKyTradeBot/1.0 (Facebook page news cards; contact via page)"}
OK_LICENSES = ("public domain", "cc0", "cc by", "pd")
CW, CH = 1080, 1350


def _clean_html(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s or "").strip()


def find_photo(query: str) -> dict | None:
    """Tìm 1 ảnh tự do bản quyền khớp query. Trả {"path", "credit", "license"} hoặc None."""
    PHOTOS.mkdir(parents=True, exist_ok=True)
    try:
        r = requests.get("https://commons.wikimedia.org/w/api.php", headers=UA, timeout=20, params={
            "action": "query", "generator": "search", "gsrsearch": f"filetype:bitmap {query}", "gsrnamespace": 6, "gsrlimit": 12,
            "prop": "imageinfo", "iiprop": "url|extmetadata|size", "iiurlwidth": 1200, "format": "json"}).json()
    except Exception as e:
        log.warning("Tìm ảnh lỗi (%s): %s", query, e)
        return None
    pages = sorted((r.get("query") or {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
    words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2 and w not in ("logo", "flag", "the", "and", "building")]
    best = None
    for p in pages:
        ii = (p.get("imageinfo") or [{}])[0]
        meta = ii.get("extmetadata", {})
        lic = (meta.get("LicenseShortName", {}).get("value") or "").lower()
        title = p["title"].lower()
        if not any(lic.startswith(x) for x in OK_LICENSES) or "nc" in lic or "nd" in lic:
            continue
        if ii.get("width", 0) < 500 or ii.get("height", 0) < 400:
            continue
        if any(bad in title for bad in ("screenshot", "screen of", "map of", "diagram", "chart", ".svg", "collage")):
            continue
        hits = sum(w in title for w in words)
        if words and hits == 0:
            continue
        score = hits * 10 - p.get("index", 0)
        if not best or score > best[0]:
            best = (score, ii, meta, lic)
    if not best:
        log.info("Không có ảnh tự do cho: %s", query)
        return None
    _, ii, meta, lic = best
    url = ii.get("thumburl") or ii["url"]
    f = PHOTOS / (hashlib.md5(url.encode()).hexdigest()[:16] + ".jpg")
    if not f.exists():
        try:
            data = requests.get(url, headers=UA, timeout=40).content
            Image.open(__import__("io").BytesIO(data)).convert("RGB").save(f, quality=90)
        except Exception as e:
            log.warning("Tải ảnh lỗi: %s", e)
            return None
    artist = _clean_html(meta.get("Artist", {}).get("value", ""))[:60] or "Wikimedia Commons"
    return {"path": str(f), "credit": artist, "license": meta.get("LicenseShortName", {}).get("value", "")}


def photos_for(queries: list[str], n: int = 2) -> list[dict]:
    out, seen = [], set()
    for q in queries:
        if len(out) >= n:
            break
        ph = find_photo(q)
        if ph and ph["path"] not in seen:
            seen.add(ph["path"])
            out.append(ph)
    return out


def credit_line(photos: list[dict]) -> str:
    if not photos:
        return ""
    return "📷 Ảnh: " + "; ".join(f"{p['credit']} / Wikimedia Commons ({p['license']})" for p in photos)


def add_credit(text: str, photos: list[dict]) -> str:
    """Chèn dòng ghi nguồn ảnh ngay trước dòng cảnh báo ⚠ (hoặc cuối bài)."""
    line = credit_line(photos)
    if not line:
        return text
    lines = text.splitlines()
    # dòng cảnh báo cuối bài (tìm từ dưới lên, để không chèn vào giữa tin có emoji ⚠)
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].strip().startswith("⚠"):
            return "\n".join(lines[:i] + [line] + lines[i:])
    return text + "\n" + line


def _fill(img: Image.Image, w: int, h: int) -> Image.Image:
    r = max(w / img.width, h / img.height)
    img = img.resize((int(img.width * r) + 1, int(img.height * r) + 1), Image.LANCZOS)
    x, y = (img.width - w) // 2, max(0, int((img.height - h) * 0.3))
    return img.crop((x, y, x + w, y + h))


def _wrap(draw, text: str, font, maxw: int) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        t = (cur + " " + word).strip()
        if draw.textlength(t, font=font) <= maxw:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def news_card(headline: str, photos: list[dict], accent: str = "#f7931a", tag: str = "", date: str = "",
              logo: str = "NK", page_name: str | None = None) -> bytes:
    """Ảnh 1080x1350: khung tiêu đề tối phía trên, ảnh thật phía dưới (giống bài báo tin trên Facebook)."""
    card = Image.new("RGB", (CW, CH), "#141414")
    d = ImageDraw.Draw(card)
    photo_h = 560 if photos else 0
    top_h = CH - photo_h
    # tiêu đề: tự chọn cỡ chữ lớn nhất vừa khung
    for size in range(76, 38, -4):
        font = ImageFont.truetype(BOLD, size)
        lines = _wrap(d, headline, font, CW - 110)
        lh = int(size * 1.28)
        if lh * len(lines) <= top_h - 260:
            break
    y = 150 + (top_h - 260 - lh * len(lines)) // 2
    for ln in lines:
        w = d.textlength(ln, font=font)
        d.text(((CW - w) / 2, y), ln, font=font, fill="#ffffff")
        y += lh
    # đầu card: logo chữ + tag + ngày
    small = ImageFont.truetype(BOLD, 30)
    d.ellipse((45, 40, 115, 110), fill=accent)
    d.text((80, 75), logo, font=ImageFont.truetype(BOLD, 30), fill="#141414", anchor="mm")
    d.text((135, 52), page_name or PAGE_NAME, font=small, fill="#ffffff")
    if date:
        d.text((135, 90), date, font=ImageFont.truetype(REG, 24), fill="#a3a3a3")
    if tag:
        tw = d.textlength(tag, font=small) + 40
        d.rounded_rectangle((CW - 45 - tw, 50, CW - 45, 100), radius=14, fill=accent)
        d.text((CW - 45 - tw / 2, 75), tag, font=small, fill="#141414", anchor="mm")
    d.rectangle((0, top_h - 8, CW, top_h), fill=accent)
    # ảnh thật
    if photos:
        n = len(photos[:2])
        gap = 10
        w = (CW - gap * (n - 1)) // n
        for k, ph in enumerate(photos[:2]):
            try:
                im = _fill(Image.open(ph["path"]).convert("RGB"), w, photo_h)
                im = ImageEnhance.Contrast(im).enhance(1.08)
                card.paste(im, (k * (w + gap), top_h))
            except Exception as e:
                log.warning("Ghép ảnh lỗi: %s", e)
        cr = "Ảnh: Wikimedia Commons"
        f2 = ImageFont.truetype(REG, 20)
        tw = d.textlength(cr, font=f2)
        d.rectangle((CW - tw - 24, CH - 36, CW, CH), fill="#000000")
        d.text((CW - tw - 12, CH - 32), cr, font=f2, fill="#d4d4d4")
    import io

    buf = io.BytesIO()
    card.save(buf, format="PNG")
    return buf.getvalue()


def blurred_background(photo: str, w: int, h: int, dim: float = 0.45) -> Image.Image:
    im = _fill(Image.open(photo).convert("RGB"), w, h)
    return ImageEnhance.Brightness(im.filter(ImageFilter.GaussianBlur(2))).enhance(dim)


def card_meta(cfg: dict, text: str) -> dict:
    """AI rút tiêu đề kiểu báo + từ khoá ảnh từ nội dung bài."""
    raw = bot.gemini(cfg, f"""Từ BÀI dưới đây, tạo tiêu đề ảnh kiểu báo tin Facebook và từ khoá tìm ảnh.
Trả JSON: {{"headline": "1 câu tiếng Việt 15-30 từ, nêu đúng sự kiện chính và con số quan trọng nhất trong bài, hấp dẫn nhưng không giật tít sai sự thật, không emoji",
"photo_queries": ["3 từ khoá TIẾNG ANH để tìm ảnh trên Wikimedia Commons: tên người/tổ chức/quốc kỳ/toà nhà/vật thể cụ thể xuất hiện trong bài, ví dụ 'Changpeng Zhao', 'Binance logo', 'Flag of Hong Kong', 'Bitcoin coin', 'Federal Reserve Eccles Building'"]}}
BÀI:
{text[:2500]}""", temperature=0.6, json_mode=True, rules=False)
    j = bot.extract_json(raw) or {}
    hl = (j.get("headline") or "").strip()
    qs = [q for q in j.get("photo_queries", []) if isinstance(q, str)][:3]
    return {"headline": hl, "photo_queries": qs or ["Bitcoin coin"]}


def make_card(cfg: dict, text: str, tag: str, accent: str = "#f7931a", headline: str = "", queries: list[str] | None = None) -> tuple[bytes | None, list[dict]]:
    meta = {"headline": headline, "photo_queries": queries or []}
    if not headline or not queries:
        m = card_meta(cfg, text)
        meta["headline"] = headline or m["headline"]
        meta["photo_queries"] = queries or m["photo_queries"]
    if not meta["headline"]:
        return None, []
    photos = photos_for(meta["photo_queries"] + ["Bitcoin coin"])
    return news_card(meta["headline"], photos, accent=accent, tag=tag, date=bot.full_date()), photos


if __name__ == "__main__":
    bot.setup_logging()
    ph = photos_for(["Changpeng Zhao", "Binance logo"])
    data = news_card("Không còn là sàn giao dịch crypto đơn thuần, Binance đang lấn sân sang thị trường chứng khoán", ph, tag="TIN NÓNG",
                     date=bot.full_date())
    (bot.OUT / "test_card.png").write_bytes(data)
    print(json.dumps(ph, ensure_ascii=False))
