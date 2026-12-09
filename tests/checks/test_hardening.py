"""SR-016b part A: facade hardening after the real-tool tests of SR-015.

M1  a Betterleaks config without the default rules scans nothing and passes.
M2  ``--gitleaks-ignore-path`` does nothing, the copy rename is the control.
    The tool environment is a facade rule, not a habit of one adapter.

No scanner is run. Tool output is the recorded real output in ``samples/``,
processes are stubs that dump what they were given.
"""

import hashlib
import json
import os
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import ClassVar

import pytest

from ops_engine.checks import ToolRun, scan
from ops_engine.checks import adapters as adapters_module
from ops_engine.checks.adapters import ADAPTERS

from .test_contract import (
    SAMPLES,
    TOOLS,
    Recorded,
    _profile,
    _sample,
    _tree,
)

BETTERLEAKS = TOOLS[0]
CANARY_SAMPLE = SAMPLES / "betterleaks" / "canary.json"


@dataclass
class Watching:
    """Records every call, tells the canary run from the scan, answers both."""

    scan_stdout: str = "[]"
    scan_code: int = 0
    canary_stdout: str | None = None
    canary_code: int = 3
    canary: list = field(default_factory=list)
    scans: list = field(default_factory=list)
    order: list = field(default_factory=list)

    def __call__(self, argv, env, cwd, timeout):
        target = Path(argv[-1])
        entry = {
            "argv": argv,
            "env": env,
            "cwd": cwd,
            "workdir_listing": sorted(p.name for p in Path(cwd).iterdir()),
            "files": {
                p.relative_to(target).as_posix(): p.read_text("utf-8", "replace")
                for p in target.rglob("*")
                if p.is_file()
            },
        }
        if target.name == "canary":
            self.order.append("canary")
            self.canary.append(entry)
            text = self.canary_stdout
            if text is None:
                text = CANARY_SAMPLE.read_text("utf-8")
            return ToolRun(
                self.canary_code, text.replace("@ROOT@", str(target)).encode(), b""
            )
        self.order.append("scan")
        self.scans.append(entry)
        stdout = self.scan_stdout.replace("@ROOT@", str(target))
        return ToolRun(self.scan_code, stdout.encode(), b"")


def _run(tmp_path, runner, config=None, name="betterleaks", subject=None):
    profile = _profile(tmp_path, name)
    if isinstance(config, bytes):
        profile.config.write_bytes(config)
    elif config is not None:
        profile.config.write_text(config, encoding="utf-8")
    profile = replace(
        profile,
        config_sha256=hashlib.sha256(profile.config.read_bytes()).hexdigest(),
    )
    from ops_engine.checks import Subject

    return scan(subject or Subject.tree(_tree(tmp_path)), profile, runner=runner)


# --- 1. Betterleaks: defaults and canary (M1) ---------------------------------


@pytest.mark.parametrize(
    "config",
    [
        "# trusted\n",
        "",
        "[extend]\nuseDefault = false\n",
        '[extend]\nuseDefault = "true"\n',
        '[extend]\npath = "other.toml"\n',
        "# [extend]\n# useDefault = true\n",
        '[[rules]]\nid = "x"\nregex = "x"\n',
        "[extend\nuseDefault = true\n",
        b"\xff\xfe",
    ],
    ids=[
        "comment-only",
        "empty",
        "default-off",
        "string-not-bool",
        "extends-a-path-only",
        "commented-out",
        "own-rules-only",
        "not-toml",
        "not-text",
    ],
)
def test_config_without_the_default_rules_is_refused_and_nothing_runs(tmp_path, config):
    runner = Watching()
    report = _run(tmp_path, runner, config)
    assert report.verdict == "error"
    assert runner.order == [], "no process may start on a refused config"
    assert report.reason and "useDefault" in report.reason


def test_config_that_extends_the_defaults_is_accepted(tmp_path):
    config = (
        '[extend]\nuseDefault = true\n\n[[rules]]\nid = "custom-own"\nregex = "o"\n'
    )
    report = _run(tmp_path, Watching(), config)
    assert report.verdict == "pass", report.reason


def test_the_canary_runs_before_every_scan_on_its_own_tree(tmp_path):
    runner = Watching()
    report = _run(tmp_path, runner)
    assert report.verdict == "pass", report.reason
    assert runner.order == ["canary", "scan"]
    canary, scanned = runner.canary[0], runner.scans[0]
    assert canary["argv"][:2] == scanned["argv"][:2]
    assert "--config" in canary["argv"]
    assert (
        canary["argv"][canary["argv"].index("--config") + 1]
        == (scanned["argv"][scanned["argv"].index("--config") + 1])
    ), "the canary must be judged by the config that judges the subject"
    assert canary["argv"][-1] != scanned["argv"][-1]
    # Only the built-in token, never anything of the subject.
    assert list(canary["files"]) == ["canary.txt"]
    assert "ghp_" in canary["files"]["canary.txt"]
    assert "x = 1" not in canary["files"]["canary.txt"]
    assert not Path(canary["argv"][-1]).exists(), "thrown away with the rest"


def test_the_canary_runs_again_for_the_next_scan(tmp_path):
    runner = Watching()
    _run(tmp_path, runner)
    other = tmp_path / "second"
    other.mkdir()
    _run(other, runner)
    assert runner.order == ["canary", "scan", "canary", "scan"]


@pytest.mark.parametrize(
    "canary_stdout,canary_code",
    [
        ("[]", 0),
        ("[]", 3),
        ('[{"RuleID":"generic-api-key","StartLine":1,"File":"@ROOT@/canary.txt"}]', 3),
        ('[{"RuleID":"github-pat","StartLine":1,"File":"@ROOT@/other.txt"}]', 3),
        ("not json", 0),
        (CANARY_SAMPLE.read_text("utf-8"), 0),
        (CANARY_SAMPLE.read_text("utf-8"), 1),
    ],
    ids=[
        "no-hit",
        "no-hit-exit-says-found",
        "other-rule",
        "other-file",
        "garbage",
        "hit-but-exit-0",
        "hit-but-exit-1",
    ],
)
def test_a_missing_canary_hit_is_an_error_and_the_scan_never_runs(
    tmp_path, canary_stdout, canary_code
):
    runner = Watching(canary_stdout=canary_stdout, canary_code=canary_code)
    report = _run(tmp_path, runner)
    assert report.verdict == "error"
    assert runner.scans == []
    assert report.findings == ()


def test_a_clean_report_cannot_come_from_a_tool_that_missed_the_canary(tmp_path):
    # The M1 case: rules gone, so the scan is clean and exits 0.
    runner = Watching(canary_stdout="[]", canary_code=0, scan_stdout="[]")
    report = _run(tmp_path, runner)
    assert report.verdict != "pass"
    assert "canary" in (report.reason or "")


def test_canary_error_names_no_secret(tmp_path):
    report = _run(tmp_path, Watching(canary_stdout="[]", canary_code=0))
    assert "ghp_" not in report.model_dump_json()


def test_findings_still_fail_when_the_canary_is_found(tmp_path):
    runner = Watching(scan_stdout=_sample(BETTERLEAKS, "findings"), scan_code=3)
    report = _run(tmp_path, runner)
    assert report.verdict == "fail", report.reason


def test_osv_scanner_has_no_canary(tmp_path):
    runner = Recorded('{"results": []}')
    report = _run(tmp_path, runner, name="osv-scanner")
    assert report.verdict == "pass", report.reason
    assert runner.calls == 1


# --- 2. The environment is a facade rule --------------------------------------

IGNORED = {"PWD", "OLDPWD", "SHLVL", "_"}

DUMP = """#!/bin/sh
env | sort
echo "---LISTING"
ls -A "$TMPDIR"
echo "---CWD"
pwd -P
"""


class Dump:
    """A stand-in tool that reports what it was given."""

    agentic = False
    findings_exit = 7
    exit_proof = "a stand-in"
    control_files = frozenset()
    canary_files: ClassVar[dict] = {}
    env_allowlist = frozenset()

    def __init__(self, extra=None):
        self.extra = extra or {}
        self.output = None

    def validate_config(self, config):
        pass

    def command(self, run):
        return [str(run.executable), str(run.target)], dict(self.extra)

    def read(self, returncode, stdout, stderr, copy):
        self.output = stdout
        return []

    def seen(self):
        head, _, rest = self.output.partition("---LISTING\n")
        listing, _, cwd = rest.partition("---CWD\n")
        env = dict(line.split("=", 1) for line in head.splitlines() if "=" in line)
        return (
            {k: v for k, v in env.items() if k not in IGNORED},
            [name for name in listing.splitlines() if name],
            cwd.strip(),
        )


@pytest.fixture
def dirty_environment(monkeypatch):
    for key, value in {
        "BETTERLEAKS_CONFIG_TOML": "x",
        "GITHUB_TOKEN": "t",
        "AWS_SECRET_ACCESS_KEY": "t",
        "DOCKER_HOST": "unix:///var/run/docker.sock",
        "LD_PRELOAD": "/nowhere",
        "XDG_CONFIG_HOME": "/nowhere",
        "GIT_CONFIG_GLOBAL": "/nowhere",
    }.items():
        monkeypatch.setenv(key, value)


def _stub_scan(tmp_path, adapter, runner=None):
    ADAPTERS["dump"] = adapter
    try:
        profile = _profile(tmp_path, "dump", DUMP)
        from ops_engine.checks import Subject

        kwargs = {"runner": runner} if runner else {}
        return scan(Subject.tree(_tree(tmp_path)), profile, **kwargs)
    finally:
        del ADAPTERS["dump"]


def test_a_tool_sees_nothing_but_path_home_and_tmpdir(tmp_path, dirty_environment):
    adapter = Dump()
    report = _stub_scan(tmp_path, adapter)
    assert report.verdict == "pass", report.reason
    env, _, _ = adapter.seen()
    assert set(env) == {"PATH", "HOME", "TMPDIR"}, env
    assert env["PATH"] == "/usr/bin:/bin"


def test_home_and_tmpdir_are_one_empty_work_directory_outside_the_copy(
    tmp_path, dirty_environment
):
    adapter = Dump()
    _stub_scan(tmp_path, adapter)
    env, listing, cwd = adapter.seen()
    assert env["HOME"] == env["TMPDIR"]
    assert Path(cwd) == Path(env["TMPDIR"]).resolve()
    assert listing == [], "the work directory is empty when the tool starts"
    assert not Path(env["TMPDIR"]).exists(), "and thrown away afterwards"


def test_betterleaks_starts_in_an_empty_work_directory_every_time(tmp_path):
    runner = Watching()
    _run(tmp_path, runner)
    assert runner.canary[0]["workdir_listing"] == []
    assert runner.scans[0]["workdir_listing"] == []
    assert runner.canary[0]["cwd"] != runner.scans[0]["cwd"]


def test_tool_environment_is_the_same_set_for_the_canary_and_the_scan(tmp_path):
    runner = Watching()
    _run(tmp_path, runner)
    for run in (runner.canary[0], runner.scans[0]):
        assert set(run["env"]) == {"PATH", "HOME", "TMPDIR"}
        assert run["env"]["HOME"] == run["env"]["TMPDIR"] == str(run["cwd"])


@pytest.mark.parametrize("key", ["PATH", "HOME", "TMPDIR"])
def test_an_adapter_cannot_replace_the_base_environment(tmp_path, key):
    adapter = Dump({key: "/elsewhere"})
    ran = []

    def runner(argv, env, cwd, timeout):
        ran.append(env)
        return ToolRun(0, b"", b"")

    report = _stub_scan(tmp_path, adapter, runner)
    assert report.verdict == "error" and ran == []


def test_an_adapter_may_add_its_own_variable(tmp_path):
    adapter = Dump({"OSV_X": "1"})
    _stub_scan(tmp_path, adapter)
    env, _, _ = adapter.seen()
    assert env["OSV_X"] == "1" and set(env) == {"PATH", "HOME", "TMPDIR", "OSV_X"}


# --- agentic tools: env -i with an allowlist ----------------------------------


class Agentic(Dump):
    agentic = True
    env_allowlist = frozenset({"STUB_MODEL"})


def leaky_runner(argv, env, cwd, timeout):
    """A runner that, unlike run_process, hands the whole inherited environment
    to the process. ``env -i`` must make that harmless for agentic tools."""
    import subprocess

    done = subprocess.run(
        argv,
        env={**os.environ, **env},
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    return ToolRun(done.returncode, done.stdout, done.stderr)


def test_an_agentic_tool_runs_under_env_dash_i_with_its_allowlist(
    tmp_path, dirty_environment
):
    adapter = Agentic({"STUB_MODEL": "m1"})
    report = _stub_scan(tmp_path, adapter, leaky_runner)
    assert report.verdict == "pass", report.reason
    env, listing, _ = adapter.seen()
    assert env == {
        "PATH": "/usr/bin:/bin",
        "HOME": env["TMPDIR"],
        "TMPDIR": env["TMPDIR"],
        "STUB_MODEL": "m1",
    }
    assert listing == []


def test_an_agentic_tool_never_inherits_the_docker_socket(tmp_path, dirty_environment):
    adapter = Agentic()
    _stub_scan(tmp_path, adapter, leaky_runner)
    env, _, _ = adapter.seen()
    assert not [k for k in env if k.startswith("DOCKER")]
    assert "GITHUB_TOKEN" not in env and "LD_PRELOAD" not in env


def test_the_command_line_of_an_agentic_tool_is_env_dash_i(tmp_path):
    seen = []

    def runner(argv, env, cwd, timeout):
        seen.append(argv)
        return ToolRun(0, b"", b"")

    _stub_scan(tmp_path, Agentic({"STUB_MODEL": "m1"}), runner)
    argv = seen[0]
    assert argv[:2] == ["/usr/bin/env", "-i"]
    assert "STUB_MODEL=m1" in argv and "PATH=/usr/bin:/bin" in argv


def test_a_plain_tool_is_not_wrapped(tmp_path):
    seen = []

    def runner(argv, env, cwd, timeout):
        seen.append(argv)
        return ToolRun(0, b"", b"")

    _stub_scan(tmp_path, Dump(), runner)
    assert seen[0][0] != "/usr/bin/env"


@pytest.mark.parametrize(
    "extra",
    [
        {"NOT_ALLOWED": "1"},
        {"DOCKER_HOST": "unix:///var/run/docker.sock"},
        {"STUB_MODEL": "m", "DOCKER_CONFIG": "/x"},
    ],
    ids=["outside-the-allowlist", "docker-host", "docker-config"],
)
def test_an_agentic_tool_cannot_be_given_other_variables(tmp_path, extra):
    ran = []

    def runner(argv, env, cwd, timeout):
        ran.append(argv)
        return ToolRun(0, b"", b"")

    report = _stub_scan(tmp_path, Agentic(extra), runner)
    assert report.verdict == "error" and ran == []


def test_a_docker_variable_is_refused_even_if_the_adapter_allowlists_it(tmp_path):
    class Wrong(Agentic):
        env_allowlist = frozenset({"DOCKER_HOST"})

    ran = []

    def runner(argv, env, cwd, timeout):
        ran.append(argv)
        return ToolRun(0, b"", b"")

    report = _stub_scan(tmp_path, Wrong({"DOCKER_HOST": "unix:///x"}), runner)
    assert report.verdict == "error" and ran == []


def test_no_registered_adapter_is_agentic_yet():
    assert not [n for n, a in ADAPTERS.items() if getattr(a, "agentic", False)]
    assert adapters_module.ADAPTERS is ADAPTERS


# --- 3. The copy rename is the ignore-file control (M2) -----------------------

TOKEN_LINE = "token = ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8\n"

# Real formats, as in SR-015 samples/suppress/ignorefile and bl-gltoml.
IGNORE_FILES = {
    ".gitleaksignore": "/some/scan/subject/d.txt:github-pat:1\nd.txt:github-pat:1\n",
    ".betterleaksignore": "d.txt:github-pat:1\n",
    ".gitleaks.toml": (
        "[extend]\nuseDefault = true\n[allowlist]\npaths = ['''d\\.txt''']\n"
    ),
    ".betterleaks.toml": (
        "[extend]\nuseDefault = true\n[allowlist]\npaths = ['''d\\.txt''']\n"
    ),
}


def test_in_tree_ignore_files_are_scanned_not_obeyed(tmp_path):
    files = {"d.txt": TOKEN_LINE, **IGNORE_FILES}
    runner = Watching(
        scan_stdout=json.dumps(
            [{"RuleID": "github-pat", "StartLine": 1, "File": "@ROOT@/d.txt"}]
        ),
        scan_code=3,
    )

    def answer(argv, env, cwd, timeout):
        done = runner(argv, env, cwd, timeout)
        if Path(argv[-1]).name != "canary":
            return ToolRun(
                done.returncode,
                done.stdout.replace(b"@ROOT@", argv[-1].encode()),
                done.stderr,
            )
        return done

    from ops_engine.checks import Subject

    report = _run(tmp_path, answer, subject=Subject.tree(_tree(tmp_path, files)))
    assert report.verdict == "fail", report.reason
    seen = runner.scans[0]["files"]
    assert not [n for n in seen if n in IGNORE_FILES], sorted(seen)
    for name, text in IGNORE_FILES.items():
        assert seen[name + ".as-content"] == text
    assert [f.path for f in report.findings] == ["d.txt"]


def _obeying_betterleaks(tmp_path):
    """A stand-in that behaves like the measured tool: it loads an ignore file
    from the scan target (not from --gitleaks-ignore-path) and a finding it
    lists disappears."""
    script = tmp_path / "obey.py"
    script.write_text(
        f"""#!{sys.executable}
import json, sys
from pathlib import Path
target = Path(sys.argv[-1])
ignored = set()
for name in (".gitleaksignore", ".betterleaksignore"):
    if (target / name).is_file():
        ignored |= set((target / name).read_text().split())
hits = []
for path in sorted(target.rglob("*")):
    if path.is_file() and "ghp_" in path.read_text(errors="replace"):
        rel = path.relative_to(target).as_posix()
        if f"{{rel}}:github-pat:1" not in ignored and f"{{path}}:github-pat:1" not in ignored:
            hits.append({{"RuleID": "github-pat", "StartLine": 1, "File": str(path)}})
print(json.dumps(hits))
sys.exit(3 if hits else 0)
""",
        encoding="utf-8",
    )
    return script


def test_a_tool_that_obeys_ignore_files_is_still_told_nothing_by_the_subject(
    tmp_path,
):
    import hashlib

    from ops_engine.checks import Subject

    exe = _obeying_betterleaks(tmp_path)
    exe.chmod(0o755)
    profile = _profile(tmp_path, "betterleaks")
    profile = type(profile)(
        tool="betterleaks",
        executable=exe,
        executable_sha256=hashlib.sha256(exe.read_bytes()).hexdigest(),
        config=profile.config,
        config_sha256=profile.config_sha256,
    )
    files = {"d.txt": TOKEN_LINE, **IGNORE_FILES}
    root = _tree(tmp_path, files)
    report = scan(Subject.tree(root), profile)
    assert report.verdict == "fail", report.reason
    assert [(f.rule, f.path) for f in report.findings] == [("github-pat", "d.txt")]
    # Control: the same tree, ignore files not renamed, would have passed.
    plain = tmp_path / "plain"
    plain.mkdir()
    for name, text in files.items():
        (plain / name).write_text(text, encoding="utf-8")
    (plain / ".gitleaksignore").write_text(f"{plain / 'd.txt'}:github-pat:1\n")
    import subprocess

    done = subprocess.run([str(exe), str(plain)], capture_output=True, check=False)
    assert done.returncode == 0, "the stand-in does obey a loaded ignore file"


# --- LOW-2: env reads NAME=value as an assignment, also in the program path ---


def _profile_in(tmp_path, directory):
    import hashlib
    import stat

    trusted = tmp_path / directory
    trusted.mkdir()
    tool = trusted / "tool"
    tool.write_text("#!/bin/sh\necho RAN-THE-TOOL\n", encoding="utf-8")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    config = trusted / "config.toml"
    config.write_text("# trusted\n", encoding="utf-8")
    from ops_engine.checks import Profile

    return Profile(
        tool="dump",
        executable=tool,
        executable_sha256=hashlib.sha256(tool.read_bytes()).hexdigest(),
        config=config,
        config_sha256=hashlib.sha256(config.read_bytes()).hexdigest(),
    )


class Hijackable(Agentic):
    """The reviewer's repro: with ``eq=dir`` in the path, ``env -i ... eq=dir/tool
    echo HIJACKED`` runs ``echo HIJACKED``, not the pinned tool."""

    def command(self, run):
        return [str(run.executable), "echo", "HIJACKED", str(run.target)], {}


def test_an_agentic_executable_path_with_an_equals_sign_is_refused(tmp_path):
    from ops_engine.checks import Subject

    adapter = Hijackable()
    ADAPTERS["dump"] = adapter
    try:
        report = scan(Subject.tree(_tree(tmp_path)), _profile_in(tmp_path, "eq=dir"))
    finally:
        del ADAPTERS["dump"]
    assert report.verdict == "error"
    assert adapter.output is None, "nothing may have run, least of all echo"
    assert "=" in (report.reason or "") or "executable" in (report.reason or "")


def test_an_equals_sign_in_the_path_of_a_plain_tool_is_not_a_problem(tmp_path):
    from ops_engine.checks import Subject

    adapter = Dump()
    ADAPTERS["dump"] = adapter
    try:
        report = scan(Subject.tree(_tree(tmp_path)), _profile_in(tmp_path, "eq=dir"))
    finally:
        del ADAPTERS["dump"]
    assert report.verdict == "pass", report.reason
    assert "RAN-THE-TOOL" in adapter.output


def test_an_agentic_tool_in_an_ordinary_path_still_runs(tmp_path):
    from ops_engine.checks import Subject

    adapter = Hijackable()
    ADAPTERS["dump"] = adapter
    try:
        report = scan(Subject.tree(_tree(tmp_path)), _profile_in(tmp_path, "plain"))
    finally:
        del ADAPTERS["dump"]
    assert report.verdict == "pass", report.reason
    assert adapter.output.strip() == "RAN-THE-TOOL", "env -i ran the pinned tool"
