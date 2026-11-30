# fb-bot: Facebook Page "Nhật ký Trade crypto"

- `bot.py`: lấy giá Binance + tin RSS, tính vùng entry BTC 4H, Gemini viết bài, vẽ chart, đăng lên Page.
- `web.py`: trang điều khiển (đăng bài, đăng bài tự viết kèm ảnh, tải ảnh Page). Server: cổng 5556, mật khẩu = `FB_WEB_PASSWORD`.
- `branding.py`: tạo ảnh đại diện / ảnh bìa vào `output/branding/`.
- Secrets trong `.env` (không commit): `FB_APP_ID, FB_APP_SECRET, FB_PAGE_ID, FB_PAGE_TOKEN, FB_USER_TOKEN, GOOGLE_API_KEY, FB_WEB_PASSWORD, FB_WEB_SECRET`.
- Server: systemd `fbbot-web.service` (web 5556) và `fbbot-post.timer` (07:00 giờ VN).
