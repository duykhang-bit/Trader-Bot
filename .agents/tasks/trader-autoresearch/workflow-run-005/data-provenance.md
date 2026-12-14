<!-- generated-by: autoresearch.reporting; do-not-edit-numbers -->
# Data Provenance

Manifest payload SHA-256: `777f7d206c06da15fec6cba0f623a165bab7ed1638e25fb34a20c1c9f9822c7b`

Locked cutoff: `2026-11-30T23:59:59Z`
Common rows: `34320`
Symbols: `BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT, XRPUSDT, DOGEUSDT, LINKUSDT, AVAXUSDT, ADAUSDT, LTCUSDT`
Requested start: `2023-01-01T00:00:00+00:00`
Requested last bar: `2026-11-30T23:00:00+00:00`
Observed locked start: `2023-01-01T00:00:00+00:00`
Observed locked end: `2026-11-30T23:00:00+00:00`

## Chronological split

| Split | Start inclusive | End exclusive |
| --- | --- | --- |
| train | 2023-01-01T00:00:00Z | 2025-05-08T00:00:00Z |
| validation | 2025-05-08T00:00:00Z | 2026-02-18T00:00:00Z |
| final test | 2026-02-18T00:00:00Z | 2026-11-30T23:00:00.000001Z |

## Historical inputs

| Input | Class | Provider | Limitation |
| --- | --- | --- | --- |
| trade_klines | recorded | Binance USD-M public archive | Candles aggregate trades; they are not order-book snapshots. |
| mark_price_klines | recorded | Binance USD-M public archive | Used for historical trigger and liquidation checks. |
| funding_rate | recorded | Binance USD-M public archive |  |
| archived_metrics | recorded | Binance USD-M public archive when available | Coverage is optional and must be recorded in the manifest. |
| historical_orderbook | unavailable | not present in the selected public archive | Live order-book walls cannot be reconstructed from OHLCV. |
| force_liquidation_events | unavailable | not present in the selected public archive | Liquidation zones may only be labelled as estimates, never recorded events. |

## Checksum-verified daily mark-price repairs

| Symbol | UTC coverage | Archive | SHA-256 | Inserted rows | Source URL |
| --- | --- | --- | --- | --- | --- |
| ADAUSDT | 2023-02-24T00:00:00+00:00 to 2023-02-24T23:00:00+00:00 | ADAUSDT-1h-2023-02-24.zip | e4ca37148ff0c3d01ba5bc93542c075e38f1492460435f8c159e4df2940180d0 | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/ADAUSDT/1h/ADAUSDT-1h-2023-02-24.zip |
| ADAUSDT | 2026-06-29T00:00:00+00:00 to 2026-06-29T23:00:00+00:00 | ADAUSDT-1h-2026-06-29.zip | 18ba600674c0ad0b38c1578deaf5941e103c9e48335fea540e7e04e6f65f27f6 | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/ADAUSDT/1h/ADAUSDT-1h-2026-06-29.zip |
| AVAXUSDT | 2023-02-24T00:00:00+00:00 to 2023-02-24T23:00:00+00:00 | AVAXUSDT-1h-2023-02-24.zip | da15728139531556cefd12d4c62021f5ccb05e57be7426c1f822b3568b8b752a | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/AVAXUSDT/1h/AVAXUSDT-1h-2023-02-24.zip |
| AVAXUSDT | 2026-06-29T00:00:00+00:00 to 2026-06-29T23:00:00+00:00 | AVAXUSDT-1h-2026-06-29.zip | a3645aa2ae14866102b64c1f7def06c9128dc170d13bd63abc6cfacbf92408a6 | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/AVAXUSDT/1h/AVAXUSDT-1h-2026-06-29.zip |
| BNBUSDT | 2023-02-24T00:00:00+00:00 to 2023-02-24T23:00:00+00:00 | BNBUSDT-1h-2023-02-24.zip | 6710bc0b4c1528270631a1a58387295f0a7660383dfcc42f74a96f20e7ac93c6 | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/BNBUSDT/1h/BNBUSDT-1h-2023-02-24.zip |
| BNBUSDT | 2026-06-29T00:00:00+00:00 to 2026-06-29T23:00:00+00:00 | BNBUSDT-1h-2026-06-29.zip | 43c5a12015a2bbc78d571d27e0f5cd03931b674e9449c556eeda3858eec9d3d4 | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/BNBUSDT/1h/BNBUSDT-1h-2026-06-29.zip |
| BTCUSDT | 2023-02-24T00:00:00+00:00 to 2023-02-24T23:00:00+00:00 | BTCUSDT-1h-2023-02-24.zip | 63c0acc05aa90e702975a9a3b3f23612267c2ad5d9328a11c5e96f222d9b541c | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/BTCUSDT/1h/BTCUSDT-1h-2023-02-24.zip |
| BTCUSDT | 2026-06-29T00:00:00+00:00 to 2026-06-29T23:00:00+00:00 | BTCUSDT-1h-2026-06-29.zip | 122fd96f8693a9794e2dbdb4491858078676045170acce68046e32f32f7b4068 | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/BTCUSDT/1h/BTCUSDT-1h-2026-06-29.zip |
| DOGEUSDT | 2023-02-24T00:00:00+00:00 to 2023-02-24T23:00:00+00:00 | DOGEUSDT-1h-2023-02-24.zip | f7c8827f3224a03c2c98890ea134c775a4e3a9beac85d5dde90ede234fa4b547 | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/DOGEUSDT/1h/DOGEUSDT-1h-2023-02-24.zip |
| DOGEUSDT | 2026-06-29T00:00:00+00:00 to 2026-06-29T23:00:00+00:00 | DOGEUSDT-1h-2026-06-29.zip | cc9a614a649061a40c910aa09634891bb13490a0e78ce6f7aba4de2e7d8531e3 | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/DOGEUSDT/1h/DOGEUSDT-1h-2026-06-29.zip |
| ETHUSDT | 2023-02-24T00:00:00+00:00 to 2023-02-24T23:00:00+00:00 | ETHUSDT-1h-2023-02-24.zip | 4a48e5821dd7d2926286de92fa98103840cdd71179632cfd0130b3102c40cc3f | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/ETHUSDT/1h/ETHUSDT-1h-2023-02-24.zip |
| ETHUSDT | 2026-06-29T00:00:00+00:00 to 2026-06-29T23:00:00+00:00 | ETHUSDT-1h-2026-06-29.zip | 29ef5b9ab185b18c7bcb73fd7ba12d14ebcef404367c886ad13705592ef99c20 | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/ETHUSDT/1h/ETHUSDT-1h-2026-06-29.zip |
| LINKUSDT | 2023-02-24T00:00:00+00:00 to 2023-02-24T23:00:00+00:00 | LINKUSDT-1h-2023-02-24.zip | 5cb52cd372729689e4305d10071c54795ef4f2d9d087d7b1931e3134a5ceecef | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/LINKUSDT/1h/LINKUSDT-1h-2023-02-24.zip |
| LINKUSDT | 2026-06-29T00:00:00+00:00 to 2026-06-29T23:00:00+00:00 | LINKUSDT-1h-2026-06-29.zip | 215ef3e4f500ac8e664a8ab948ab9763a38cb12733d25bb8b62a3bb283d55c70 | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/LINKUSDT/1h/LINKUSDT-1h-2026-06-29.zip |
| LTCUSDT | 2023-02-24T00:00:00+00:00 to 2023-02-24T23:00:00+00:00 | LTCUSDT-1h-2023-02-24.zip | f2f78a96ed236551eb224e8c0934be5766211b60a7b049f51cafd658c7df8b15 | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/LTCUSDT/1h/LTCUSDT-1h-2023-02-24.zip |
| LTCUSDT | 2026-06-29T00:00:00+00:00 to 2026-06-29T23:00:00+00:00 | LTCUSDT-1h-2026-06-29.zip | fce56e1cfaae8319d963f537ab6367ad3996417b31e4cbcd8c31a8a7c3e46c5a | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/LTCUSDT/1h/LTCUSDT-1h-2026-06-29.zip |
| SOLUSDT | 2023-02-24T00:00:00+00:00 to 2023-02-24T23:00:00+00:00 | SOLUSDT-1h-2023-02-24.zip | 082dbca2a71fbc5bc87c8ef0599f0105d09b0a38bd2e239afc62da17475522f0 | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/SOLUSDT/1h/SOLUSDT-1h-2023-02-24.zip |
| SOLUSDT | 2026-06-29T00:00:00+00:00 to 2026-06-29T23:00:00+00:00 | SOLUSDT-1h-2026-06-29.zip | fb823a930164896410b30cd46682bfedb9b938cb0c2518de9ef206e230f7306d | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/SOLUSDT/1h/SOLUSDT-1h-2026-06-29.zip |
| XRPUSDT | 2023-02-24T00:00:00+00:00 to 2023-02-24T23:00:00+00:00 | XRPUSDT-1h-2023-02-24.zip | 18cc0a642fcb1f7e80e7d692e90d7ed3eb3b2263032f8c58d18ac41ac121d42b | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/XRPUSDT/1h/XRPUSDT-1h-2023-02-24.zip |
| XRPUSDT | 2026-06-29T00:00:00+00:00 to 2026-06-29T23:00:00+00:00 | XRPUSDT-1h-2026-06-29.zip | 1b94be0070cd35f4d9ade6f28353a3bfef644eeb9553e8cca4a6ad5d2d34be36 | 24 | https://data.binance.vision/data/futures/um/daily/markPriceKlines/XRPUSDT/1h/XRPUSDT-1h-2026-06-29.zip |

## Funding settlement coverage

| Symbol | Start | End | Interval hours | Missing | Status |
| --- | --- | --- | --- | --- | --- |
| ADAUSDT | 2023-01-01T00:00:00+00:00 | 2026-11-30T16:00:00+00:00 | 8.00 | 0 | COMPLETE |
| AVAXUSDT | 2023-01-01T00:00:00+00:00 | 2026-11-30T16:00:00+00:00 | 8.00 | 0 | COMPLETE |
| BNBUSDT | 2023-01-01T00:00:00+00:00 | 2026-11-30T16:00:00+00:00 | 8.00 | 0 | COMPLETE |
| BTCUSDT | 2023-01-01T00:00:00+00:00 | 2026-11-30T16:00:00+00:00 | 8.00 | 0 | COMPLETE |
| DOGEUSDT | 2023-01-01T00:00:00+00:00 | 2026-11-30T16:00:00+00:00 | 8.00 | 0 | COMPLETE |
| ETHUSDT | 2023-01-01T00:00:00+00:00 | 2026-11-30T16:00:00+00:00 | 8.00 | 0 | COMPLETE |
| LINKUSDT | 2023-01-01T00:00:00+00:00 | 2026-11-30T16:00:00+00:00 | 8.00 | 0 | COMPLETE |
| LTCUSDT | 2023-01-01T00:00:00+00:00 | 2026-11-30T16:00:00+00:00 | 8.00 | 0 | COMPLETE |
| SOLUSDT | 2023-01-01T00:00:00+00:00 | 2026-11-30T16:00:00+00:00 | 8.00 | 0 | COMPLETE |
| XRPUSDT | 2023-01-01T00:00:00+00:00 | 2026-11-30T16:00:00+00:00 | 8.00 | 0 | COMPLETE |

Daily repairs insert missing mark-price rows only and never overwrite monthly rows. Funding gaps fail closed instead of becoming zero cash flow.
Historical order-book and force-liquidation data are never reconstructed from candles.
OHLCV volume-profile/liquidity/MSS values remain labelled as proxies.
