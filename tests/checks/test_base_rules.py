"""SR-016b part B2: what every adapter inherits, and the pins.

LOW-1  a Betterleaks config may not disable rules or allowlist anything.
M12    the target must exist, error-level stderr is an error, and an adapter must
       prove what its exit codes mean (TruffleHog, Grype, yara and GuardDog exit 0
       with findings unless forced).
M7     OSV-Scanner without a manifest stays ``error``.
Pins   the binary (and optionally the config) is verified before every run.
"""

import contextlib
import shutil
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import ClassVar

import pytest

from ops_engine.checks import Subject, ToolRun, scan
from ops_engine.checks.adapters import ADAPTERS
from ops_engine.checks.report import Finding

from .test_contract import SAMPLES, TOOLS, Recorded, _profile, _scan, _tree
from .test_hardening import Watching, _run

BETTERLEAKS, OSV = TOOLS
OK = "[extend]\nuseDefault = true\n"


# --- LOW-1: no disabled rules, no global allowlist ------------------------------


@pytest.mark.parametrize(
    "config,word",
    [
        (OK + 'disabledRules = ["github-pat"]\n', "disabledRules"),
        (OK + "disabledRules = []\n", "disabledRules"),
        (OK + "[allowlist]\npaths = ['''x''']\n", "allowlist"),
        (OK + "[allowlist]\nregexes = ['''x''']\n", "allowlist"),
        (OK + "[allowlist]\ncommits = ['abc']\n", "allowlist"),
        (OK + "[allowlist]\nstopwords = ['x']\n", "allowlist"),
        (OK + "[allowlist]\ndescription = 'nothing'\n", "allowlist"),
        (OK + "[[allowlists]]\npaths = ['''x''']\n", "allowlists"),
        (OK + 'path = "other.toml"\n', "path"),
        (OK + 'url = "https://example.invalid/x.toml"\n', "url"),
        ("allowlist = {paths = ['''x''']}\n" + OK, "allowlist"),
    ],
    ids=[
        "disabledRules",
        "disabledRules-empty",
        "paths",
        "regexes",
        "commits",
        "stopwords",
        "allowlist-any-key",
        "allowlists-array",
        "extend-path",
        "extend-url",
        "inline-table",
    ],
)
def test_config_that_blinds_the_tool_is_refused_and_nothing_runs(
    tmp_path, config, word
):
    runner = Watching()
    report = _run(tmp_path, runner, config)
    assert report.verdict == "error"
    assert runner.order == []
    assert word in report.reason


def test_own_rules_are_still_fine(tmp_path):
    config = OK + '\n[[rules]]\nid = "custom-own"\nregex = "o"\n'
    assert _run(tmp_path, Watching(), config).verdict == "pass"


# --- M12: the facade rules every adapter inherits -------------------------------


@dataclass
class Stub:
    """The smallest adapter that meets the contract; tests break one part."""

    findings: list = field(default_factory=list)
    findings_exit: int = 7
    exit_proof: str = "measured in a test"
    agentic = False
    control_files = frozenset()
    canary_files: ClassVar[dict] = {}
    env_allowlist = frozenset()
    argv_has_target: bool = True
    destroy_target: bool = False

    def validate_config(self, config):
        pass

    def command(self, run):
        if self.destroy_target:
            shutil.rmtree(run.target)
        argv = [str(run.executable)]
        if self.argv_has_target:
            argv.append(str(run.target))
        return argv, {}

    def read(self, returncode, stdout, stderr, copy):
        return list(self.findings)


@contextlib.contextmanager
def registered(adapter, name="stub"):
    ADAPTERS[name] = adapter
    try:
        yield
    finally:
        del ADAPTERS[name]


@dataclass
class Counting:
    code: int = 0
    stdout: bytes = b""
    stderr: bytes = b""
    calls: int = 0

    def __call__(self, argv, env, cwd, timeout):
        self.calls += 1
        return ToolRun(self.code, self.stdout, self.stderr)


def _stub_scan(tmp_path, adapter, runner, **changes):
    with registered(adapter):
        profile = replace(_profile(tmp_path, "stub"), **changes)
        return scan(Subject.tree(_tree(tmp_path)), profile, runner=runner)


A_FINDING = Finding(rule="r", path="a.py", line=1)


def test_a_conforming_stub_passes_and_fails(tmp_path):
    clean = _stub_scan(tmp_path, Stub(), Counting(0))
    assert clean.verdict == "pass", clean.reason
    other = tmp_path / "other"
    other.mkdir()
    found = _stub_scan(other, Stub(findings=[A_FINDING]), Counting(7))
    assert found.verdict == "fail", found.reason


@pytest.mark.parametrize(
    "broken",
    [
        {"findings_exit": 0},
        {"findings_exit": None},
        {"findings_exit": "3"},
        {"findings_exit": True},
        {"findings_exit": -1},
        {"exit_proof": ""},
        {"exit_proof": None},
    ],
    ids=str,
)
def test_an_adapter_that_cannot_prove_its_exit_codes_is_refused(tmp_path, broken):
    runner = Counting(0)
    report = _stub_scan(tmp_path, Stub(**broken), runner)
    assert report.verdict == "error" and runner.calls == 0
    assert "exit" in report.reason


def test_an_adapter_with_no_exit_declaration_at_all_is_refused(tmp_path):
    class Bare:
        agentic = False
        control_files = frozenset()
        canary_files: ClassVar[dict] = {}
        env_allowlist = frozenset()

        def validate_config(self, config):
            pass

        def command(self, run):
            return [str(run.executable), str(run.target)], {}

        def read(self, returncode, stdout, stderr, copy):
            return []

    runner = Counting(0)
    report = _stub_scan(tmp_path, Bare(), runner)
    assert report.verdict == "error" and runner.calls == 0


@pytest.mark.parametrize(
    "findings,code",
    [([A_FINDING], 0), ([], 7), ([A_FINDING], 1), ([], 1), ([], 126), ([], -9)],
    ids=[
        "exit-0-with-findings",
        "forced-code-but-no-findings",
        "wrong-code-with-findings",
        "unknown-code-clean",
        "not-executable",
        "killed",
    ],
)
def test_exit_code_and_findings_must_agree_for_every_adapter(tmp_path, findings, code):
    report = _stub_scan(tmp_path, Stub(findings=findings), Counting(code))
    assert report.verdict == "error", report.reason


def test_the_target_must_exist_before_a_tool_runs(tmp_path):
    runner = Counting(0)
    report = _stub_scan(tmp_path, Stub(destroy_target=True), runner)
    assert report.verdict == "error" and runner.calls == 0
    assert "target" in report.reason


def test_the_target_must_be_on_the_command_line(tmp_path):
    # GuardDog reads an argument that is not a path as a package name.
    runner = Counting(0)
    report = _stub_scan(tmp_path, Stub(argv_has_target=False), runner)
    assert report.verdict == "error" and runner.calls == 0
    assert "target" in report.reason


ERROR_LINES = [
    "ERR something broke",
    "3:19PM ERR something broke",
    "3:19PM FTL unable to load config",
    "\x1b[31mERR\x1b[0m something broke",
    "PNC panic",
    "level=error msg=x",
    '{"level":"error","ts":"1","msg":"x"}',
    '{"level": "fatal", "msg": "x"}',
]


@pytest.mark.parametrize("line", ERROR_LINES)
def test_error_level_stderr_is_an_error_for_every_adapter(tmp_path, line):
    runner = Counting(0, stderr=(line + "\n").encode())
    assert _stub_scan(tmp_path, Stub(), runner).verdict == "error"


@pytest.mark.parametrize("tool", TOOLS, ids=lambda t: t.name)
def test_registered_adapters_inherit_the_stderr_rule(tmp_path, tool):
    clean = (SAMPLES / tool.name / "clean.json").read_text("utf-8")
    runner = Recorded(clean, 0, "3:19PM ERR could not read a file\n")
    assert _scan(tmp_path, tool, runner).verdict == "error"


@pytest.mark.parametrize(
    "line",
    ["INF scanned ~1 KB in 2ms", "Scanning dir /x", "an error-prone word is fine"],
)
def test_ordinary_stderr_is_not_an_error(tmp_path, line):
    runner = Counting(0, stderr=(line + "\n").encode())
    assert _stub_scan(tmp_path, Stub(), runner).verdict == "pass"


def test_every_registered_adapter_declares_and_proves_its_exit_code():
    for tool in TOOLS:
        adapter = ADAPTERS[tool.name]
        assert adapter.findings_exit == tool.found_exit
        assert adapter.exit_proof.strip()


# --- M7: OSV-Scanner without a manifest ------------------------------------------

NO_PACKAGES = (
    "Scanning dir /x/subject\nStarting filesystem walk for root: /\n"
    "End status: 1 dirs visited, 3 inodes visited, 0 Extract calls, 1ms elapsed\n"
    "No package sources found, --help for usage information.\n"
)


def test_osv_without_a_manifest_stays_an_error_not_a_pass(tmp_path):
    # Recorded real stderr of osv-clean-nopkg (SR-015): exit 128, no stdout.
    report = _scan(tmp_path, OSV, Recorded("", 128, NO_PACKAGES))
    assert report.verdict == "error"
    assert "no packages" in report.reason


def test_osv_documents_that_it_is_required_only_where_manifests_exist():
    from ops_engine.checks import adapters

    assert "only where" in adapters.OsvScanner.__doc__
    assert "manifest" in adapters.OsvScanner.__doc__


# --- pins -----------------------------------------------------------------------


def _clean_scan(tmp_path, tool=BETTERLEAKS, runner=None, **changes):
    return _scan(tmp_path, tool, runner or Recorded("[]"), **changes)


@pytest.mark.parametrize("pin", ["", "abc", "0" * 63, "g" * 64, "0" * 64, None, 5])
def test_a_wrong_or_malformed_pin_never_runs_the_tool(tmp_path, pin):
    runner = Recorded("[]")
    report = _clean_scan(tmp_path, runner=runner, executable_sha256=pin)
    assert report.verdict == "error"
    assert runner.calls == 0


def test_the_pin_may_be_written_in_capitals(tmp_path):
    profile = _profile(tmp_path, "betterleaks")
    upper = replace(profile, executable_sha256=profile.executable_sha256.upper())
    report = scan(
        Subject.tree(_tree(tmp_path)), upper, runner=_canaried(Recorded("[]"))
    )
    assert report.verdict == "pass", report.reason


def _canaried(runner):
    from .test_contract import answers_canary

    return answers_canary(runner)


def test_the_binary_is_verified_again_before_the_scan_not_only_once(tmp_path):
    profile = _profile(tmp_path, "betterleaks")
    calls = []

    def swap_after_the_canary(argv, env, cwd, timeout):
        calls.append(Path(argv[-1]).name)
        if Path(argv[-1]).name == "canary":
            profile.executable.write_text("#!/bin/sh\necho swapped\n")
            from .test_contract import SAMPLES

            text = (SAMPLES / "betterleaks" / "canary.json").read_text("utf-8")
            return ToolRun(3, text.replace("@ROOT@", argv[-1]).encode(), b"")
        return ToolRun(0, b"[]", b"")

    report = scan(Subject.tree(_tree(tmp_path)), profile, runner=swap_after_the_canary)
    assert report.verdict == "error"
    assert calls == ["canary"], "the swapped binary must not judge the subject"
    assert "pinned" in report.reason


def test_a_binary_changed_before_the_canary_never_runs(tmp_path):
    profile = _profile(tmp_path, "betterleaks")
    runner = Watching()

    def late(argv, env, cwd, timeout):  # pragma: no cover - must not be called
        raise AssertionError("ran")

    profile.executable.write_text("#!/bin/sh\necho swapped\n")
    report = scan(Subject.tree(_tree(tmp_path)), profile, runner=late)
    assert report.verdict == "error" and runner.order == []


def test_an_optional_config_pin_is_verified(tmp_path):
    import hashlib

    profile = _profile(tmp_path, "betterleaks")
    good = hashlib.sha256(profile.config.read_bytes()).hexdigest()
    ok = scan(
        Subject.tree(_tree(tmp_path)),
        replace(profile, config_sha256=good),
        runner=_canaried(Recorded("[]")),
    )
    assert ok.verdict == "pass", ok.reason
    runner = Recorded("[]")
    bad = scan(
        Subject.tree(_tree(tmp_path)),
        replace(profile, config_sha256="1" * 64),
        runner=_canaried(runner),
    )
    assert bad.verdict == "error" and runner.calls == 0
    assert "config" in bad.reason


# --- LOW-1 again: an allowlist of keys, not a denylist ------------------------------

RULE = '\n[[rules]]\nid = "custom-x"\nregex = "x"\n'

BLIND = {
    # the probes of the review
    "prefilter": (
        OK + "prefilter = '''attributes[\"path\"].endsWith(\".py\")'''\n",
        "prefilter",
    ),
    "global-filter": (
        OK + "filter = '''finding[\"rule_id\"] != \"github-pat\"'''\n",
        "filter",
    ),
    "default-rule-regex": (
        OK + '\n[[rules]]\nid = "aws-access-token"\nregex = "x^"\n',
        "aws-access-token",
    ),
    "default-rule-allowlist": (
        OK
        + '\n[[rules]]\nid = "aws-access-token"\n[[rules.allowlists]]\npaths = [".*"]\n',
        "aws-access-token",
    ),
    "default-rule-entropy": (
        OK + '\n[[rules]]\nid = "generic-api-key"\nentropy = 99.0\n',
        "generic-api-key",
    ),
    # more keys, at every level
    "custom-rule-allowlists": (
        OK + RULE + "[[rules.allowlists]]\npaths = ['.*']\n",
        "allowlists",
    ),
    "custom-rule-allowlist": (
        OK + RULE + "[rules.allowlist]\npaths = ['.*']\n",
        "allowlist",
    ),
    "custom-rule-entropy": (OK + RULE + "entropy = 99.0\n", "entropy"),
    "custom-rule-path": (OK + RULE + 'path = "nothing"\n', "path"),
    "custom-rule-secretGroup": (OK + RULE + "secretGroup = 9\n", "secretGroup"),
    "custom-rule-skipReport": (OK + RULE + "skipReport = true\n", "skipReport"),
    "custom-rule-tags": (OK + RULE + "tags = ['x']\n", "tags"),
    "custom-rule-required": (OK + RULE + "[[rules.required]]\nid = 'y'\n", "required"),
    "title": ('title = "mine"\n' + OK, "title"),
    "minVersion": ('minVersion = "8.0.0"\n' + OK, "minVersion"),
    "unknown-top-level": (OK + "\n[unknown]\nx = 1\n", "unknown"),
    "unknown-in-extend": (OK + "somethingNew = 1\n", "somethingNew"),
    "extend-disabledRules": (OK + "disabledRules = ['x']\n", "disabledRules"),
}


@pytest.mark.parametrize("config,key", BLIND.values(), ids=BLIND.keys())
def test_only_known_harmless_keys_are_accepted_and_the_refusal_names_the_key(
    tmp_path, config, key
):
    runner = Watching()
    report = _run(tmp_path, runner, config)
    assert report.verdict == "error"
    assert runner.order == []
    assert key in report.reason


@pytest.mark.parametrize(
    "rule",
    [
        'regex = "x"',
        'id = "no-prefix"\nregex = "x"',
        'id = "custom"\nregex = "x"',
        'id = 5\nregex = "x"',
        'id = "custom-x"\nregex = 5',
        'id = "custom-x"\nregex = "x"\nkeywords = "x"',
        'id = "custom-x"\nregex = "x"\nkeywords = [1]',
        'id = "custom-x"\nregex = "x"\ndescription = 5',
    ],
    ids=[
        "no-id",
        "no-prefix",
        "prefix-only",
        "id-type",
        "regex-type",
        "kw-str",
        "kw-int",
        "desc-type",
    ],
)
def test_a_rule_must_be_custom_and_well_formed(tmp_path, rule):
    runner = Watching()
    report = _run(tmp_path, runner, OK + "\n[[rules]]\n" + rule + "\n")
    assert report.verdict == "error" and runner.order == []


def test_a_rules_value_that_is_not_a_list_of_tables_is_refused(tmp_path):
    for text in (OK + "rules = 5\n", OK + "rules = ['a']\n"):
        runner = Watching()
        assert _run(tmp_path, runner, text).verdict == "error"
        assert runner.order == []


def test_custom_rules_with_the_four_allowed_keys_are_accepted(tmp_path):
    config = (
        OK
        + '\n[[rules]]\nid = "custom-a"\ndescription = "d"\nregex = "a+"\n'
        + 'keywords = ["a", "b"]\n'
        + '\n[[rules]]\nid = "custom-b"\nregex = "b"\n'
    )
    report = _run(tmp_path, Watching(), config)
    assert report.verdict == "pass", report.reason


# --- the config pin is mandatory ---------------------------------------------------


def test_a_profile_cannot_be_built_without_a_config_pin():
    with pytest.raises(TypeError):
        from ops_engine.checks import Profile

        Profile(
            tool="betterleaks",
            executable=Path("/x"),
            executable_sha256="0" * 64,
            config=Path("/y"),
        )


@pytest.mark.parametrize("pin", [None, "", "abc", 5])
def test_scan_refuses_a_missing_or_malformed_config_pin(tmp_path, pin):
    runner = Recorded("[]")
    report = _clean_scan(tmp_path, runner=runner, config_sha256=pin)
    assert report.verdict == "error" and runner.calls == 0
    assert "config" in report.reason


@pytest.mark.parametrize("tool", TOOLS, ids=lambda t: t.name)
def test_the_config_pin_is_mandatory_for_every_tool(tmp_path, tool):
    runner = Recorded("[]")
    report = _scan(tmp_path, tool, runner, config_sha256=None)
    assert report.verdict == "error" and runner.calls == 0


def test_a_config_rewritten_after_validation_is_an_error(tmp_path):
    profile = _profile(tmp_path, "betterleaks")
    blind = OK + "prefilter = '''true'''\n"
    seen = []

    def rewrite_during_the_canary(argv, env, cwd, timeout):
        seen.append(Path(argv[-1]).name)
        if Path(argv[-1]).name == "canary":
            profile.config.write_text(blind, encoding="utf-8")
        return _canaried(Recorded("[]"))(argv, env, cwd, timeout)

    report = scan(
        Subject.tree(_tree(tmp_path)), profile, runner=rewrite_during_the_canary
    )
    assert report.verdict == "error" and seen == ["canary"]
    assert "config" in report.reason


def test_a_config_rewritten_before_the_first_run_never_runs(tmp_path):
    profile = _profile(tmp_path, "betterleaks")
    profile.config.write_text(OK + "prefilter = '''true'''\n", encoding="utf-8")
    runner = Watching()
    report = scan(Subject.tree(_tree(tmp_path)), profile, runner=runner)
    assert report.verdict == "error" and runner.order == []


# --- known: OSV-Scanner echoes paths unquoted --------------------------------------


def test_known_osv_prints_the_subject_paths_unquoted_so_a_hostile_name_errors(tmp_path):
    # Not fixed, recorded: a directory named ``level=error`` inside the subject
    # appears in OSV's own info lines and makes the error-line rule fire. Every
    # scan of such a tree is an ``error`` (fail-safe, never a false ``pass``).
    line = "Scanned /x/subject/level=error/package-lock.json file and found 1 package"
    runner = Recorded('{"results": []}', 0, line + "\n")
    assert _scan(tmp_path, OSV, runner).verdict == "error"
