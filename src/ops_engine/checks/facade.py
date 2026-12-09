"""``scan(subject, profile)``: the one entry point.

The profile is trusted input of the calling workflow. It must never be read
from the subject: a profile path inside the subject is refused.

``scan`` does not raise for a scan that goes wrong. It returns a report with
verdict ``error``, which no consumer may treat as ``pass``.
"""

from __future__ import annotations

import hashlib
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .adapters import ADAPTERS, Invocation
from .report import SCHEMA_VERSION, ScanReport, SubjectRef, ToolRef
from .subject import ScanError, Subject, materialise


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
        if tool["executable_sha256"] != profile.executable_sha256:
            raise ScanError("executable does not match the pinned digest")

        with tempfile.TemporaryDirectory(prefix="scan-") as temporary:
            base = Path(temporary).resolve()
            copy = materialise(subject, base / "subject", adapter.control_files)
            identity = copy.identity
            workdir = base / "work"
            workdir.mkdir()
            argv, extra = adapter.command(
                Invocation(executable, config, data_dir, workdir, copy.root)
            )
            env = {
                "PATH": "/usr/bin:/bin",
                "HOME": str(workdir),
                "TMPDIR": str(workdir),
                **extra,
            }
            done = runner(argv, env, workdir, timeout)
            findings = adapter.read(
                done.returncode,
                done.stdout.decode("utf-8"),
                done.stderr.decode("utf-8", errors="replace"),
                copy,
            )
        return report("fail" if findings else "pass", findings=findings)
    except ScanError as exc:
        return report("error", str(exc))
    except subprocess.TimeoutExpired:
        return report("error", "tool timed out")
    except Exception as exc:  # noqa: BLE001 - a verdict must exist, whatever broke
        # Only the type: a message could quote the content that was scanned.
        return report("error", f"scan failed ({type(exc).__name__})")
