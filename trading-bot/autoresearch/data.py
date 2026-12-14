"""Official Binance archive ingestion and sealed chronological data access."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import urllib.error
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import numpy as np
import pandas as pd

from .model import (
    DatasetManifest,
    SourceDescriptor,
    SourceKind,
    SplitManifest,
    SplitName,
    locked_split_from_timestamps,
)


BINANCE_ARCHIVE = "https://data.binance.vision/data/futures/um"
KLINE_COLUMNS = (
    "open_time",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "close_time",
    "quote_volume",
    "trade_count",
    "taker_buy_base",
    "taker_buy_quote",
    "ignore",
)
PRICE_COLUMNS = ("open", "high", "low", "close", "volume")
_NUMERIC_COLUMNS = KLINE_COLUMNS[1:]
_SHA256_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")
_INTERVALS = {
    "1m": "1min",
    "3m": "3min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1h": "1h",
    "2h": "2h",
    "4h": "4h",
    "6h": "6h",
    "8h": "8h",
    "12h": "12h",
    "1d": "1D",
}


class ArchiveNotFound(FileNotFoundError):
    pass


class DataIntegrityError(ValueError):
    pass


class FinalSplitAccessError(PermissionError):
    pass


def _normalize_epoch(value: Any) -> pd.Timestamp:
    text = str(value).strip()
    try:
        raw = int(float(text))
    except ValueError:
        parsed = pd.Timestamp(text)
        return parsed.tz_localize("UTC") if parsed.tzinfo is None else parsed.tz_convert("UTC")
    # Binance archives can use microseconds in newer files.  Normalize both.
    unit = "us" if abs(raw) >= 10**15 else "ms"
    return pd.to_datetime(raw, unit=unit, utc=True)


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def parse_checksum(payload: bytes | str) -> str:
    text = payload.decode("ascii", errors="strict") if isinstance(payload, bytes) else payload
    match = _SHA256_RE.search(text)
    if not match:
        raise DataIntegrityError("Binance checksum file does not contain a SHA-256 digest")
    return match.group(1).lower()


@dataclass(frozen=True)
class ArchiveResource:
    dataset: str
    symbol: str
    interval: str | None
    year: int
    month: int
    day: int | None = None

    @property
    def filename(self) -> str:
        if self.dataset == "metrics":
            if self.day is None:
                raise ValueError("metrics archives are daily and require a day")
            return f"{self.symbol}-metrics-{self.year}-{self.month:02d}-{self.day:02d}.zip"
        stamp = f"{self.year}-{self.month:02d}"
        if self.day is not None:
            stamp = f"{stamp}-{self.day:02d}"
        if self.dataset == "fundingRate":
            return f"{self.symbol}-fundingRate-{stamp}.zip"
        if not self.interval:
            raise ValueError(f"{self.dataset} needs an interval")
        return f"{self.symbol}-{self.interval}-{stamp}.zip"

    @property
    def relative_url(self) -> str:
        if self.dataset == "metrics":
            return f"daily/metrics/{self.symbol}/{self.filename}"
        frequency = "daily" if self.day is not None else "monthly"
        if self.dataset == "fundingRate":
            return f"{frequency}/{self.dataset}/{self.symbol}/{self.filename}"
        return f"{frequency}/{self.dataset}/{self.symbol}/{self.interval}/{self.filename}"


class BinanceArchiveClient:
    """Download public USD-M archives and enforce Binance's checksum contract."""

    def __init__(
        self,
        cache_dir: str | Path,
        base_url: str = BINANCE_ARCHIVE,
        timeout: float = 60.0,
        fetch_bytes: Callable[[str], bytes] | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._fetch_bytes = fetch_bytes or self._urlopen

    def _urlopen(self, url: str) -> bytes:
        request = urllib.request.Request(url, headers={"User-Agent": "trader-autoresearch/1.0"})
        # Retry transient CDN errors (429/5xx, network). Bytes are still checksum-verified.
        for attempt in range(6):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return response.read()
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    raise ArchiveNotFound(url) from exc
                if exc.code not in (429, 500, 502, 503, 504) or attempt == 5:
                    raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt == 5:
                    raise
            time.sleep(min(60, 2 ** attempt * 2))
        raise RuntimeError("unreachable")

    def _paths(self, resource: ArchiveResource) -> tuple[Path, Path]:
        folder = self.cache_dir / resource.dataset / resource.symbol
        if resource.interval:
            folder = folder / resource.interval
        return folder / resource.filename, folder / f"{resource.filename}.CHECKSUM"

    def fetch(self, resource: ArchiveResource, offline: bool = False) -> Path:
        archive_path, checksum_path = self._paths(resource)
        if archive_path.exists() and checksum_path.exists():
            expected = parse_checksum(checksum_path.read_bytes())
            actual = sha256_file(archive_path)
            if actual != expected:
                raise DataIntegrityError(f"cached checksum mismatch for {archive_path}")
            return archive_path
        if offline:
            raise ArchiveNotFound(f"archive is not cached: {archive_path}")

        url = f"{self.base_url}/{resource.relative_url}"
        payload = self._fetch_bytes(url)
        checksum_payload = self._fetch_bytes(f"{url}.CHECKSUM")
        expected = parse_checksum(checksum_payload)
        actual = sha256_bytes(payload)
        if actual != expected:
            raise DataIntegrityError(f"download checksum mismatch for {resource.filename}")

        archive_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_create_once_or_equal(archive_path, payload)
        self._write_create_once_or_equal(checksum_path, checksum_payload)
        return archive_path

    def verified_archive_metadata(
        self, resource: ArchiveResource, offline: bool = True
    ) -> dict[str, Any]:
        """Describe one checksum-verified archive without weakening TLS validation."""

        archive_path = self.fetch(resource, offline=offline)
        _, checksum_path = self._paths(resource)
        expected = parse_checksum(checksum_path.read_bytes())
        actual = sha256_file(archive_path)
        if actual != expected:
            raise DataIntegrityError(f"cached checksum mismatch for {archive_path}")
        with zipfile.ZipFile(archive_path) as archive:
            members = [name for name in archive.namelist() if not name.endswith("/")]
        if len(members) != 1:
            raise DataIntegrityError(f"expected one CSV member in {archive_path}")
        url = f"{self.base_url}/{resource.relative_url}"
        return {
            "url": url,
            "checksum_url": f"{url}.CHECKSUM",
            "archive_filename": resource.filename,
            "archive_member": members[0],
            "archive_path": str(archive_path.resolve()),
            "checksum_path": str(checksum_path.resolve()),
            "archive_sha256": actual,
            "checksum_sha256": expected,
            "checksum_file_sha256": sha256_file(checksum_path),
        }

    @staticmethod
    def _write_create_once_or_equal(path: Path, payload: bytes) -> None:
        try:
            with path.open("xb") as handle:
                handle.write(payload)
        except FileExistsError:
            if path.read_bytes() != payload:
                raise DataIntegrityError(f"refusing to replace cached archive {path}")

    def load_klines(self, resource: ArchiveResource, offline: bool = False) -> pd.DataFrame:
        if resource.dataset not in {"klines", "markPriceKlines", "indexPriceKlines"}:
            raise ValueError("resource is not a kline archive")
        return read_kline_zip(self.fetch(resource, offline=offline))

    def load_funding(self, resource: ArchiveResource, offline: bool = False) -> pd.DataFrame:
        if resource.dataset != "fundingRate":
            raise ValueError("resource is not a funding archive")
        return read_funding_zip(self.fetch(resource, offline=offline))

    def load_metrics(self, resource: ArchiveResource, offline: bool = False) -> pd.DataFrame:
        if resource.dataset != "metrics":
            raise ValueError("resource is not a metrics archive")
        return read_metrics_zip(self.fetch(resource, offline=offline))


def _zip_text(path: str | Path) -> str:
    with zipfile.ZipFile(path) as archive:
        members = [name for name in archive.namelist() if not name.endswith("/")]
        if len(members) != 1:
            raise DataIntegrityError(f"expected one CSV member in {path}")
        return archive.read(members[0]).decode("utf-8-sig")


def _rows_from_zip(path: str | Path) -> list[list[str]]:
    return [row for row in csv.reader(io.StringIO(_zip_text(path))) if row]


def read_kline_zip(path: str | Path) -> pd.DataFrame:
    rows = _rows_from_zip(path)
    if rows and not rows[0][0].strip().lstrip("-").isdigit():
        rows = rows[1:]
    if not rows:
        raise DataIntegrityError(f"empty kline archive: {path}")
    if any(len(row) < len(KLINE_COLUMNS) for row in rows):
        raise DataIntegrityError(f"kline archive has fewer than {len(KLINE_COLUMNS)} columns")
    frame = pd.DataFrame([row[: len(KLINE_COLUMNS)] for row in rows], columns=KLINE_COLUMNS)
    frame["open_time"] = frame["open_time"].map(_normalize_epoch)
    frame["close_time"] = frame["close_time"].map(_normalize_epoch)
    for column in _NUMERIC_COLUMNS:
        if column == "close_time":
            continue
        frame[column] = pd.to_numeric(frame[column], errors="raise")
    frame = frame.sort_values("open_time")
    if frame["open_time"].duplicated(keep=False).any():
        raise DataIntegrityError("duplicate kline timestamps")
    if frame.empty or not frame["open_time"].is_monotonic_increasing:
        raise DataIntegrityError("kline timestamps are invalid")
    frame = frame.set_index("open_time", drop=False)
    return frame


def read_funding_zip(path: str | Path) -> pd.DataFrame:
    rows = _rows_from_zip(path)
    columns = ("funding_time", "funding_rate", "funding_interval_hours")
    if not rows:
        return pd.DataFrame(columns=columns).set_index("funding_time", drop=False)
    header: list[str] | None = None
    if not rows[0][0].strip().lstrip("-").isdigit():
        header = [value.strip().lower() for value in rows.pop(0)]
    records: list[tuple[pd.Timestamp, float, float]] = []
    for row in rows:
        if header:
            time_index = next((i for i, key in enumerate(header) if "time" in key), 0)
            rate_index = next((i for i, key in enumerate(header) if "rate" in key), len(row) - 1)
            interval_index = next(
                (i for i, key in enumerate(header) if "interval" in key), None
            )
        else:
            time_index, rate_index, interval_index = 0, len(row) - 1, None
        interval = float(row[interval_index]) if interval_index is not None else float("nan")
        records.append(
            (_normalize_epoch(row[time_index]), float(row[rate_index]), interval)
        )
    frame = pd.DataFrame(records, columns=columns)
    frame = frame.sort_values("funding_time")
    if frame["funding_time"].duplicated(keep=False).any():
        raise DataIntegrityError("duplicate funding timestamps")
    return frame.set_index("funding_time", drop=False)


def read_metrics_zip(path: str | Path) -> pd.DataFrame:
    text = _zip_text(path)
    frame = pd.read_csv(io.StringIO(text))
    if frame.empty:
        raise DataIntegrityError(f"empty metrics archive: {path}")
    timestamp_column = next(
        (column for column in frame.columns if "time" in column.lower()), frame.columns[0]
    )
    frame["timestamp"] = frame[timestamp_column].map(_normalize_epoch)
    frame = frame.sort_values("timestamp")
    if frame["timestamp"].duplicated(keep=False).any():
        raise DataIntegrityError("duplicate metrics timestamps")
    return frame.set_index("timestamp", drop=False)


def concatenate_archives(frames: Iterable[pd.DataFrame], timestamp_column: str) -> pd.DataFrame:
    frames = list(frames)
    if not frames:
        raise DataIntegrityError("no archives were available")
    normalized = [frame.reset_index(drop=True) for frame in frames]
    result = pd.concat(normalized, axis=0, ignore_index=True).sort_values(timestamp_column)
    duplicates = result[timestamp_column].duplicated(keep=False)
    if duplicates.any():
        raise DataIntegrityError("duplicate timestamps across monthly archives")
    return result.set_index(timestamp_column, drop=False)


def audit_funding_settlements(
    funding: Mapping[str, pd.DataFrame],
    requested_start: str | datetime | pd.Timestamp,
    requested_cutoff: str | datetime | pd.Timestamp,
) -> list[dict[str, Any]]:
    """Fail closed when archived funding cadence leaves a settlement unaccounted for."""

    start = pd.Timestamp(requested_start)
    start = start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")
    cutoff = pd.Timestamp(requested_cutoff)
    cutoff = cutoff.tz_localize("UTC") if cutoff.tzinfo is None else cutoff.tz_convert("UTC")
    end_exclusive = (
        cutoff + pd.Timedelta(days=1)
        if isinstance(requested_cutoff, str) and len(requested_cutoff) == 10
        else cutoff
    )
    tolerance = pd.Timedelta(minutes=1)
    evidence: list[dict[str, Any]] = []
    failed: list[str] = []
    for symbol, raw in sorted(funding.items()):
        missing: list[pd.Timestamp] = []
        reasons: list[str] = []
        if raw is None or raw.empty:
            reasons.append("no recorded funding settlements")
            frame = pd.DataFrame()
        else:
            frame = raw.reset_index(drop=True).copy()
        required = {"funding_time", "funding_rate", "funding_interval_hours"}
        if not frame.empty and required.difference(frame.columns):
            reasons.append(
                "missing columns: " + ", ".join(sorted(required.difference(frame.columns)))
            )
        if not reasons:
            frame["funding_time"] = pd.to_datetime(frame["funding_time"], utc=True)
            frame = frame.sort_values("funding_time")
            if frame["funding_time"].duplicated(keep=False).any():
                reasons.append("duplicate settlement timestamps")
            rates = pd.to_numeric(frame["funding_rate"], errors="coerce")
            intervals = pd.to_numeric(frame["funding_interval_hours"], errors="coerce")
            if rates.isna().any() or not np.isfinite(rates.to_numpy()).all():
                reasons.append("non-finite funding rate")
            if (
                intervals.isna().any()
                or not np.isfinite(intervals.to_numpy()).all()
                or (intervals <= 0).any()
            ):
                reasons.append("missing or invalid funding_interval_hours metadata")
            frame = frame.loc[
                (frame["funding_time"] >= start - tolerance)
                & (frame["funding_time"] < end_exclusive)
            ].copy()
            if frame.empty:
                reasons.append("no settlements inside requested coverage")
        if not reasons:
            normalized = pd.DatetimeIndex(frame["funding_time"]).round("1s")
            intervals = pd.to_numeric(
                frame["funding_interval_hours"], errors="raise"
            ).to_numpy(dtype=float)
            if abs(normalized[0] - start) > tolerance:
                cursor = start
                while cursor < normalized[0] - tolerance:
                    missing.append(cursor)
                    cursor += pd.Timedelta(hours=float(intervals[0]))
                reasons.append("first settlement does not cover requested start")
            for index in range(1, len(normalized)):
                step = pd.Timedelta(hours=float(intervals[index]))
                expected = normalized[index - 1] + step
                while expected < normalized[index] - tolerance:
                    missing.append(expected)
                    expected += step
                if abs(normalized[index] - expected) > tolerance:
                    reasons.append(
                        f"cadence mismatch before {normalized[index].isoformat()}"
                    )
            cursor = normalized[-1] + pd.Timedelta(hours=float(intervals[-1]))
            while cursor < end_exclusive - tolerance:
                missing.append(cursor)
                cursor += pd.Timedelta(hours=float(intervals[-1]))
            if missing:
                reasons.append("one or more archived funding settlements are missing")
        missing = sorted(set(value.round("1s") for value in missing))
        row = {
            "dataset": "funding_rate",
            "symbol": symbol,
            "rows": int(len(frame)),
            "coverage_start": (
                pd.Timestamp(frame.iloc[0]["funding_time"]).isoformat()
                if len(frame) else None
            ),
            "coverage_end": (
                pd.Timestamp(frame.iloc[-1]["funding_time"]).isoformat()
                if len(frame) else None
            ),
            "interval_hours": (
                sorted(
                    set(
                        float(value)
                        for value in pd.to_numeric(
                            frame.get("funding_interval_hours", pd.Series(dtype=float)),
                            errors="coerce",
                        ).dropna()
                    )
                )
                if len(frame) else []
            ),
            "missing_count": len(missing),
            "missing_timestamps": [value.isoformat() for value in missing],
            "status": "COMPLETE" if not reasons else "INVALID",
            "reasons": reasons,
        }
        evidence.append(row)
        if reasons:
            timestamps = ", ".join(row["missing_timestamps"]) or "none enumerated"
            failed.append(
                f"{symbol}: missing=[{timestamps}]; reasons={'; '.join(reasons)}"
            )
    if failed:
        raise DataIntegrityError(
            "funding settlement coverage failed closed: " + " | ".join(failed)
        )
    return evidence


def interval_timedelta(interval: str) -> pd.Timedelta:
    try:
        return pd.Timedelta(_INTERVALS[interval])
    except KeyError as exc:
        raise ValueError(f"unsupported interval: {interval}") from exc


def validate_regular_bars(frame: pd.DataFrame, interval: str) -> None:
    if frame.empty:
        raise DataIntegrityError("bar frame is empty")
    if "open_time" not in frame:
        raise DataIntegrityError("bar frame needs open_time")
    timestamps = pd.DatetimeIndex(frame["open_time"])
    if timestamps.tz is None:
        raise DataIntegrityError("bar timestamps must be timezone-aware")
    if timestamps.has_duplicates or not timestamps.is_monotonic_increasing:
        raise DataIntegrityError("bar timestamps must be unique and increasing")
    expected = pd.date_range(timestamps[0], timestamps[-1], freq=interval_timedelta(interval), tz="UTC")
    missing = expected.difference(timestamps)
    if len(missing):
        preview = ", ".join(str(value) for value in missing[:3])
        raise DataIntegrityError(f"missing {len(missing)} {interval} bars; first: {preview}")
    numeric = frame[list(PRICE_COLUMNS)].apply(pd.to_numeric, errors="coerce")
    if numeric.isna().any().any() or not np.isfinite(numeric.to_numpy()).all():
        raise DataIntegrityError("bar prices contain missing or non-finite values")
    if (numeric[["open", "high", "low", "close"]] <= 0).any().any():
        raise DataIntegrityError("bar prices must be positive")
    if (numeric["volume"] < 0).any():
        raise DataIntegrityError("bar volume cannot be negative")


def lock_common_coverage(
    trade_bars: Mapping[str, pd.DataFrame],
    mark_bars: Mapping[str, pd.DataFrame],
    interval: str,
    cutoff: str | datetime | pd.Timestamp | None = None,
    requested_start: str | datetime | pd.Timestamp | None = None,
) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame], pd.DatetimeIndex]:
    """Require every symbol and mark series to cover the requested locked range."""

    if not trade_bars or set(trade_bars) != set(mark_bars):
        raise DataIntegrityError("trade and mark datasets must have the same non-empty universe")
    all_frames = [*trade_bars.values(), *mark_bars.values()]
    for frame in all_frames:
        validate_regular_bars(frame, interval)
    observed_start = max(pd.Timestamp(frame["open_time"].iloc[0]) for frame in all_frames)
    observed_end = min(pd.Timestamp(frame["open_time"].iloc[-1]) for frame in all_frames)
    step = interval_timedelta(interval)

    if requested_start is not None:
        start = pd.Timestamp(requested_start)
        start = start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")
        start = start.floor(step)
        late = [
            pd.Timestamp(frame["open_time"].iloc[0])
            for frame in all_frames
            if pd.Timestamp(frame["open_time"].iloc[0]) > start
        ]
        if late:
            raise DataIntegrityError(
                f"requested coverage starts at {start.isoformat()}, but observed data starts at "
                f"{max(late).isoformat()}"
            )
    else:
        start = observed_start

    if cutoff is not None:
        cutoff_ts = pd.Timestamp(cutoff)
        cutoff_ts = (
            cutoff_ts.tz_localize("UTC") if cutoff_ts.tzinfo is None else cutoff_ts.tz_convert("UTC")
        )
        end = cutoff_ts.floor(step)
        early = [
            pd.Timestamp(frame["open_time"].iloc[-1])
            for frame in all_frames
            if pd.Timestamp(frame["open_time"].iloc[-1]) < end
        ]
        if early:
            raise DataIntegrityError(
                f"requested coverage ends at {end.isoformat()}, but observed data ends at "
                f"{min(early).isoformat()}"
            )
    else:
        end = observed_end
    if start >= end:
        raise DataIntegrityError("datasets have no overlapping coverage")
    common = pd.date_range(start, end, freq=step, tz="UTC")
    if len(common) < 5:
        raise DataIntegrityError("common coverage is too short")
    trimmed_trade: dict[str, pd.DataFrame] = {}
    trimmed_mark: dict[str, pd.DataFrame] = {}
    for destination, source in ((trimmed_trade, trade_bars), (trimmed_mark, mark_bars)):
        for symbol, frame in source.items():
            indexed = frame.set_index("open_time", drop=False)
            missing = common.difference(indexed.index)
            if len(missing):
                raise DataIntegrityError(f"{symbol} is missing bars inside requested coverage")
            destination[symbol] = indexed.loc[common].copy()
    return trimmed_trade, trimmed_mark, common


def resample_closed_bars(frame: pd.DataFrame, interval: str) -> pd.DataFrame:
    """Aggregate only complete source bars; partial trailing bars are discarded."""

    validate_regular_bars(frame, "1h")
    if interval == "1h":
        return frame.copy()
    if interval not in _INTERVALS:
        raise ValueError(f"unsupported interval: {interval}")
    size = int(interval_timedelta(interval) / pd.Timedelta(hours=1))
    if size < 1:
        raise ValueError("resampling below one hour is unsupported")
    work = frame.set_index("open_time", drop=False).copy()
    group = np.arange(len(work)) // size
    complete_rows = len(work) // size * size
    work = work.iloc[:complete_rows]
    group = group[:complete_rows]
    if work.empty:
        raise DataIntegrityError("not enough source bars to resample")
    aggregations: dict[str, str] = {
        "open_time": "first",
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    }
    for column in ("close_time", "quote_volume", "trade_count", "taker_buy_base", "taker_buy_quote"):
        if column in work:
            aggregations[column] = "last" if column == "close_time" else "sum"
    result = work.groupby(group, sort=True).agg(aggregations)
    result = result.set_index("open_time", drop=False)
    result.attrs["closed_bar_interval"] = interval
    result.attrs["source_rows_per_bar"] = size
    return result


class SealedDataset:
    """Return split copies while keeping final rows inaccessible to researchers."""

    FINAL_ROLES = frozenset({"final_reviewer", "independent_final_reviewer"})

    def __init__(
        self,
        trade_bars: Mapping[str, pd.DataFrame],
        mark_bars: Mapping[str, pd.DataFrame],
        funding: Mapping[str, pd.DataFrame],
        split: SplitManifest,
        final_receipt: str | Path | None = None,
    ) -> None:
        if set(trade_bars) != set(mark_bars) or set(trade_bars) != set(funding):
            raise DataIntegrityError("trade, mark, and funding universes differ")
        self._trade = dict(trade_bars)
        self._mark = dict(mark_bars)
        self._funding = dict(funding)
        self.split = split
        self.final_receipt = Path(final_receipt) if final_receipt else None

    def _bounds(self, split: SplitName | str, role: str, consume_final: bool) -> tuple[pd.Timestamp, pd.Timestamp]:
        split = SplitName(split)
        if split is SplitName.FINAL_TEST:
            if role not in self.FINAL_ROLES:
                raise FinalSplitAccessError("experiment commands cannot read final-test rows")
            if not consume_final:
                raise FinalSplitAccessError("final reads must create the one-time receipt")
            self._consume_final_receipt(role)
        lower, upper = self.split.interval(split)
        return pd.Timestamp(lower), pd.Timestamp(upper)

    def _consume_final_receipt(self, role: str) -> None:
        if self.final_receipt is None:
            raise FinalSplitAccessError("a final-test receipt path is required")
        self.final_receipt.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"role": role, "read_at": datetime.now(timezone.utc).isoformat()},
            sort_keys=True,
        ).encode("utf-8")
        try:
            with self.final_receipt.open("xb") as handle:
                handle.write(payload)
        except FileExistsError as exc:
            raise FinalSplitAccessError("the final test has already been read") from exc

    @staticmethod
    def _slice(frame: pd.DataFrame, column: str, lower: pd.Timestamp, upper: pd.Timestamp) -> pd.DataFrame:
        values = pd.to_datetime(frame[column], utc=True)
        return frame.loc[(values >= lower) & (values < upper)].copy(deep=True)

    def read(
        self,
        split: SplitName | str,
        role: str = "experiment",
        consume_final: bool = False,
    ) -> dict[str, dict[str, pd.DataFrame]]:
        lower, upper = self._bounds(split, role, consume_final)
        return {
            "trade": {
                symbol: self._slice(frame, "open_time", lower, upper)
                for symbol, frame in self._trade.items()
            },
            "mark": {
                symbol: self._slice(frame, "open_time", lower, upper)
                for symbol, frame in self._mark.items()
            },
            "funding": {
                symbol: self._slice(frame, "funding_time", lower, upper)
                for symbol, frame in self._funding.items()
            },
        }


def default_source_descriptors() -> tuple[SourceDescriptor, ...]:
    return (
        SourceDescriptor(
            "trade_klines",
            SourceKind.RECORDED,
            "Binance USD-M public archive",
            KLINE_COLUMNS,
            "Candles aggregate trades; they are not order-book snapshots.",
        ),
        SourceDescriptor(
            "mark_price_klines",
            SourceKind.RECORDED,
            "Binance USD-M public archive",
            KLINE_COLUMNS,
            "Used for historical trigger and liquidation checks.",
        ),
        SourceDescriptor(
            "funding_rate",
            SourceKind.RECORDED,
            "Binance USD-M public archive",
            ("funding_time", "funding_rate"),
        ),
        SourceDescriptor(
            "archived_metrics",
            SourceKind.RECORDED,
            "Binance USD-M public archive when available",
            limitation="Coverage is optional and must be recorded in the manifest.",
        ),
        SourceDescriptor(
            "historical_orderbook",
            SourceKind.UNAVAILABLE,
            "not present in the selected public archive",
            limitation="Live order-book walls cannot be reconstructed from OHLCV.",
        ),
        SourceDescriptor(
            "force_liquidation_events",
            SourceKind.UNAVAILABLE,
            "not present in the selected public archive",
            limitation="Liquidation zones may only be labelled as estimates, never recorded events.",
        ),
    )


def build_manifest(
    symbols: Iterable[str],
    interval: str,
    data_cutoff: str,
    common_index: pd.DatetimeIndex,
    files: Mapping[str, Mapping[str, Any]],
    created_at: str | None = None,
) -> DatasetManifest:
    if common_index.tz is None:
        raise DataIntegrityError("common index must be UTC-aware")
    split = locked_split_from_timestamps(common_index.to_pydatetime())
    return DatasetManifest(
        version=1,
        created_at=created_at or datetime.now(timezone.utc).isoformat(),
        data_cutoff=data_cutoff,
        symbols=tuple(symbols),
        interval=interval,
        split=split,
        sources=default_source_descriptors(),
        files=files,
        common_rows=len(common_index),
    )


def month_range(start: str, end: str) -> list[tuple[int, int]]:
    start_ts, end_ts = pd.Timestamp(start), pd.Timestamp(end)
    year, month = start_ts.year, start_ts.month
    rows: list[tuple[int, int]] = []
    while (year, month) <= (end_ts.year, end_ts.month):
        rows.append((year, month))
        month += 1
        if month == 13:
            year, month = year + 1, 1
    return rows


def write_normalized_csv(frame: pd.DataFrame, path: str | Path) -> dict[str, Any]:
    """Write a cache file atomically and return manifest metadata."""

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    frame.to_csv(temporary, index=False, compression="gzip" if destination.suffix == ".gz" else None)
    os.replace(temporary, destination)
    return {"path": str(destination.resolve()), "sha256": sha256_file(destination), "rows": len(frame)}
