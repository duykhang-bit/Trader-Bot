# Tóm tắt nghiên cứu AutoPilot (cập nhật 2026-12-14)

Mọi con số bên dưới lấy từ file kết quả máy tạo ra, đường dẫn ghi ở cuối mỗi phần.
Vốn $200, chia đều 10 coin (BTC, ETH, SOL, BNB, XRP, DOGE, LINK, AVAX, ADA, LTC),
khung 4h, đã trừ phí Binance, trượt giá và funding thật. Kết quả quá khứ không đảm bảo lời.

## 1. Trạng thái hiện tại

- **Chưa có tính năng AutoPilot chạy thật.** Không có nút trên dashboard, không đặt lệnh.
- Code đã làm: thư mục `trading-bot/autoresearch/` (công cụ backtest chạy offline) và
  workflow `.kiro/workflows/trader-autoresearch.workflow.json`. Không sửa bot cũ.
- Lý do chưa làm AutoPilot: chưa có chiến lược nào thắng bot EMA hiện tại ở bước test cuối.

Chia dữ liệu theo thời gian:
- Train: 01/2023 – 05/2025 (thị trường tăng mạnh)
- Validation: 05/2025 – 02/2026 (thị trường xấu)
- Test cuối: 02/2026 – 11/2026 (dữ liệu chưa dùng để chọn chiến lược)

## 2. Đã test những gì

| Lần chạy | Chiến lược | Kết quả |
| --- | --- | --- |
| run-002 | Trend CTA, momentum chéo, mean reversion, lọc taker flow, volume profile + MSS | Cả 5 bị loại |
| run-003 | Breakout long/short, Turtle 55/20, quét thanh khoản rồi lấy lại vùng (theo trend và trong sideway), kết hợp | Cả 5 bị loại. Turtle 55/20 tốt nhất |
| run-005 | Kết hợp bot EMA + Turtle (4 cách) | EXP-203 qua validation, **trượt test cuối** |

### Validation (05/2025 – 02/2026), 1x

| Chiến lược | Lời | Drawdown |
| --- | --- | --- |
| Bot EMA hiện tại (chỉ long) | +$26.68 | 19.5% |
| Turtle 55/20 long/short (EXP-102) | +$46.07 | 22.4% |
| EMA + short của Turtle (EXP-203) | +$33.69 | 13.8% |

### Test cuối (02/2026 – 11/2026), 1x

| Chiến lược | Lời | Drawdown |
| --- | --- | --- |
| Bot EMA hiện tại | **+$16.59** | 16.0% |
| EXP-203 | +$7.97 | 11.1% |

Kết luận: **REJECTED.** EXP-203 lỗ ít hơn nhưng cũng lời ít hơn bot EMA. Kiểm tra thống kê
(bootstrap) cũng không qua. Nguồn: `workflow-run-005/risk-gate.json`.

### Đòn bẩy (thăm dò trên train/validation)

| Đòn bẩy | Bot EMA | Kết hợp 70/30 (EXP-204) |
| --- | --- | --- |
| 1x | drawdown 20–28% | drawdown 20–25% |
| 2x | — | drawdown 36–43% |
| 5x | drawdown 64–80% | drawdown 66–75% |
| 10x | drawdown 87–98%, bị thanh lý nhiều lần | — |
| 20x | **cháy tài khoản** (−90% đến −100%) | — |

Mức hợp lý: 1x–2x. Từ 3x trở lên chạm hoặc vượt mức −46% bạn đã chê.

## 3. Những điều đã rút ra

- Bot EMA mạnh khi thị trường tăng (+173% ở train) nhưng yếu khi thị trường xấu (+13%).
- Turtle long/short thì ngược lại, nên kết hợp có lý, nhưng chưa thắng ở test cuối.
- "Quét thanh khoản rồi lấy lại vùng" khi tự động hóa thì lệnh nhỏ và nhiều, phí ăn hết lời.
- Trailing của bot cũ (`bot.py` hàm `trailing_profit_lock`) dời SL về hòa vốn khi lời 3%,
  nên hay cắt lời sớm. Chưa sửa vì bạn muốn tính năng mới đứng riêng.

## 4. Cần làm tiếp

1. Bạn chọn mức drawdown tối đa chấp nhận được (ví dụ 20% hay 25%) và đòn bẩy (1x hay 2x).
2. Thử tiếp: dồn vốn vào 3–4 coin mạnh thay vì chia 10; backtest nới trailing cho bot cũ.
3. Chờ dữ liệu từ 12/2026 trở đi để có đoạn test cuối hoàn toàn mới (đoạn 02–11/2026 đã bị xem).
4. Chỉ khi có chiến lược qua test cuối mới viết AutoPilot: service riêng, tab trên dashboard,
   PAPER mặc định, REAL do bạn tự bật và xác nhận.
5. Nếu cần nhanh hơn: viết lại bộ mô phỏng (hiện mỗi lần chạy 1–4 phút, test cuối mất ~20 phút).

## 5. Ghi chú trung thực

- run-004 bị ngắt giữa test cuối, sau khi đã mở dữ liệu cuối nhưng chưa ra kết luận.
  Nó được chạy lại nguyên vẹn thành run-005. Cả hai đều được giữ lại.
- Các cách kết hợp ở run-005 được nghĩ ra sau khi đã xem kết quả validation của run-003.
- Không bịa dữ liệu orderbook hay thanh lý. Thanh khoản/MSS chỉ là ước lượng từ nến.

## Cách chạy lại

```powershell
cd trading-bot
py -3 -m autoresearch.cli prepare --artifact-root <thư mục> --run-id run-xxx --data-cutoff 2026-11-30 --experiment-budget 4 --max-drawdown-pct unset --hypothesis-set round4
py -3 -m autoresearch.cli benchmark --artifact-root <thư mục> --run-id run-xxx
py -3 -m autoresearch.cli experiment --artifact-root <thư mục> --run-id run-xxx   # lặp, mỗi lần kèm review
py -3 -m autoresearch.cli review --artifact-root <thư mục> --run-id run-xxx
py -3 -m autoresearch.cli finalize --artifact-root <thư mục> --run-id run-xxx
py -3 -m autoresearch.cli verify --artifact-root <thư mục> --run-id run-xxx
```
