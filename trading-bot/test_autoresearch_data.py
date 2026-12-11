import hashlib
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

import pandas as pd

from autoresearch.data import (
    ArchiveResource,
    BinanceArchiveClient,
    DataIntegrityError,
    FinalSplitAccessError,
    SealedDataset,
    concatenate_archives,
    lock_common_coverage,
    read_kline_zip,
    resample_closed_bars,
)
from autoresearch.features import (
    FeatureUnavailableError,
    classify_feature,
    recorded_taker_flow,
    validate_feature_request,
)
from autoresearch.model import SourceKind, SplitManifest, SplitName


def kline_frame(periods=8, start="2024-01-01", missing=None):
    index = pd.date_range(start, periods=periods, freq="1h", tz="UTC")
    if missing is not None:
        index = index.delete(missing)
    frame = pd.DataFrame(
        {
            "open_time": index,
            "open": [100 + i for i in range(len(index))],
            "high": [102 + i for i in range(len(index))],
            "low": [99 + i for i in range(len(index))],
            "close": [101 + i for i in range(len(index))],
            "volume": [10.0] * len(index),
            "close_time": index + pd.Timedelta(minutes=59),
            "quote_volume": [1000.0] * len(index),
            "trade_count": [10] * len(index),
            "taker_buy_base": [6.0] * len(index),
            "taker_buy_quote": [600.0] * len(index),
            "ignore": [0] * len(index),
        },
        index=index,
    )
    return frame


class AutoResearchDataTests(unittest.TestCase):
    def test_official_checksum_and_taker_fields_are_preserved(self):
        row = "1704067200000,100,102,99,101,10,1704070799999,1000,10,6,600,0\n"
        blob = io.BytesIO()
        with zipfile.ZipFile(blob, "w") as archive:
            archive.writestr("BTCUSDT-1h-2024-01.csv", row)
        payload = blob.getvalue()
        digest = hashlib.sha256(payload).hexdigest()

        def fetch(url):
            return f"{digest}  archive.zip\n".encode() if url.endswith(".CHECKSUM") else payload

        with tempfile.TemporaryDirectory() as temporary:
            client = BinanceArchiveClient(temporary, fetch_bytes=fetch)
            resource = ArchiveResource("klines", "BTCUSDT", "1h", 2024, 1)
            path = client.fetch(resource)
            frame = read_kline_zip(path)
            self.assertEqual(frame.iloc[0]["taker_buy_base"], 6)
            self.assertEqual(frame.iloc[0]["trade_count"], 10)
            self.assertEqual(client.fetch(resource, offline=True), path)

    def test_metrics_resource_uses_official_daily_archive_shape(self):
        resource = ArchiveResource("metrics", "BTCUSDT", None, 2024, 1, 2)
        self.assertEqual(resource.filename, "BTCUSDT-metrics-2024-01-02.zip")
        self.assertEqual(
            resource.relative_url,
            "daily/metrics/BTCUSDT/BTCUSDT-metrics-2024-01-02.zip",
        )

    def test_bad_archive_checksum_fails_closed(self):
        def fetch(url):
            return ("0" * 64).encode() if url.endswith(".CHECKSUM") else b"not-the-file"

        with tempfile.TemporaryDirectory() as temporary:
            client = BinanceArchiveClient(temporary, fetch_bytes=fetch)
            with self.assertRaises(DataIntegrityError):
                client.fetch(ArchiveResource("klines", "BTCUSDT", "1h", 2024, 1))

    def test_concatenates_preindexed_months_without_timestamp_ambiguity(self):
        frame = kline_frame(periods=8)
        combined = concatenate_archives((frame.iloc[:4], frame.iloc[4:]), "open_time")
        self.assertEqual(len(combined), 8)
        self.assertTrue(combined.index.is_monotonic_increasing)

    def test_common_coverage_rejects_an_internal_gap(self):
        full = kline_frame()
        missing = kline_frame(missing=3)
        with self.assertRaises(DataIntegrityError):
            lock_common_coverage(
                {"BTCUSDT": full, "ETHUSDT": missing},
                {"BTCUSDT": full, "ETHUSDT": missing},
                "1h",
            )

    def test_resampling_uses_complete_closed_groups_only(self):
        frame = kline_frame(periods=6)
        result = resample_closed_bars(frame, "4h")
        self.assertEqual(len(result), 1)
        self.assertEqual(result.iloc[0]["open"], 100)
        self.assertEqual(result.iloc[0]["close"], 104)
        self.assertEqual(result.iloc[0]["taker_buy_base"], 24)

    def test_final_split_is_inaccessible_and_consumed_once(self):
        bars = kline_frame(periods=8)
        funding = pd.DataFrame(
            {"funding_time": bars.index, "funding_rate": [0.0001] * len(bars)},
            index=bars.index,
        )
        split = SplitManifest(
            "2024-01-01T00:00:00Z",
            "2024-01-01T03:00:00Z",
            "2024-01-01T05:00:00Z",
            "2024-01-01T08:00:00Z",
        )
        with tempfile.TemporaryDirectory() as temporary:
            sealed = SealedDataset(
                {"BTCUSDT": bars}, {"BTCUSDT": bars}, {"BTCUSDT": funding}, split,
                Path(temporary) / "receipt.json",
            )
            with self.assertRaises(FinalSplitAccessError):
                sealed.read(SplitName.FINAL_TEST, role="experiment")
            final = sealed.read(
                SplitName.FINAL_TEST, role="independent_final_reviewer", consume_final=True
            )
            self.assertEqual(len(final["trade"]["BTCUSDT"]), 3)
            with self.assertRaises(FinalSplitAccessError):
                sealed.read(
                    SplitName.FINAL_TEST, role="independent_final_reviewer", consume_final=True
                )

    def test_source_labels_and_recorded_flow_do_not_fallback(self):
        frame = kline_frame(periods=25)
        features = recorded_taker_flow(frame, window=5)
        self.assertEqual(features.attrs["source_kind"], SourceKind.RECORDED.value)
        self.assertEqual(classify_feature("volume_profile"), SourceKind.PROXY)
        self.assertEqual(classify_feature("liquidation_zone_estimate"), SourceKind.ESTIMATED)
        with self.assertRaises(FeatureUnavailableError):
            validate_feature_request(["historical_orderbook"], {"BTCUSDT": frame})
        with self.assertRaises(FeatureUnavailableError):
            recorded_taker_flow(frame.drop(columns="taker_buy_base"), window=5)


if __name__ == "__main__":
    unittest.main()
