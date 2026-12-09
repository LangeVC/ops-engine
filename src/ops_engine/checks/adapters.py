"""What is specific to one scanner: its command line and how to read it.

An adapter does two things, ``command`` and ``read``. It never runs a process,
never decides policy and never copies matched text into a finding.

``read`` accepts only the exit codes it knows, and only when they agree with
the report. Everything else raises ``ScanError``.

Flags and formats were read from upstream at Betterleaks 1.10.1 and
OSV-Scanner 2.7.1. Neither tool has been run against these adapters yet.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .report import Finding
from .subject import ScanCopy, ScanError


@dataclass(frozen=True)
class Invocation:
    """Trusted inputs of one run. Every path is outside the subject."""

    executable: Path
    config: Path
    data_dir: Path | None
    # An empty directory outside the scan copy, the working directory.
    workdir: Path
    target: Path


class Adapter(Protocol):
    # File names the tool would obey if it found them in the subject.
    control_files: frozenset[str]

    def command(self, run: Invocation) -> tuple[list[str], dict[str, str]]:
        """The argument vector and the extra environment."""

    def read(
        self, returncode: int, stdout: str, stderr: str, copy: ScanCopy
    ) -> list[Finding]:
        """The findings; an empty list means the tool looked and found nothing."""


def _json(stdout: str) -> object:
    try:
        return json.loads(stdout)
    except (ValueError, RecursionError) as exc:
        raise ScanError("tool output is not JSON") from exc


_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# zerolog console lines: an optional time, then the level.
_PROBLEM = re.compile(r"^\s*(?:\S+\s+)?(?:WRN|ERR|FTL|PNC)\b")
# The one warning of a complete run (findingSummaryAndExit in cmd/root.go).
_SUMMARY = re.compile(r"^\s*(?:\S+\s+)?WRN leaks found: \d+\s*$")


class Betterleaks:
    """Secrets in the files of the subject.

    Betterleaks skips an archive nested too deep, a broken archive or an
    unreadable file with a log line only, and still exits 0. So any warning or
    error it logs, other than its finding count, is an error here.
    """

    ARCHIVE_DEPTH = 8

    control_files = frozenset(
        {
            ".betterleaks.toml",
            ".gitleaks.toml",
            ".betterleaksignore",
            ".gitleaksignore",
        }
    )
    # Not the default 1: Betterleaks also exits 1 after a partial scan.
    FOUND = 3

    def command(self, run: Invocation) -> tuple[list[str], dict[str, str]]:
        ignore = run.workdir / "empty-ignore"
        ignore.touch()
        return [
            str(run.executable),
            "dir",
            "--config",
            str(run.config),
            "--gitleaks-ignore-path",
            str(ignore),
            "--ignore-gitleaks-allow",
            "--validation=false",
            "--redact=100",
            f"--max-archive-depth={self.ARCHIVE_DEPTH}",
            "--max-decode-depth=5",
            # The skip warnings read() looks for must be written.
            "--log-level=info",
            "--report-format=json",
            "--report-path=-",
            f"--exit-code={self.FOUND}",
            "--no-banner",
            "--no-color",
            str(run.target),
        ], {}

    def read(
        self, returncode: int, stdout: str, stderr: str, copy: ScanCopy
    ) -> list[Finding]:
        if returncode not in (0, self.FOUND):
            raise ScanError(f"betterleaks did not complete (exit {returncode})")
        for line in _ANSI.sub("", stderr).splitlines():
            if _PROBLEM.match(line) and not _SUMMARY.match(line):
                raise ScanError("betterleaks warned, content may be unscanned")
        report = _json(stdout)
        if not isinstance(report, list):
            raise ScanError("betterleaks report is not a list")
        findings = []
        for item in report:
            try:
                rule, path, line = item["RuleID"], item["File"], item["StartLine"]
            except (KeyError, TypeError) as exc:
                raise ScanError("betterleaks finding lacks a field") from exc
            if not (isinstance(rule, str) and rule and isinstance(path, str) and path):
                raise ScanError("betterleaks finding lacks a field")
            if type(line) is not int:
                raise ScanError("betterleaks finding lacks a field")
            findings.append(Finding(rule=rule, path=copy.original(path), line=line))
        if bool(findings) != (returncode == self.FOUND):
            raise ScanError("betterleaks exit code and report disagree")
        return findings


class OsvScanner:
    """Known vulnerable and known malicious dependencies, offline."""

    control_files = frozenset({"osv-scanner.toml"})

    def command(self, run: Invocation) -> tuple[list[str], dict[str, str]]:
        if run.data_dir is None:
            raise ScanError("osv-scanner needs a local database directory")
        return [
            str(run.executable),
            "scan",
            "source",
            f"--config={run.config}",
            "--format=json",
            "--offline",
            # Without it a .gitignore in the subject hides a lockfile.
            "--no-ignore",
            "--no-call-analysis=go",
            # Otherwise uncalled or unimportant results are printed with exit 0.
            "--all-vulns",
            "--recursive",
            str(run.target),
        ], {"OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY": str(run.data_dir)}

    def read(
        self, returncode: int, stdout: str, stderr: str, copy: ScanCopy
    ) -> list[Finding]:
        if returncode == 128:
            raise ScanError("osv-scanner found no packages, nothing was scanned")
        if returncode not in (0, 1):
            raise ScanError(f"osv-scanner did not complete (exit {returncode})")
        if "Error during extraction" in stderr:
            raise ScanError("osv-scanner could not read a package source")
        report = _json(stdout)
        try:
            findings = list(self._findings(report, copy))
        except (KeyError, TypeError, ValueError, AttributeError, IndexError) as exc:
            raise ScanError("osv-scanner report has an unknown shape") from exc
        if bool(findings) != (returncode == 1):
            raise ScanError("osv-scanner exit code and report disagree")
        return findings

    @staticmethod
    def _findings(report, copy: ScanCopy):
        results = report["results"]
        if not isinstance(results, list):
            raise TypeError("results")
        for result in results:
            path = copy.original(result["source"]["path"])
            for entry in result["packages"]:
                package = entry["package"]
                groups = entry.get("groups") or []
                if entry.get("vulnerabilities") and not groups:
                    raise KeyError("groups")
                for group in groups:
                    ids = group["ids"]
                    malicious = [i for i in ids if i.startswith("MAL-")]
                    score = group.get("max_severity")
                    yield Finding(
                        rule=(malicious or ids)[0],
                        path=path,
                        package=package["name"],
                        version=package.get("version"),
                        score=float(score) if score else None,
                    )


# A literal table on purpose: no entry points, no import by name, so nothing in
# a configuration or in a scanned tree can bring its own adapter.
ADAPTERS: dict[str, Adapter] = {
    "betterleaks": Betterleaks(),
    "osv-scanner": OsvScanner(),
}
