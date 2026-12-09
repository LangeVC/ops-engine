"""Scanner adapter facade (SR-016): one report and verdict for any scanner.

This package is the *producer* side of a check. It runs in a check workflow,
not in the engine: no module outside ``ops_engine.checks`` imports it, and it
is not part of the promised public surface (CONTRACT.md, "Unpromised names").
"""

from .facade import Profile, ToolRun, run_process, scan
from .report import (
    SCHEMA_VERSION,
    Finding,
    ReportError,
    ScanReport,
    SubjectRef,
    ToolRef,
    load_report,
)
from .subject import Subject

__all__ = [
    "SCHEMA_VERSION",
    "Finding",
    "Profile",
    "ReportError",
    "ScanReport",
    "Subject",
    "SubjectRef",
    "ToolRef",
    "ToolRun",
    "load_report",
    "run_process",
    "scan",
]
