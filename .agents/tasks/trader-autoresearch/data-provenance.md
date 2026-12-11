<!-- generated-by: autoresearch.reporting; do-not-edit-numbers -->
# Data Provenance

Manifest payload SHA-256: `8cb0f162a22029fb7470b65a967ad41f6cf45dae7988fcb1cea7d566e020d1d3`
Data-integrity payload SHA-256: `ab2ec9dd043e1d6baa76d8ac8adacc9082b136ff5ed4ab836f2a7055ab945680`

Status: **INVALID_DATA**

Requested start: `2023-01-01`
Requested cutoff: `2026-11-30`
Verified archive files: `2820`
Verified archive bytes: `25414849`

Fail-closed reason: missing 48 1h bars; first: 2023-02-24 00:00:00+00:00, 2023-02-24 01:00:00+00:00, 2023-02-24 02:00:00+00:00

No chronological split was sealed and no final-test row was read.

## Historical inputs

| Input | Class | Provider | Limitation |
| --- | --- | --- | --- |
| trade_klines | recorded | Binance USD-M public archive | Candles aggregate trades; they are not order-book snapshots. |
| mark_price_klines | recorded | Binance USD-M public archive | Used for historical trigger and liquidation checks. |
| funding_rate | recorded | Binance USD-M public archive |  |
| archived_metrics | recorded | Binance USD-M public archive when available | Coverage is optional and must be recorded in the manifest. |
| historical_orderbook | unavailable | not present in the selected public archive | Live order-book walls cannot be reconstructed from OHLCV. |
| force_liquidation_events | unavailable | not present in the selected public archive | Liquidation zones may only be labelled as estimates, never recorded events. |

## Bar coverage audit

| Dataset | Symbol | Rows | Missing bars | First missing | Last missing |
| --- | --- | --- | --- | --- | --- |
| trade_klines | ADAUSDT | 34320 | 0 |  |  |
| trade_klines | AVAXUSDT | 34320 | 0 |  |  |
| trade_klines | BNBUSDT | 34320 | 0 |  |  |
| trade_klines | BTCUSDT | 34320 | 0 |  |  |
| trade_klines | DOGEUSDT | 34320 | 0 |  |  |
| trade_klines | ETHUSDT | 34320 | 0 |  |  |
| trade_klines | LINKUSDT | 34320 | 0 |  |  |
| trade_klines | LTCUSDT | 34320 | 0 |  |  |
| trade_klines | SOLUSDT | 34320 | 0 |  |  |
| trade_klines | XRPUSDT | 34320 | 0 |  |  |
| mark_price_klines | ADAUSDT | 34272 | 48 | 2023-02-24T00:00:00+00:00 | 2026-06-29T23:00:00+00:00 |
| mark_price_klines | AVAXUSDT | 34272 | 48 | 2023-02-24T00:00:00+00:00 | 2026-06-29T23:00:00+00:00 |
| mark_price_klines | BNBUSDT | 34272 | 48 | 2023-02-24T00:00:00+00:00 | 2026-06-29T23:00:00+00:00 |
| mark_price_klines | BTCUSDT | 34272 | 48 | 2023-02-24T00:00:00+00:00 | 2026-06-29T23:00:00+00:00 |
| mark_price_klines | DOGEUSDT | 34272 | 48 | 2023-02-24T00:00:00+00:00 | 2026-06-29T23:00:00+00:00 |
| mark_price_klines | ETHUSDT | 34272 | 48 | 2023-02-24T00:00:00+00:00 | 2026-06-29T23:00:00+00:00 |
| mark_price_klines | LINKUSDT | 34272 | 48 | 2023-02-24T00:00:00+00:00 | 2026-06-29T23:00:00+00:00 |
| mark_price_klines | LTCUSDT | 34272 | 48 | 2023-02-24T00:00:00+00:00 | 2026-06-29T23:00:00+00:00 |
| mark_price_klines | SOLUSDT | 34272 | 48 | 2023-02-24T00:00:00+00:00 | 2026-06-29T23:00:00+00:00 |
| mark_price_klines | XRPUSDT | 34272 | 48 | 2023-02-24T00:00:00+00:00 | 2026-06-29T23:00:00+00:00 |

Historical order-book and force-liquidation data were not invented.
Recorded trade/taker fields and recorded mark-price archives remain distinct from OHLCV proxies.
