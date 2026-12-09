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
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Protocol

from .report import Finding
from .subject import ScanCopy, ScanError

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - the package supports 3.10
    try:
        import tomli as tomllib
    except ImportError:
        tomllib = None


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
    # Files of a known secret the tool must find with this config, before it is
    # trusted with the subject. Empty: the tool has no canary.
    canary_files: dict[str, str]
    # An agentic tool runs under ``env -i`` and may add only these variables.
    agentic: bool
    env_allowlist: frozenset[str]
    # The exit code the tool is forced to return when it found something (a flag
    # if it needs one), and where that was measured. Exit 0 then always means "no
    # findings". The facade refuses an adapter without both: TruffleHog, Grype,
    # yara and GuardDog exit 0 with findings unless forced (SR-015 M12).
    findings_exit: int
    exit_proof: str

    def validate_config(self, config: Path) -> None:
        """Raise ``ScanError`` for a config that would make the tool blind."""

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


# What a Betterleaks profile config may hold (an allowlist of keys, SR-016b): the
# defaults and rules of our own. Everything else can take a finding away again
# while the canary still passes: prefilter, filter, global allowlists, a rule that
# redefines a default id (regex, path, entropy), rule allowlists, disabledRules.
_RULE_KEYS = {"id", "description", "regex", "keywords"}


def _allowed_config(parsed: dict) -> None:
    def refuse(where: str, key: str):
        raise ScanError(f"betterleaks config may not contain {key}{where}")

    for key in parsed:
        if key not in ("extend", "rules"):
            refuse("", key)
    for key in parsed["extend"]:
        if key != "useDefault":
            refuse(" in [extend]", key)
    rules = parsed.get("rules", [])
    if not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
        raise ScanError("betterleaks config rules must be a list of tables")
    for number, rule in enumerate(rules):
        where = f" in rule {number}"
        rule_id = rule.get("id")
        if not isinstance(rule_id, str) or not rule_id.startswith("custom-"):
            raise ScanError(
                f"betterleaks rule {number} needs an id that starts with custom-, "
                f"not a default rule id ({rule_id!r})"[:200]
            )
        for key in rule:
            if key not in _RULE_KEYS:
                refuse(where, key)
        if not isinstance(rule.get("regex", ""), str):
            raise ScanError(f"betterleaks rule {number}: regex is not a string")
        if not isinstance(rule.get("description", ""), str):
            raise ScanError(f"betterleaks rule {number}: description is not a string")
        keywords = rule.get("keywords", [])
        if not isinstance(keywords, list) or not all(
            isinstance(k, str) for k in keywords
        ):
            raise ScanError(
                f"betterleaks rule {number}: keywords is not a list of strings"
            )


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
    agentic = False
    env_allowlist: frozenset[str] = frozenset()
    findings_exit = FOUND
    exit_proof = (
        "SR-015 adapter runs: --exit-code=3 gave 3 with findings (bl-allow-defaultcfg) "
        "and 0 without (bl-skip-ok)"
    )

    # SR-015 M1: a config without ``[extend] useDefault = true`` has zero rules,
    # and a scan with it passes. The canary is a GitHub token shape that
    # a default rule (github-pat) must find, in a file of its own. The token is
    # split so no scanner reading this source reports it.
    CANARY_RULE = "github-pat"
    CANARY_FILE = "canary.txt"
    canary_files: ClassVar[dict[str, str]] = {
        CANARY_FILE: "token = " + "ghp_rxHnieadJQFHBf48" + "xJdSRtlYyQ8xl19eryC3" + "\n"
    }

    def validate_config(self, config: Path) -> None:
        refusal = "betterleaks config must contain [extend] useDefault = true"
        if tomllib is None:
            raise ScanError(f"{refusal} (cannot be checked before Python 3.11)")
        try:
            parsed = tomllib.loads(config.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:  # TOMLDecodeError, bad UTF-8
            raise ScanError(f"{refusal} (config is unreadable)") from exc
        extend = parsed.get("extend")
        if not isinstance(extend, dict) or extend.get("useDefault") is not True:
            raise ScanError(refusal)
        _allowed_config(parsed)

    def canary_found(self, findings: list[Finding]) -> bool:
        return any(
            f.rule == self.CANARY_RULE and f.path == self.CANARY_FILE for f in findings
        )

    def command(self, run: Invocation) -> tuple[list[str], dict[str, str]]:
        # No --gitleaks-ignore-path: measured in SR-015 (M2), the tool still
        # loads .gitleaksignore and .betterleaksignore from the target. The
        # real control is the rename of control_files in the scan copy.
        return [
            str(run.executable),
            "dir",
            "--config",
            str(run.config),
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
            column = item.get("StartColumn")
            if column is not None and type(column) is not int:
                raise ScanError("betterleaks finding lacks a field")
            findings.append(
                Finding(rule=rule, path=copy.original(path), line=line, column=column)
            )
        if bool(findings) != (returncode == self.FOUND):
            raise ScanError("betterleaks exit code and report disagree")
        return findings


class OsvScanner:
    """Known vulnerable and known malicious dependencies, offline.

    A subject without a supported manifest is an ``error`` (exit 128), never a
    ``pass``: the tool looked at nothing. So this check is required only where
    manifests exist; a workflow decides that from the repository, not the
    adapter, and must not make the check required where there are none (SR-015 M7).
    """

    control_files = frozenset({"osv-scanner.toml"})
    canary_files: ClassVar[dict[str, str]] = {}
    agentic = False
    env_allowlist: frozenset[str] = frozenset()
    findings_exit = 1
    exit_proof = (
        "SR-015 adapter runs with --all-vulns: exit 1 with findings (osv-deps), "
        "0 for none, 128 for no packages"
    )

    def validate_config(self, config: Path) -> None:
        return None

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
