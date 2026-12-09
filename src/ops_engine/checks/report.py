"""The normalised scan report, schema version 1.

Compatibility rule: later changes within version 1 add optional fields only, so
a reader ignores fields it does not know. An unknown ``schema_version`` is
refused.
"""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

SCHEMA_VERSION = 1

Verdict = Literal["pass", "fail", "error"]


class ReportError(ValueError):
    """A document is not a readable scan report."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class ToolRef(_Model):
    name: str
    executable_sha256: str | None = None
    config_sha256: str | None = None


class SubjectRef(_Model):
    kind: Literal["commit", "file", "tree"]
    # A full commit SHA, "sha256:<hex>" or "tree-sha256:<hex>". Absent only on
    # an error report for a subject that could not be read.
    id: str | None = None


class Finding(_Model):
    """One hit. It never carries the matched text, so no secret travels."""

    rule: str
    path: str
    line: int | None = None
    package: str | None = None
    version: str | None = None
    score: float | None = None


class ScanReport(_Model):
    schema_version: int
    tool: ToolRef
    subject: SubjectRef
    verdict: Verdict
    reason: str | None = None
    findings: tuple[Finding, ...] = ()

    @model_validator(mode="after")
    def _verdict_matches_content(self) -> ScanReport:
        if self.verdict == "pass" and self.findings:
            raise ValueError("a passing report cannot carry findings")
        if self.verdict == "fail" and not self.findings:
            raise ValueError("a failing report needs a finding")
        if self.verdict == "error" and not self.reason:
            raise ValueError("an error report needs a reason")
        if self.verdict != "error" and not self.subject.id:
            raise ValueError("a verdict needs the identity of its subject")
        return self


def load_report(document: str | bytes) -> ScanReport:
    """Read a report written by ``ScanReport.model_dump_json``."""
    try:
        data = json.loads(document)
    except (ValueError, RecursionError) as exc:
        raise ReportError("report is not JSON") from exc
    if not isinstance(data, dict):
        raise ReportError("report is not a JSON object")
    version = data.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ReportError(f"unknown report schema version: {version!r}")
    try:
        return ScanReport.model_validate(data)
    except ValidationError as exc:
        raise ReportError(f"report does not match schema {SCHEMA_VERSION}") from exc
