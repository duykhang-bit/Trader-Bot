import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from autoresearch.artifacts import (
    ArtifactIntegrityError,
    ArtifactStore,
    ImmutableArtifactError,
    hash_payload,
    sha256_file,
)
from autoresearch.cli import (
    _load_final_evaluation_splits,
    command_benchmark,
    command_finalize,
    command_render,
    command_replay,
    command_review,
    command_verify,
)
from autoresearch.data import (
    ArchiveResource,
    BinanceArchiveClient,
    DataIntegrityError,
    FinalSplitAccessError,
    SealedDataset,
    audit_funding_settlements,
    concatenate_archives,
    default_source_descriptors,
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
        mark = ArchiveResource("markPriceKlines", "BTCUSDT", "1h", 2024, 1, 2)
        self.assertEqual(mark.filename, "BTCUSDT-1h-2024-01-02.zip")
        self.assertEqual(
            mark.relative_url,
            "daily/markPriceKlines/BTCUSDT/1h/BTCUSDT-1h-2024-01-02.zip",
        )

    def test_missing_funding_settlement_fails_closed_instead_of_becoming_zero(self):
        index = pd.DatetimeIndex(
            [
                "2024-01-01T00:00:00Z",
                "2024-01-01T08:00:00Z",
                "2024-01-02T00:00:00Z",
            ]
        )
        funding = pd.DataFrame(
            {
                "funding_time": index,
                "funding_rate": [0.0001, 0.0001, 0.0001],
                "funding_interval_hours": [8, 8, 8],
            },
            index=index,
        )
        with self.assertRaisesRegex(
            DataIntegrityError, "BTCUSDT.*2024-01-01T16:00:00"
        ):
            audit_funding_settlements(
                {"BTCUSDT": funding}, "2024-01-01", "2024-01-02"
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

    def test_common_coverage_rejects_synchronized_late_start(self):
        late = kline_frame(periods=7, start="2024-01-01T01:00:00Z")
        with self.assertRaisesRegex(DataIntegrityError, "requested coverage starts"):
            lock_common_coverage(
                {"BTCUSDT": late},
                {"BTCUSDT": late},
                "1h",
                cutoff="2024-01-01T07:59:59Z",
                requested_start="2024-01-01T00:00:00Z",
            )

    def test_common_coverage_rejects_synchronized_early_end(self):
        early = kline_frame(periods=7)
        with self.assertRaisesRegex(DataIntegrityError, "requested coverage ends"):
            lock_common_coverage(
                {"BTCUSDT": early},
                {"BTCUSDT": early},
                "1h",
                cutoff="2024-01-01T07:59:59Z",
                requested_start="2024-01-01T00:00:00Z",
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

    def test_final_evaluation_receipt_precedes_single_cache_load(self):
        with tempfile.TemporaryDirectory() as temporary:
            receipt = Path(temporary) / "final-read-receipt.json"

            def load_after_receipt(manifest, splits):
                self.assertTrue(receipt.is_file())
                self.assertEqual(splits, tuple(SplitName))
                return {}, {}, {}

            with patch("autoresearch.cli._load_splits", side_effect=load_after_receipt) as loader:
                loaded = _load_final_evaluation_splits({}, receipt)
                self.assertEqual(loaded, ({}, {}, {}))
                with self.assertRaises(ImmutableArtifactError):
                    _load_final_evaluation_splits({}, receipt)
                loader.assert_called_once_with({}, tuple(SplitName))

            payload = json.loads(receipt.read_text(encoding="utf-8"))
            self.assertEqual(payload["role"], "independent_final_reviewer")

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

    def test_invalid_data_run_finishes_without_reading_final_split(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "cache" / "official" / "mark.zip"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"checksum-verified-archive")
            archive_row = {
                "relative_path": "official/mark.zip",
                "path": str(source.resolve()),
                "sha256": sha256_file(source),
                "bytes": source.stat().st_size,
            }
            integrity = {
                "status": "INVALID_DATA",
                "recorded_at": "2026-12-11T00:00:00+00:00",
                "error_type": "DataIntegrityError",
                "reason": "missing recorded mark-price bars",
                "archive_file_count": 1,
                "archive_bytes": source.stat().st_size,
                "archive_files": [archive_row],
                "bar_quality": [
                    {
                        "dataset": "mark_price_klines",
                        "symbol": "BTCUSDT",
                        "rows": 2,
                        "coverage_start": "2024-01-01T00:00:00+00:00",
                        "coverage_end": "2024-01-01T02:00:00+00:00",
                        "duplicate_timestamps": 0,
                        "missing_count": 1,
                        "missing_timestamps": ["2024-01-01T01:00:00+00:00"],
                    }
                ],
                "final_test_accessed": False,
            }
            manifest = {
                "version": 1,
                "status": "INVALID_DATA",
                "created_at": "2026-12-11T00:00:00+00:00",
                "run_id": "run-001",
                "requested_start_date": "2023-01-01",
                "data_cutoff": "2026-11-30",
                "symbols": ["BTCUSDT"],
                "interval": "1h",
                "sources": [row.to_dict() for row in default_source_descriptors()],
                "files": {},
                "common_rows": 0,
                "split": None,
                "experiment_budget": 5,
                "max_drawdown_pct": None,
                "data_integrity_path": "data-integrity.json",
                "data_integrity_sha256": hash_payload(integrity),
                "invalid_reason": integrity["reason"],
            }
            store = ArtifactStore(root, "run-001")
            store.initialize_run(manifest, [], {})
            store.immutable_json("data-integrity.json", integrity)
            store.update_state(
                {
                    "run_id": "run-001",
                    "phase": "INVALID_DATA",
                    "experiment_budget": 5,
                    "experiments_completed": 0,
                    "pending_experiments": [],
                    "review_pending": None,
                    "validation_champion": None,
                    "loop_complete": True,
                    "stop_reason": integrity["reason"],
                }
            )
            args = Namespace(
                artifact_root=str(root),
                run_id="run-001",
                offline=True,
                assert_no_runtime_candidate=False,
            )
            self.assertEqual(command_benchmark(args), 0)
            self.assertEqual(command_review(args), 0)
            self.assertEqual(command_finalize(args), 0)
            self.assertEqual(command_render(args), 0)
            self.assertEqual(command_verify(args), 0)
            self.assertEqual(command_replay(args), 0)
            self.assertFalse((store.run_dir / "final" / "final-read-receipt.json").exists())
            self.assertEqual(json.loads((root / "risk-gate.json").read_text())["verdict"], "NO_CANDIDATE")
            for report in (
                "data-provenance.md",
                "benchmark-report.md",
                "validation-report.md",
                "risk-pareto-report.md",
            ):
                self.assertTrue((root / report).is_file())
            rewritten = json.loads((root / "risk-gate.json").read_text(encoding="utf-8"))
            rewritten["verdict"] = "APPROVED"
            (root / "risk-gate.json").write_text(
                json.dumps(rewritten, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            (root / "accepted-candidate.json").write_text(
                json.dumps({"handoff_hash": hash_payload({})}) + "\n", encoding="utf-8"
            )
            with self.assertRaises(ArtifactIntegrityError):
                command_verify(args)


if __name__ == "__main__":
    unittest.main()
