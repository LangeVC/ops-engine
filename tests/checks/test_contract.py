"""SR-016: both adapters keep the same contract.

The scanner is replaced by a runner that answers with the sample output in
``samples/`` (hand written, see its README). No scanner is installed or run.
"""

import ast
import hashlib
import json
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from ops_engine.checks import (
    SCHEMA_VERSION,
    Profile,
    ReportError,
    Subject,
    ToolRun,
    load_report,
    scan,
)
from ops_engine.checks.adapters import ADAPTERS

SAMPLES = Path(__file__).parent / "samples"
SRC = Path(__file__).resolve().parents[2] / "src" / "ops_engine"


@dataclass(frozen=True)
class Tool:
    name: str
    found_exit: int
    broken_exits: tuple[int, ...]


TOOLS = [
    Tool("betterleaks", 3, (1, 2, 126, -9)),
    Tool("osv-scanner", 1, (2, 127, 128, -9)),
]


@pytest.fixture(params=TOOLS, ids=lambda t: t.name)
def tool(request):
    return request.param


def _profile(tmp_path: Path, name: str, script: str = "#!/bin/sh\n") -> Profile:
    trusted = tmp_path / "trusted"
    (trusted / "db").mkdir(parents=True, exist_ok=True)
    executable = trusted / "scanner"
    executable.write_text(script, encoding="utf-8")
    executable.chmod(0o755)
    config = trusted / "config.toml"
    config.write_text("# trusted\n", encoding="utf-8")
    return Profile(
        tool=name,
        executable=executable,
        executable_sha256=hashlib.sha256(executable.read_bytes()).hexdigest(),
        config=config,
        data_dir=trusted / "db",
    )


def _tree(tmp_path: Path, files: dict[str, str] | None = None) -> Path:
    root = tmp_path / "subject"
    root.mkdir(exist_ok=True)
    for name, text in (files or {"app.py": "x = 1\n"}).items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


class Recorded:
    """Answers with a sample and remembers what it was shown."""

    def __init__(self, stdout: str, returncode: int = 0, stderr: str = ""):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr
        self.calls = 0

    def __call__(self, argv, env, cwd, timeout):
        self.calls += 1
        self.argv, self.env, self.cwd = argv, env, cwd
        root = Path(argv[-1])
        self.seen = {
            p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*")
            if p.is_file()
        }
        stdout = self.stdout.replace("@ROOT@", str(root))
        return ToolRun(self.returncode, stdout.encode(), self.stderr.encode())


def _sample(tool: Tool, name: str) -> str:
    return (SAMPLES / tool.name / f"{name}.json").read_text(encoding="utf-8")


def _scan(tmp_path, under_test, runner, subject=None, **changes):
    profile = replace(_profile(tmp_path, under_test.name), **changes)
    return scan(subject or Subject.tree(_tree(tmp_path)), profile, runner=runner)


def test_every_adapter_is_under_contract():
    assert {t.name for t in TOOLS} == set(ADAPTERS)


# --- the three verdicts -------------------------------------------------------


def test_clean_output_passes(tmp_path, tool):
    report = _scan(tmp_path, tool, Recorded(_sample(tool, "clean")))
    assert (report.verdict, report.findings, report.reason) == ("pass", (), None)
    assert report.schema_version == SCHEMA_VERSION == 1
    assert report.subject.id.startswith("tree-sha256:")
    assert report.tool.name == tool.name
    assert report.tool.executable_sha256 and report.tool.config_sha256


def test_findings_fail_and_carry_no_matched_text(tmp_path, tool):
    runner = Recorded(_sample(tool, "findings"), tool.found_exit)
    report = _scan(tmp_path, tool, runner)
    assert report.verdict == "fail", report.reason
    assert all(f.rule and not f.path.startswith("/") for f in report.findings)
    assert "PLANTED-SECRET-VALUE" not in report.model_dump_json()


@pytest.mark.parametrize(
    "stdout",
    ["", "not json", "{", "null", "{}", '"text"', '[{"x": 1}]', '{"results": 5}'],
)
@pytest.mark.parametrize("found", [False, True])
def test_unreadable_output_is_an_error(tmp_path, tool, stdout, found):
    runner = Recorded(stdout, tool.found_exit if found else 0)
    report = _scan(tmp_path, tool, runner)
    assert report.verdict == "error" and report.reason


def test_exit_code_and_report_must_agree(tmp_path, tool):
    for runner in (
        Recorded(_sample(tool, "clean"), tool.found_exit),
        Recorded(_sample(tool, "findings"), 0),
    ):
        assert _scan(tmp_path, tool, runner).verdict == "error"


def test_other_exit_codes_are_errors_even_with_clean_output(tmp_path, tool):
    for code in tool.broken_exits:
        runner = Recorded(_sample(tool, "clean"), code)
        assert _scan(tmp_path, tool, runner).verdict == "error", code


def test_output_that_is_not_utf8_is_an_error(tmp_path, tool):
    report = _scan(tmp_path, tool, lambda *a: ToolRun(0, b"\xff[]", b""))
    assert report.verdict == "error"


def test_timeout_is_an_error(tmp_path, tool):
    def hang(argv, env, cwd, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)

    report = _scan(tmp_path, tool, hang)
    assert (report.verdict, report.reason) == ("error", "tool timed out")


def test_unknown_tool_is_an_error_and_nothing_runs(tmp_path, tool):
    runner = Recorded(_sample(tool, "clean"))
    report = _scan(tmp_path, tool, runner, tool="nosuchscanner")
    assert (report.verdict, report.reason, runner.calls) == ("error", "unknown tool", 0)


def test_binary_that_does_not_match_the_pin_never_runs(tmp_path, tool):
    runner = Recorded(_sample(tool, "clean"))
    report = _scan(tmp_path, tool, runner, executable_sha256="0" * 64)
    assert (report.verdict, runner.calls) == ("error", 0)


@pytest.mark.parametrize("field", ["executable", "config", "data_dir"])
def test_profile_must_not_come_from_the_subject(tmp_path, tool, field):
    root = _tree(tmp_path, {"app.py": "", "inside": "#!/bin/sh\n"})
    runner = Recorded(_sample(tool, "clean"))
    for value in (root / "inside", Path("relative"), tmp_path / "missing"):
        report = _scan(
            tmp_path, tool, runner, Subject.tree(root), **{field: value}
        )
        assert (report.verdict, runner.calls) == ("error", 0), value


def test_empty_subject_is_an_error(tmp_path, tool):
    (tmp_path / "empty").mkdir()
    runner = Recorded(_sample(tool, "clean"))
    report = _scan(tmp_path, tool, runner, Subject.tree(tmp_path / "empty"))
    assert (report.verdict, runner.calls) == ("error", 0)


# --- the subject cannot steer the scan ----------------------------------------


def test_control_files_are_scanned_but_not_obeyed(tmp_path, tool):
    names = sorted(ADAPTERS[tool.name].control_files)
    files = {f"sub/{name}": f"content of {name}" for name in names}
    files |= {name.upper(): f"upper {name}" for name in names[:1]}
    root = _tree(tmp_path, files)
    runner = Recorded(_sample(tool, "clean"))
    _scan(tmp_path, tool, runner, Subject.tree(root))

    assert not [p for p in runner.seen if Path(p).name.lower() in names]
    assert sorted(runner.seen.values()) == sorted(v.encode() for v in files.values())


def test_tool_gets_a_copy_a_trusted_config_and_a_clean_environment(
    tmp_path, tool, monkeypatch
):
    monkeypatch.setenv("BETTERLEAKS_CONFIG_TOML", "x")
    monkeypatch.setenv("SOME_TOKEN", "x")
    root = _tree(tmp_path, {"app.py": "", ".git/config": "[diff]\n"})
    runner = Recorded(_sample(tool, "clean"))
    _scan(tmp_path, tool, runner, Subject.tree(root))

    assert Path(runner.argv[-1]) != root.resolve()
    assert str(tmp_path / "trusted" / "config.toml") in " ".join(runner.argv)
    assert not runner.cwd.is_relative_to(runner.argv[-1])
    assert not {"BETTERLEAKS_CONFIG_TOML", "SOME_TOKEN"} & set(runner.env)
    assert list(runner.seen) == ["app.py"]
    assert not Path(runner.argv[-1]).exists(), "the copy is thrown away"


def test_symlinks_are_content_not_a_way_out(tmp_path, tool):
    (tmp_path / "outside").write_text("HOST FILE", encoding="utf-8")
    root = _tree(tmp_path)
    (root / "link").symlink_to(tmp_path / "outside")
    runner = Recorded(_sample(tool, "clean"))
    _scan(tmp_path, tool, runner, Subject.tree(root))
    assert runner.seen["link"] == str(tmp_path / "outside").encode()


def test_a_renamed_file_is_reported_under_its_own_name(tmp_path):
    tool = TOOLS[0]
    root = _tree(tmp_path, {".gitleaksignore": "x"})
    stdout = _sample(tool, "findings").replace("app.py", ".gitleaksignore.as-content")
    report = _scan(tmp_path, tool, Recorded(stdout, 3), Subject.tree(root))
    assert report.findings[0].path == ".gitleaksignore", report.reason


def test_betterleaks_flags_close_the_known_ways_to_silence_it(tmp_path):
    runner = Recorded("[]")
    _scan(tmp_path, TOOLS[0], runner)
    for flag in (
        "--ignore-gitleaks-allow",
        "--gitleaks-ignore-path",
        "--validation=false",
        "--redact=100",
        "--exit-code=3",
    ):
        assert flag in runner.argv
    assert "--unsafe-auto-load-config" not in runner.argv


def test_osv_flags_close_the_known_ways_to_silence_it(tmp_path):
    runner = Recorded('{"results": []}')
    _scan(tmp_path, TOOLS[1], runner)
    for flag in ("--offline", "--no-ignore", "--no-call-analysis=go"):
        assert flag in runner.argv
    assert runner.env["OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY"].endswith("db")


def test_osv_malicious_and_unscored_findings(tmp_path):
    report = _scan(tmp_path, TOOLS[1], Recorded(_sample(TOOLS[1], "findings"), 1))
    assert [(f.rule, f.score) for f in report.findings] == [
        ("GHSA-test-0001", 9.8),
        ("MAL-0000-1", None),
    ]


def test_osv_partly_unread_sources_are_an_error(tmp_path):
    runner = Recorded('{"results": []}', stderr="Error during extraction: x\n")
    assert _scan(tmp_path, TOOLS[1], runner).verdict == "error"


def test_osv_without_a_database_is_an_error(tmp_path):
    runner = Recorded('{"results": []}')
    report = _scan(tmp_path, TOOLS[1], runner, data_dir=None)
    assert (report.verdict, runner.calls) == ("error", 0)


# --- subjects -----------------------------------------------------------------


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@invalid",
         "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(root: Path) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "c")
    return _git(root, "rev-parse", "HEAD")


def test_commit_subject_is_the_commit_whatever_its_attributes_say(tmp_path, tool):
    root = _tree(
        tmp_path,
        {"hidden.py": "committed", ".gitattributes": "hidden.py export-ignore\n"},
    )
    (root / "link").symlink_to("/etc/hostname")
    _git(root, "init", "-q")
    sha = _commit(root)
    (root / "hidden.py").write_text("working tree", encoding="utf-8")
    (root / "untracked").write_text("x", encoding="utf-8")

    runner = Recorded(_sample(tool, "clean"))
    report = _scan(tmp_path, tool, runner, Subject.commit(root, sha))

    assert (report.verdict, report.subject.id) == ("pass", sha), report.reason
    assert runner.seen["hidden.py"] == b"committed"
    assert runner.seen["link"] == b"/etc/hostname"
    assert "untracked" not in runner.seen


def test_commit_that_cannot_be_read_in_full_is_an_error(tmp_path, tool):
    root = _tree(tmp_path)
    _git(root, "init", "-q")
    sha = _commit(root)
    _git(root, "update-index", "--add", "--cacheinfo", f"160000,{sha},module")
    _git(root, "commit", "-qm", "submodule")
    with_module = _git(root, "rev-parse", "HEAD")

    for bad in (with_module, "HEAD", "0" * 40, sha[:12]):
        runner = Recorded(_sample(tool, "clean"))
        report = _scan(tmp_path, tool, runner, Subject.commit(root, bad))
        assert (report.verdict, runner.calls) == ("error", 0), bad


def test_file_subject_is_pinned_by_digest(tmp_path, tool):
    asset = tmp_path / "asset.bin"
    asset.write_bytes(b"release asset")
    digest = "sha256:" + hashlib.sha256(b"release asset").hexdigest()

    good = _scan(
        tmp_path, tool, Recorded(_sample(tool, "clean")), Subject.file(asset, digest)
    )
    assert (good.verdict, good.subject.id) == ("pass", digest), good.reason

    runner = Recorded(_sample(tool, "clean"))
    bad = _scan(tmp_path, tool, runner, Subject.file(asset, "sha256:" + "0" * 64))
    assert (bad.verdict, runner.calls) == ("error", 0)


# --- the default runner, with a stand-in executable ---------------------------


def test_default_runner_reaches_a_real_process(tmp_path):
    script = "#!/bin/sh\necho '[]'\n"
    profile = _profile(tmp_path, "betterleaks", script)
    report = scan(Subject.tree(_tree(tmp_path)), profile)
    assert report.verdict == "pass", report.reason


# --- schema -------------------------------------------------------------------


def test_report_round_trips_and_ignores_new_optional_fields(tmp_path, tool):
    report = _scan(
        tmp_path, tool, Recorded(_sample(tool, "findings"), tool.found_exit)
    )
    data = json.loads(report.model_dump_json())
    assert load_report(json.dumps(data | {"added_later": 1})) == report


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": 2},
        {"schema_version": "1"},
        {"schema_version": True},
        {"schema_version": None},
        {"verdict": "ok"},
        {"verdict": "fail"},
        {"verdict": "error"},
        {"subject": {"kind": "tree"}},
        {"tool": None},
    ],
)
def test_reader_refuses_what_it_cannot_trust(tmp_path, change):
    report = _scan(tmp_path, TOOLS[0], Recorded("[]"))
    data = json.loads(report.model_dump_json()) | change
    with pytest.raises(ReportError):
        load_report(json.dumps(data))


@pytest.mark.parametrize("document", ["", "[]", "{", "{}"])
def test_reader_refuses_a_non_report(document):
    with pytest.raises(ReportError):
        load_report(document)


# --- the engine knows no scanner ----------------------------------------------


def test_no_engine_module_imports_the_facade():
    offenders = []
    for path in SRC.rglob("*.py"):
        if path.is_relative_to(SRC / "checks"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(a.name for a in node.names)]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            else:
                continue
            if any("checks" in n.split(".") for n in names):
                offenders.append(str(path))
    assert not offenders
