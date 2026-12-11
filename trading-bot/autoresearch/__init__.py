"""Causal, reproducible trading research primitives.

The package is deliberately separate from the live bot.  Research code never
imports ``bot.py`` and cannot submit exchange orders.
"""

from .model import (
    DatasetManifest,
    ExecutionScenario,
    ExperimentSpec,
    GateVerdict,
    SourceKind,
    SplitManifest,
    SplitName,
)

__all__ = [
    "DatasetManifest",
    "ExecutionScenario",
    "ExperimentSpec",
    "GateVerdict",
    "SourceKind",
    "SplitManifest",
    "SplitName",
]

__version__ = "1.0.0"
