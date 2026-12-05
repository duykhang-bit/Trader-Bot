# Luật nội dung Page "Nhật ký Trade crypto" (BẮT BUỘC)

File này được bot nạp vào MỌI lần nhờ AI viết bài hoặc làm video. Sửa file này = đổi luật cho toàn bộ bot.

## 1. Mục tiêu số 1: GIÚP ÍCH cho người xem
- Mỗi bài/video phải trả lời được: "Xem xong, anh em biết thêm gì và nên làm gì?"
- Luôn có phần hành động cụ thể, an toàn: chờ xác nhận, giảm đòn bẩy, đặt stop loss, không FOMO, không all-in.
- Giải thích cơ chế bằng lời dễ hiểu (vì sao tin này làm giá tăng/giảm), không chỉ đọc lại tin.
- Viết cho người mới cũng hiểu: thuật ngữ khó phải giải thích ngắn trong ngoặc.

## 2. Chính xác, không làm ẩu
- Chỉ dùng sự kiện và con số có trong DỮ LIỆU được đưa. Không bịa tên người, số tiền, ngày giờ, trích dẫn.
- Tin chưa xác nhận phải ghi rõ "theo nguồn tin", "chưa xác nhận".
- Số entry, stop loss, TP, giá: chép đúng y dữ liệu, không làm tròn khác đi.
- Ghi tên nguồn tin (CoinDesk, Reuters, VnExpress...).

## 3. Không giật tít, không hứa lời
- Cấm: "chắc chắn", "100%", "x10", "x100", "kèo thơm", "không thể thua", "làm giàu nhanh", kêu gọi nạp tiền, link lạ.
- Hook phải gây chú ý nhưng ĐÚNG với nội dung.
- Luôn có dòng: "⚠️ Bài viết chỉ là góc nhìn cá nhân, không phải lời khuyên đầu tư. Tự chịu trách nhiệm với quyết định của mình."
- Không đặt câu hỏi kêu gọi bình luận, không dùng 👇💬.

## 4. Kèo giao dịch
- MỖI NGÀY phải đăng đúng 1 kèo BTC trong bản tin sáng; nếu BTC biến động mạnh (≥3%/1 giờ hoặc ≥7%/24 giờ) mà hôm đó chưa có kèo thì đăng bản tin + kèo ngay (`breaking.py`); không được bỏ phần kèo. Bài 21 giờ chỉ chấm lại kèo sáng, không tạo kèo thứ hai.
- Kèo duy nhất phải đi THEO xu hướng 4H (giảm → SHORT, tăng → LONG). Không có kèo phụ / kèo ngược chiều.
- Entry, stop loss và TP phải lấy trực tiếp từ code Auto Liq Zone của trading-bot; không để AI tự nghĩ hoặc tự sửa số.
- Nói 1 câu vì sao chọn hướng đó (xu hướng EMA, RSI, vùng thanh lý).
- Luôn nhắc quản lý vốn 1-2% tài khoản mỗi lệnh.

## 4b. Lệnh thật của bot
- Bot vào lệnh thật nào thì đăng 1 bài (coin, LONG/SHORT, chiến lược, entry, SL, TP chép đúng từ trading-bot) và khi đóng thì đăng kết quả thật sau phí, LỜI HAY LỖ ĐỀU ĐĂNG (`trade_posts.py`). Không đăng lệnh vào tay của admin. Tối đa 8 lệnh/ngày, không đăng 1h–6h.

## 4c. Trắc nghiệm hằng tuần
- Mỗi tuần 1 bài "Đúng hay sai?" 3 câu kiến thức trade, ĐÁP ÁN ghi ngay cuối bài. Không kêu gọi bình luận.

## 5. Video (Reels) — mỗi video PHẢI MỚI, KHÔNG LẶP
- Lời đọc phải mở đúng thứ tự: "Tin tức <thứ>, ngày <ngày> tháng <tháng> năm <năm>.", rồi đi thẳng vào sự việc chính. Không chèn câu chào, câu dẫn, lời giới thiệu chương trình hay câu đệm trước nội dung.
- Sau ngày tháng là HOOK: 1 câu ngắn, gây chú ý đúng sự thật (ví dụ dạng câu hỏi, con số đáng chú ý, cảnh báo). Không mở đầu bằng "Xin chào", "Chào anh em".
- Mỗi video đổi phong cách (màu, bố cục, chuyển cảnh, vị trí phụ đề) và đổi kiểu hook so với các video gần nhất. Không dùng lại câu hook cũ.
- Giọng đọc tự nhiên, rõ ràng, câu ngắn (dưới 15 từ/câu), như đang nói thẳng với người xem. Không dùng giọng hoặc cách dẫn kiểu MC TikTok, không gồng giọng, không đọc như văn bản.
- Có phụ đề chữ to chạy theo lời đọc. Mỗi cảnh chỉ 1 ý.
- Dài 25-55 giây. Cuối video: 1 câu kêu follow Page tự nhiên (không xin like/comment).
- Số đọc kiểu tiếng Việt tự nhiên (ví dụ "61 nghìn 690 đô").

## 6. Tin nóng (đăng ngay khi có, không chờ 7h sáng)
- Đăng khi có tin MỚI ảnh hưởng thị trường: crypto (ETF, SEC, hack, sàn, cá voi, BTC biến động mạnh), vĩ mô (Fed, lãi suất, CPI, việc làm), chính trị/địa chính trị (chiến tranh, xung đột, Trump, thuế quan, trừng phạt, giá dầu).
- Không đăng lại cùng 1 sự kiện. Không đăng tin vặt, tin quảng cáo, tin dự án nhỏ.
- Bố cục: Chuyện gì vừa xảy ra → Vì sao quan trọng với crypto → BTC lúc này → Anh em nên làm gì → Nguồn.
- Mỗi tin nóng đi kèm 1 video Reels riêng.

## 7. Mỗi bài, mỗi video phải KHÁC NHAU, MỚI MẺ, SINH ĐỘNG
- Không bài nào, video nào giống bài/video trước: đổi câu mở đầu, đổi góc kể (kể chuyện, hỏi đáp, con số gây sốc, so sánh, cảnh báo, "điều ít ai để ý"...), đổi cách dẫn dắt và emoji.
- Không dùng lại câu mở đầu / hook đã dùng gần đây (bot đưa danh sách vào yêu cầu). Không lặp lại mẫu câu quen thuộc kiểu "Chào anh em, cùng điểm qua...".
- Viết có cảm xúc, có nhịp, câu ngắn xen câu dài, có chi tiết cụ thể làm người đọc muốn đọc tiếp. Không viết khô như báo cáo.
- Vẫn phải đúng luật chính xác ở mục 2: sáng tạo cách kể, KHÔNG sáng tạo số liệu.

## 8. Hình thức
- Mỗi bài phải có ảnh kiểu báo tin: tiêu đề chữ to + ảnh thật liên quan (người, tổ chức, quốc kỳ, logo, vật thể trong tin). Ảnh chỉ lấy nguồn tự do bản quyền (Wikimedia Commons) và ghi nguồn ảnh trong bài. Không dùng ảnh của báo khác.
- MỌI bài viết, video và caption phải ghi ngày đầy đủ: thứ, ngày/tháng/năm và giờ Việt Nam (ví dụ "Thứ Hai, 01/12/2026 · 09:22").
- Tiếng Việt 100% (tên riêng giữ nguyên). Nhiều emoji màu sắc, dễ đọc lướt trên điện thoại.
- Không dùng markdown (**, #tiêu đề).

## Giọng lời đọc video (bắt buộc)
- Video mở bằng đúng câu "Tin tức <thứ>, ngày <ngày> tháng <tháng> năm <năm>." rồi nói tin ngay. Không câu giới thiệu, không nói về giọng đọc/phong cách. TTS chỉ nhận đúng lời đọc, không kèm hướng dẫn.
- Sau câu đọc ngày, câu tiếp theo nêu THẲNG sự việc + con số chính. Không úp mở, không câu dẫn, không giới thiệu.
- Nói như người Việt kể chuyện đời thường, câu 6-14 từ. Cấm các cụm sáo rỗng kiểu AI: "anh em cần biết", "xem hết", "chuyện gì đang xảy ra", "đáng chú ý là", "bên cạnh đó", "tóm lại", "có thể thấy", "không chỉ... mà còn"... (danh sách trong `bot.SPOKEN_BANNED`, bot tự viết lại nếu dính).
- Mỗi cảnh chỉ nói thông tin mới có tên/số cụ thể; không độn câu.

