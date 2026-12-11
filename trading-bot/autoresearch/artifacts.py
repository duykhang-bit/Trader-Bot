"""Create-once research artifacts, canonical hashes, and checksum verification."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import tempfile
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .model import ExperimentSpec, canonical_json, ensure_finite


class ArtifactIntegrityError(ValueError):
    pass


class ImmutableArtifactError(FileExistsError):
    pass


def _primitive(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return _primitive(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): _primitive(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_primitive(item) for item in value]
    return value


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def hash_payload(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _json_bytes(payload: Any) -> bytes:
    value = _primitive(payload)
    ensure_finite(value)
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _safe_child(root: Path, relative: str | Path) -> Path:
    candidate = (root / relative).resolve()
    resolved_root = root.resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError("artifact path escapes its root") from exc
    return candidate


def write_bytes_create_once(path: str | Path, payload: bytes) -> Path:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with destination.open("xb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise ImmutableArtifactError(f"immutable artifact already exists: {destination}") from exc
    return destination


def write_json_create_once(path: str | Path, payload: Any) -> Path:
    return write_bytes_create_once(path, _json_bytes(payload))


def write_csv_create_once(
    path: str | Path,
    rows: Iterable[Mapping[str, Any]],
    fieldnames: Sequence[str] | None = None,
) -> Path:
    materialized = [dict(row) for row in rows]
    if fieldnames is None:
        fieldnames = tuple(materialized[0]) if materialized else ()
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = destination.open("x", newline="", encoding="utf-8")
    except FileExistsError as exc:
        raise ImmutableArtifactError(f"immutable artifact already exists: {destination}") from exc
    try:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="raise")
        writer.writeheader()
        for row in materialized:
            ensure_finite(row)
            writer.writerow(row)
        handle.flush()
        os.fsync(handle.fileno())
    finally:
        handle.close()
    return destination


def atomic_write_json(path: str | Path, payload: Any) -> Path:
    """Replace mutable orchestration state, never immutable experiment evidence."""

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    data = _json_bytes(payload)
    handle, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=str(destination.parent)
    )
    try:
        with os.fdopen(handle, "wb") as temporary:
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_name, destination)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)
    return destination


class ArtifactStore:
    """Own one run and enforce preregistration plus immutable result paths."""

    def __init__(self, artifact_root: str | Path, run_id: str) -> None:
        if not run_id or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_." for char in run_id):
            raise ValueError("invalid run_id")
        self.artifact_root = Path(artifact_root).resolve()
        self.run_id = run_id
        self.run_dir = self.artifact_root / "runs" / run_id
        self.experiments_dir = self.run_dir / "experiments"

    def initialize_run(
        self,
        manifest: Mapping[str, Any],
        hypotheses: Sequence[Mapping[str, Any]],
        gate_manifest: Mapping[str, Any],
    ) -> None:
        try:
            self.run_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise ImmutableArtifactError(f"run already exists: {self.run_dir}") from exc
        self.experiments_dir.mkdir()
        write_json_create_once(self.run_dir / "manifest.json", manifest)
        write_json_create_once(self.run_dir / "hypotheses.json", list(hypotheses))
        write_json_create_once(self.run_dir / "gate-manifest.json", gate_manifest)

    def immutable_json(self, relative: str | Path, payload: Any) -> Path:
        return write_json_create_once(_safe_child(self.run_dir, relative), payload)

    def immutable_csv(
        self,
        relative: str | Path,
        rows: Iterable[Mapping[str, Any]],
        fieldnames: Sequence[str] | None = None,
    ) -> Path:
        return write_csv_create_once(_safe_child(self.run_dir, relative), rows, fieldnames)

    def register_experiment(self, spec: ExperimentSpec) -> Path:
        directory = _safe_child(self.experiments_dir, spec.experiment_id)
        try:
            directory.mkdir(parents=False, exist_ok=False)
        except FileExistsError as exc:
            raise ImmutableArtifactError(
                f"experiment path is immutable and already exists: {spec.experiment_id}"
            ) from exc
        write_json_create_once(directory / "spec.json", spec.to_dict())
        write_json_create_once(
            directory / "registration.json",
            {
                "experiment_id": spec.experiment_id,
                "spec_hash": spec.spec_hash,
                "registered_at": datetime.now(timezone.utc).isoformat(),
                "final_split_access": False,
            },
        )
        return directory

    def registered_spec(self, experiment_id: str) -> ExperimentSpec:
        path = _safe_child(self.experiments_dir, Path(experiment_id) / "spec.json")
        if not path.is_file():
            raise ArtifactIntegrityError(f"experiment is not preregistered: {experiment_id}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        spec = ExperimentSpec.from_dict(payload)
        registration = json.loads((path.parent / "registration.json").read_text(encoding="utf-8"))
        if registration.get("spec_hash") != spec.spec_hash:
            raise ArtifactIntegrityError("registered spec hash does not match spec.json")
        return spec

    def write_experiment_results(
        self,
        experiment_id: str,
        summary: Mapping[str, Any],
        ledgers: Mapping[str, Iterable[Mapping[str, Any]]] | None = None,
    ) -> Path:
        self.registered_spec(experiment_id)
        result_dir = _safe_child(self.experiments_dir, Path(experiment_id) / "result")
        try:
            result_dir.mkdir(exist_ok=False)
        except FileExistsError as exc:
            raise ImmutableArtifactError(
                f"experiment result is immutable and already exists: {experiment_id}"
            ) from exc
        write_json_create_once(result_dir / "metrics.json", summary)
        fallback_fields = {
            "ledger": (
                "timestamp", "event", "symbol", "strategy", "side", "quantity", "price",
                "notional", "gross_pnl", "fees", "slippage", "funding_pnl",
                "liquidation_pnl", "net_pnl", "equity_after", "reason", "leverage",
            ),
            "trades": (
                "symbol", "strategy", "side", "entry_time", "exit_time", "entry_price",
                "exit_price", "quantity", "gross_pnl", "fees", "slippage", "funding_pnl",
                "liquidation_pnl", "net_pnl", "return_on_margin_pct", "reason", "leverage",
            ),
            "equity": (
                "timestamp", "equity", "realized_equity", "gross_notional", "exposure", "positions",
            ),
        }
        for name, rows in (ledgers or {}).items():
            if not name.replace("_", "").replace("-", "").isalnum():
                raise ValueError("invalid ledger name")
            materialized = list(rows)
            kind = next((key for key in fallback_fields if name.endswith(key)), None)
            write_csv_create_once(
                result_dir / f"{name}.csv",
                materialized,
                tuple(materialized[0]) if materialized else fallback_fields.get(kind, ()),
            )
        write_json_create_once(
            result_dir / "result-manifest.json",
            {
                "experiment_id": experiment_id,
                "spec_hash": self.registered_spec(experiment_id).spec_hash,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "files": sorted(path.name for path in result_dir.iterdir()),
            },
        )
        return result_dir

    @property
    def state_path(self) -> Path:
        return self.artifact_root / "research-state.json"

    def update_state(self, state: Mapping[str, Any]) -> Path:
        required = {"run_id", "phase", "experiments_completed", "loop_complete"}
        missing = required.difference(state)
        if missing:
            raise ValueError(f"research state is missing: {', '.join(sorted(missing))}")
        if state["run_id"] != self.run_id:
            raise ValueError("research state run_id does not match store")
        return atomic_write_json(self.state_path, state)

    def load_state(self) -> dict[str, Any]:
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError) as exc:
            raise ArtifactIntegrityError("research-state.json is absent or malformed") from exc
        if payload.get("run_id") != self.run_id:
            raise ArtifactIntegrityError("research-state.json belongs to another run")
        return payload

    def seal_checksums(self) -> Path:
        checksum_path = self.run_dir / "checksums.sha256"
        files = sorted(
            path for path in self.run_dir.rglob("*")
            if path.is_file() and path != checksum_path
        )
        lines = [f"{sha256_file(path)}  {path.relative_to(self.run_dir).as_posix()}" for path in files]
        return write_bytes_create_once(checksum_path, ("\n".join(lines) + "\n").encode("utf-8"))

    def verify_checksums(self, require_seal: bool = True) -> dict[str, str]:
        checksum_path = self.run_dir / "checksums.sha256"
        if not checksum_path.exists():
            if require_seal:
                raise ArtifactIntegrityError("checksums.sha256 is missing")
            return {}
        expected: dict[str, str] = {}
        for line in checksum_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                digest, relative = line.split("  ", 1)
            except ValueError as exc:
                raise ArtifactIntegrityError("malformed checksum line") from exc
            if len(digest) != 64 or relative in expected:
                raise ArtifactIntegrityError("malformed or duplicate checksum entry")
            path = _safe_child(self.run_dir, relative)
            if not path.is_file():
                raise ArtifactIntegrityError(f"checksummed artifact is missing: {relative}")
            actual = sha256_file(path)
            if actual != digest:
                raise ArtifactIntegrityError(f"checksum mismatch: {relative}")
            expected[relative] = digest
        actual_files = {
            path.relative_to(self.run_dir).as_posix()
            for path in self.run_dir.rglob("*")
            if path.is_file() and path != checksum_path
        }
        unsealed = actual_files.difference(expected)
        if unsealed:
            raise ArtifactIntegrityError(f"unsealed artifacts: {', '.join(sorted(unsealed))}")
        return expected

    def verify_registrations(self) -> None:
        if not self.experiments_dir.exists():
            raise ArtifactIntegrityError("experiments directory is missing")
        for directory in sorted(path for path in self.experiments_dir.iterdir() if path.is_dir()):
            spec = self.registered_spec(directory.name)
            result_directory = directory / "result"
            result_manifest = result_directory / "result-manifest.json"
            if result_directory.exists() and not result_manifest.exists():
                raise ArtifactIntegrityError(f"result manifest is missing for {directory.name}")
            if result_manifest.exists():
                payload = json.loads(result_manifest.read_text(encoding="utf-8"))
                if payload.get("spec_hash") != spec.spec_hash:
                    raise ArtifactIntegrityError(f"result/spec hash mismatch for {directory.name}")
                listed = set(payload.get("files", ()))
                actual = {path.name for path in result_directory.iterdir() if path.name != "result-manifest.json"}
                if listed != actual:
                    raise ArtifactIntegrityError(f"result file manifest mismatch for {directory.name}")


def load_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))
