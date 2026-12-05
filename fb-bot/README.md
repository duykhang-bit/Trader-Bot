# fb-bot: Facebook Page "Nhật ký Trade crypto"

- `bot.py`: lấy giá Binance + tin RSS, tính vùng entry BTC 4H, Gemini viết bài, vẽ chart, đăng lên Page.
- `web.py`: trang điều khiển (đăng bài, đăng bài tự viết kèm ảnh, tải ảnh Page). Server: cổng 5556, mật khẩu = `FB_WEB_PASSWORD`.
- `branding.py`: tạo ảnh đại diện / ảnh bìa vào `output/branding/`.
- Secrets trong `.env` (không commit): `FB_APP_ID, FB_APP_SECRET, FB_PAGE_ID, FB_PAGE_TOKEN, FB_USER_TOKEN, GOOGLE_API_KEY, FB_WEB_PASSWORD, FB_WEB_SECRET`.
- Server: systemd `fbbot-web.service` (web 5556) và `fbbot-post.timer` (07:00 giờ VN).

## Page 2: "Tin tức toàn cầu mỗi ngày" (`news_page.py`)
- Luật nội dung: `NEWS_RULES.md`. Token riêng trong `.env`: `FB_NEWS_PAGE_ID`, `FB_NEWS_PAGE_TOKEN` (`python news_page.py setup` lấy từ `FB_USER_TOKEN`).
- Bản tin 5 tin (≥2 Việt Nam, ≥2 thế giới) + ảnh báo tin + Reels: systemd `fbnews-digest.timer` (07:40, 12:10, 19:10 giờ VN).
- Tin nóng (tối đa 3/ngày, cách nhau ≥150 phút, không đăng 0h–6h): `fbnews-breaking.timer` mỗi 20 phút.
- Chạy thử: `python news_page.py digest --dry` / `breaking --dry`. State + bài trong `output/news/`.
- Page crypto đăng LỆNH THẬT của trading-bot (vào lệnh + kết quả, lời lỗ đều đăng): `trade_posts.py`, `fbbot-trades.timer` mỗi 5 phút. Chỉ đọc file log của trading-bot.
- Trắc nghiệm "Đúng hay sai?" hằng tuần: Page crypto Chủ Nhật 20:30 (`auto.py quiz`, ngân hàng câu đã kiểm tra), Page tin tức Thứ Bảy 20:30 (`news_page.py quiz`).
- Mỗi Reels đăng xong tự đăng thêm lên Tin (Story) của Page.
