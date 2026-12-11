"""Validated models shared by data, simulation, artifacts, and gating."""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Sequence


_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


class SourceKind(str, Enum):
    """How a historical input was obtained."""

    RECORDED = "recorded"
    PROXY = "ohlcv_proxy"
    ESTIMATED = "estimated"
    UNAVAILABLE = "unavailable"


class SplitName(str, Enum):
    TRAIN = "train"
    VALIDATION = "validation"
    FINAL_TEST = "final_test"


class GateVerdict(str, Enum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    NO_CANDIDATE = "NO_CANDIDATE"
    NEEDS_RISK_DECISION = "NEEDS_RISK_DECISION"


def _utc_iso(value: str | datetime) -> str:
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise TypeError("timestamp must be an ISO string or datetime")
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _to_primitive(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return _to_primitive(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): _to_primitive(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_primitive(item) for item in value]
    return value


def ensure_finite(value: Any, path: str = "root") -> None:
    """Reject NaN and infinity before an artifact is serialized."""

    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{path} must be finite")
    if isinstance(value, Mapping):
        for key, item in value.items():
            ensure_finite(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            ensure_finite(item, f"{path}[{index}]")


def canonical_json(value: Any) -> str:
    primitive = _to_primitive(value)
    ensure_finite(primitive)
    return json.dumps(primitive, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def content_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SourceDescriptor:
    name: str
    kind: SourceKind
    provider: str
    fields: tuple[str, ...] = ()
    limitation: str = ""

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("source name is required")
        if self.kind is SourceKind.UNAVAILABLE and not self.limitation:
            raise ValueError("unavailable sources need a limitation")

    def to_dict(self) -> dict[str, Any]:
        return _to_primitive(self)


@dataclass(frozen=True)
class SplitManifest:
    """Chronological half-open intervals fixed before experiments run."""

    coverage_start: str
    train_end: str
    validation_end: str
    coverage_end: str
    final_reads_allowed: int = 1

    def __post_init__(self) -> None:
        values = tuple(
            _utc_iso(value)
            for value in (
                self.coverage_start,
                self.train_end,
                self.validation_end,
                self.coverage_end,
            )
        )
        if list(values) != sorted(values) or len(set(values)) != 4:
            raise ValueError("split boundaries must be strictly increasing")
        if self.final_reads_allowed != 1:
            raise ValueError("the sealed final test must be readable exactly once")
        object.__setattr__(self, "coverage_start", values[0])
        object.__setattr__(self, "train_end", values[1])
        object.__setattr__(self, "validation_end", values[2])
        object.__setattr__(self, "coverage_end", values[3])

    def interval(self, split: SplitName | str) -> tuple[str, str]:
        split = SplitName(split)
        if split is SplitName.TRAIN:
            return self.coverage_start, self.train_end
        if split is SplitName.VALIDATION:
            return self.train_end, self.validation_end
        return self.validation_end, self.coverage_end

    def classify(self, timestamp: str | datetime) -> SplitName:
        value = _utc_iso(timestamp)
        if not self.coverage_start <= value < self.coverage_end:
            raise ValueError("timestamp is outside locked common coverage")
        if value < self.train_end:
            return SplitName.TRAIN
        if value < self.validation_end:
            return SplitName.VALIDATION
        return SplitName.FINAL_TEST

    def to_dict(self) -> dict[str, Any]:
        return _to_primitive(self)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "SplitManifest":
        return cls(**{key: value[key] for key in (
            "coverage_start", "train_end", "validation_end", "coverage_end"
        )}, final_reads_allowed=int(value.get("final_reads_allowed", 1)))


@dataclass(frozen=True)
class DatasetManifest:
    version: int
    created_at: str
    data_cutoff: str
    symbols: tuple[str, ...]
    interval: str
    split: SplitManifest
    sources: tuple[SourceDescriptor, ...]
    files: Mapping[str, Mapping[str, Any]]
    common_rows: int

    def __post_init__(self) -> None:
        if self.version != 1:
            raise ValueError("unsupported dataset manifest version")
        if not self.symbols or len(set(self.symbols)) != len(self.symbols):
            raise ValueError("symbols must be a non-empty unique sequence")
        if self.common_rows < 3:
            raise ValueError("common coverage needs at least three rows")
        object.__setattr__(self, "created_at", _utc_iso(self.created_at))
        cutoff = self.data_cutoff
        if "T" not in cutoff:
            cutoff = f"{cutoff}T23:59:59Z"
        object.__setattr__(self, "data_cutoff", _utc_iso(cutoff))
        ensure_finite(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return _to_primitive(self)

    @property
    def manifest_hash(self) -> str:
        return content_hash(self.to_dict())

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "DatasetManifest":
        return cls(
            version=int(value["version"]),
            created_at=str(value["created_at"]),
            data_cutoff=str(value["data_cutoff"]),
            symbols=tuple(value["symbols"]),
            interval=str(value["interval"]),
            split=SplitManifest.from_dict(value["split"]),
            sources=tuple(
                SourceDescriptor(
                    name=row["name"],
                    kind=SourceKind(row["kind"]),
                    provider=row["provider"],
                    fields=tuple(row.get("fields", ())),
                    limitation=row.get("limitation", ""),
                )
                for row in value["sources"]
            ),
            files=value["files"],
            common_rows=int(value["common_rows"]),
        )


@dataclass(frozen=True)
class ExecutionScenario:
    name: str = "base"
    initial_equity: float = 200.0
    leverage: float = 1.0
    fee_rate: float = 0.0005
    slippage_bps: float = 2.0
    maintenance_margin_rate: float = 0.005
    liquidation_fee_rate: float = 0.005
    allocation_fraction: float = 1.0
    stop_delay_bars: int = 0
    stop_delay_bps: float = 0.0
    force_close_on_missing_bar: bool = True

    def __post_init__(self) -> None:
        ensure_finite(_to_primitive(self))
        if self.initial_equity <= 0:
            raise ValueError("initial_equity must be positive")
        if not 1 <= self.leverage <= 10:
            raise ValueError("leverage sensitivity is limited to 1x through 10x")
        if not 0 <= self.fee_rate < 0.1:
            raise ValueError("fee_rate is outside a plausible range")
        if self.slippage_bps < 0 or self.stop_delay_bps < 0:
            raise ValueError("slippage cannot be negative")
        if not 0 <= self.maintenance_margin_rate < 1 / self.leverage:
            raise ValueError("maintenance margin must be below initial margin")
        if not 0 <= self.liquidation_fee_rate < 0.1:
            raise ValueError("liquidation fee is outside a plausible range")
        if not 0 < self.allocation_fraction <= 1:
            raise ValueError("allocation_fraction must be in (0, 1]")
        if self.stop_delay_bars < 0:
            raise ValueError("stop_delay_bars cannot be negative")

    def to_dict(self) -> dict[str, Any]:
        return _to_primitive(self)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ExecutionScenario":
        return cls(**dict(value))


@dataclass(frozen=True)
class ExperimentSpec:
    experiment_id: str
    hypothesis: str
    strategy_id: str
    parameters: Mapping[str, Any]
    universe: tuple[str, ...]
    timeframe: str = "4h"
    feature_sources: Mapping[str, SourceKind | str] = field(default_factory=dict)
    scenarios: tuple[ExecutionScenario, ...] = field(default_factory=lambda: (ExecutionScenario(),))
    citations: tuple[str, ...] = ()
    version: int = 1

    def __post_init__(self) -> None:
        if not _ID_RE.fullmatch(self.experiment_id):
            raise ValueError("invalid experiment_id")
        if not _ID_RE.fullmatch(self.strategy_id):
            raise ValueError("invalid strategy_id")
        if not self.hypothesis.strip():
            raise ValueError("a preregistered hypothesis is required")
        if not self.universe or len(set(self.universe)) != len(self.universe):
            raise ValueError("universe must be a non-empty unique sequence")
        if self.version != 1:
            raise ValueError("unsupported experiment spec version")
        normalized = {key: SourceKind(value) for key, value in self.feature_sources.items()}
        object.__setattr__(self, "feature_sources", normalized)
        if not self.scenarios:
            raise ValueError("at least one execution scenario is required")
        ensure_finite(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return _to_primitive(self)

    @property
    def spec_hash(self) -> str:
        return content_hash(self.to_dict())

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ExperimentSpec":
        return cls(
            experiment_id=str(value["experiment_id"]),
            hypothesis=str(value["hypothesis"]),
            strategy_id=str(value["strategy_id"]),
            parameters=dict(value.get("parameters", {})),
            universe=tuple(value["universe"]),
            timeframe=str(value.get("timeframe", "4h")),
            feature_sources=dict(value.get("feature_sources", {})),
            scenarios=tuple(
                ExecutionScenario.from_dict(row) for row in value.get("scenarios", ({},))
            ),
            citations=tuple(value.get("citations", ())),
            version=int(value.get("version", 1)),
        )


def locked_split_from_timestamps(
    timestamps: Sequence[str | datetime], train_fraction: float = 0.6, validation_fraction: float = 0.2
) -> SplitManifest:
    """Create a deterministic 60/20/20 split from common sorted timestamps."""

    if not 0 < train_fraction < 1 or not 0 < validation_fraction < 1:
        raise ValueError("split fractions must be between zero and one")
    if train_fraction + validation_fraction >= 1:
        raise ValueError("the final split must be non-empty")
    normalized = sorted({_utc_iso(value) for value in timestamps})
    if len(normalized) < 5:
        raise ValueError("at least five timestamps are required")
    train_index = max(1, min(len(normalized) - 3, int(len(normalized) * train_fraction)))
    validation_index = max(
        train_index + 1,
        min(len(normalized) - 2, int(len(normalized) * (train_fraction + validation_fraction))),
    )
    end = datetime.fromisoformat(normalized[-1].replace("Z", "+00:00"))
    # Coverage is half-open. Add one microsecond so the final recorded row is included.
    end = end.replace(tzinfo=timezone.utc) if end.tzinfo is None else end.astimezone(timezone.utc)
    coverage_end = (end.timestamp() + 0.000001)
    end_iso = datetime.fromtimestamp(coverage_end, timezone.utc).isoformat().replace("+00:00", "Z")
    return SplitManifest(
        coverage_start=normalized[0],
        train_end=normalized[train_index],
        validation_end=normalized[validation_index],
        coverage_end=end_iso,
    )
