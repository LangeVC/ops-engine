"""``scan(subject, profile)``: the one entry point.

The profile is trusted input of the calling workflow. It must never be read
from the subject: a profile path inside the subject is refused.

``scan`` does not raise for a scan that goes wrong. It returns a report with
verdict ``error``, which no consumer may treat as ``pass``.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .adapters import ADAPTERS, Invocation
from .report import SCHEMA_VERSION, ScanReport, SubjectRef, ToolRef
from .subject import ScanCopy, ScanError, Subject, materialise


@dataclass(frozen=True)
class Profile:
    """Which tool judges a subject, and everything that steers it."""

    tool: str
    executable: Path
    # The pin: another binary at the same path is refused.
    executable_sha256: str
    config: Path
    data_dir: Path | None = None
    timeout_seconds: int = 600
    # Optional: pin the config as well. It is always recorded in the report.
    config_sha256: str | None = None


@dataclass(frozen=True)
class ToolRun:
    returncode: int
    stdout: bytes
    stderr: bytes


Runner = Callable[[list[str], dict[str, str], Path, int], ToolRun]


def run_process(
    argv: list[str], env: dict[str, str], cwd: Path, timeout: int
) -> ToolRun:
    """Run a tool with exactly ``env``: nothing is inherited, no shell."""
    done = subprocess.run(
        argv,
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    return ToolRun(done.returncode, done.stdout, done.stderr)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _trusted(path: Path, subject: Subject, label: str) -> Path:
    if not Path(path).is_absolute():
        raise ScanError(f"profile {label} must be an absolute path")
    resolved = Path(path).resolve()
    if resolved.is_relative_to(subject.path.resolve()):
        raise ScanError(f"profile {label} lies inside the subject")
    if not resolved.exists():
        raise ScanError(f"profile {label} does not exist")
    return resolved


_SHA256 = re.compile(r"[0-9a-f]{64}")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# An error-level line of any tool: zerolog console (ERR, FTL, PNC), logfmt and JSON
# lines (TruffleHog logs errors as JSON lines and still exits 0, SR-015 M12).
_ERROR_LINE = re.compile(
    r"^\s*(?:\S+\s+)?(?:ERR|ERROR|FTL|FATAL|PNC|PANIC)\b"
    r"|(?i:\blevel=(?:error|fatal|panic)\b)"
    r'|(?i:"level"\s*:\s*"(?:error|fatal|panic)")'
)


def _pin(value, label: str) -> str:
    text = value.lower() if isinstance(value, str) else ""
    if not _SHA256.fullmatch(text):
        raise ScanError(f"profile {label} pin is not a sha256 digest")
    return text


@dataclass(frozen=True)
class _Pins:
    executable: Path
    executable_sha256: str
    config: Path
    config_sha256: str | None

    def verify(self) -> None:
        if _digest(self.executable) != self.executable_sha256:
            raise ScanError("executable does not match the pinned digest")
        if self.config_sha256 and _digest(self.config) != self.config_sha256:
            raise ScanError("config does not match the pinned digest")


def _exit_contract(adapter) -> None:
    code = getattr(adapter, "findings_exit", None)
    proof = getattr(adapter, "exit_proof", None)
    if type(code) is not int or code <= 0:
        raise ScanError("adapter does not declare the exit code of a finding")
    if not isinstance(proof, str) or not proof.strip():
        raise ScanError("adapter does not show where its exit codes were measured")


# The whole environment of a tool. An adapter adds its own variables on top and
# may replace none of these.
BASE_ENV = ("PATH", "HOME", "TMPDIR")
_ENV = "/usr/bin/env"


def _tool_environment(adapter, workdir: Path, extra: dict[str, str]) -> dict[str, str]:
    clash = sorted(set(extra) & set(BASE_ENV))
    if clash:
        raise ScanError(f"adapter may not set {clash[0]}")
    if adapter.agentic:
        for key in extra:
            if key.upper().startswith("DOCKER") or key.upper() == "CONTAINER_HOST":
                raise ScanError("an agentic tool gets no container socket variable")
            if key not in adapter.env_allowlist:
                raise ScanError(f"{key} is not in the allowlist of the tool")
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(workdir),
        "TMPDIR": str(workdir),
        **extra,
    }


def _execute(
    adapter,
    runner: Runner,
    invocation: Invocation,
    timeout: int,
    pins: _Pins,
) -> tuple[ToolRun, str, str]:
    """One tool process: argv and environment are decided here, not by the adapter.

    An agentic tool is started through ``env -i`` with exactly the allowlisted
    variables, so a runner that hands over its own environment still cannot
    leak it (a Docker socket variable, tokens) into a tool that acts on its own.
    """
    pins.verify()  # the binary may have changed since the last run
    argv, extra = adapter.command(invocation)
    # A tool may read a target that is not a path as a package name (GuardDog).
    if not invocation.target.is_dir():
        raise ScanError("target does not exist")
    if str(invocation.target) not in argv:
        raise ScanError("target is not on the command line")
    env = _tool_environment(adapter, invocation.workdir, extra)
    if adapter.agentic:
        # env reads a leading NAME=value as an assignment, also inside a path:
        # ``env -i A=b /x/eq=dir/tool echo y`` runs ``echo y``.
        if "=" in argv[0]:
            raise ScanError("an agentic tool path may not contain '='")
        argv = [_ENV, "-i", *(f"{k}={v}" for k, v in env.items()), *argv]
    done = runner(argv, env, invocation.workdir, timeout)
    stderr = done.stderr.decode("utf-8", errors="replace")
    for line in _ANSI.sub("", stderr).splitlines():
        if _ERROR_LINE.search(line):
            raise ScanError("tool logged an error")
    return done, done.stdout.decode("utf-8"), stderr


def _judge(adapter, done: ToolRun, out: str, err: str, copy: ScanCopy):
    """The adapter reads; the facade then holds it to its declared exit code."""
    findings = adapter.read(done.returncode, out, err, copy)
    if done.returncode not in (0, adapter.findings_exit):
        raise ScanError(f"tool did not complete (exit {done.returncode})")
    if bool(findings) != (done.returncode == adapter.findings_exit):
        raise ScanError("exit code and report disagree")
    return findings


def _prove_canary(adapter, runner, executable, config, data_dir, base, timeout, pins):
    """The tool must find a known secret with this config before it judges a
    subject. A tool that cannot has no rules, and its ``pass`` means nothing."""
    if not adapter.canary_files:
        return
    root = base / "canary"
    root.mkdir()
    for name, text in adapter.canary_files.items():
        (root / name).write_text(text, encoding="utf-8")
    workdir = base / "canary-work"
    workdir.mkdir()
    done, out, err = _execute(
        adapter,
        runner,
        Invocation(executable, config, data_dir, workdir, root),
        timeout,
        pins,
    )
    findings = _judge(
        adapter, done, out, err, ScanCopy(root=root, identity="canary", renamed={})
    )
    if not adapter.canary_found(findings):
        raise ScanError("canary not detected, the tool would pass what it cannot see")


def scan(
    subject: Subject, profile: Profile, *, runner: Runner = run_process
) -> ScanReport:
    # Nothing here may raise: an error report must be possible for any profile.
    name = getattr(profile, "tool", None)
    tool = {"name": name if isinstance(name, str) else "unknown"}
    identity = subject.expected if isinstance(subject.expected, str) else None

    def report(verdict, reason=None, findings=()) -> ScanReport:
        return ScanReport(
            schema_version=SCHEMA_VERSION,
            tool=ToolRef(**tool),
            subject=SubjectRef(kind=subject.kind, id=identity),
            verdict=verdict,
            reason=reason,
            findings=tuple(findings),
        )

    try:
        adapter = ADAPTERS.get(name) if isinstance(name, str) else None
        if adapter is None:
            raise ScanError("unknown tool")
        _exit_contract(adapter)
        timeout = profile.timeout_seconds
        if type(timeout) is not int or timeout <= 0:
            raise ScanError("profile timeout_seconds must be a positive integer")
        executable = _trusted(profile.executable, subject, "executable")
        config = _trusted(profile.config, subject, "config")
        data_dir = profile.data_dir
        if data_dir is not None:
            data_dir = _trusted(data_dir, subject, "data_dir")
        tool["executable_sha256"] = _digest(executable)
        tool["config_sha256"] = _digest(config)
        pin = _pin(profile.executable_sha256, "executable")
        config_pin = profile.config_sha256
        if config_pin is not None:
            config_pin = _pin(config_pin, "config")
        pins = _Pins(executable, pin, config, config_pin)
        pins.verify()
        adapter.validate_config(config)

        with tempfile.TemporaryDirectory(prefix="scan-") as temporary:
            base = Path(temporary).resolve()
            copy = materialise(subject, base / "subject", adapter.control_files)
            identity = copy.identity
            _prove_canary(
                adapter, runner, executable, config, data_dir, base, timeout, pins
            )
            workdir = base / "work"
            workdir.mkdir()
            done, out, err = _execute(
                adapter,
                runner,
                Invocation(executable, config, data_dir, workdir, copy.root),
                timeout,
                pins,
            )
            findings = _judge(adapter, done, out, err, copy)
        findings = sorted(findings, key=lambda finding: finding.sort_key())
        return report("fail" if findings else "pass", findings=findings)
    except ScanError as exc:
        return report("error", str(exc))
    except subprocess.TimeoutExpired:
        return report("error", "tool timed out")
    except Exception as exc:  # noqa: BLE001 - a verdict must exist, whatever broke
        # Only the type: a message could quote the content that was scanned.
        return report("error", f"scan failed ({type(exc).__name__})")
