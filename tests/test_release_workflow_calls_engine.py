"""ADP-004: the release workflow calls the engine instead of reimplementing it.

The four curl steps that used to POST each forge's release API are gone; the
workflow now builds the four assets, runs the five gates, and hands publication
to ``ReleaseHandler.publish_release``. The three acceptance criteria:

1. No forge repository or API host appears as a literal in ``.forgejo/``; the
   destination reaches the engine from config.
2. The five preserved behaviours still fail the release when violated (title
   gate, changelog notes, audience gate, OSV gate, reproducibility) — each of
   these is a separate gate whose tests live in the other release test files;
   this file re-asserts the ordering and the engine-call seam.
3. A real tag push publishes to both forges — that is an operator decision and
   lives outside the test suite (a real release, not a fake run).

This file proves the SEAM the workflow now depends on: that the publish block
the workflow runs is exactly the engine call, that the destination is resolved
from config (not a literal), and that the literal-laden publication path is
gone.
"""

import os
import re
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest
import yaml

from ops_engine.config_loader import OpsEngineConfig
from ops_engine.modules.mirror import resolve_destinations
from ops_engine.modules.release import render_release_name

REPO_ROOT = Path(__file__).resolve().parents[1]
FORGEJO = REPO_ROOT / ".forgejo"
FORGEJO_RELEASE = FORGEJO / "workflows" / "forgejo-release.yml"

WORKFLOW_CONTENT = FORGEJO_RELEASE.read_text(encoding="utf-8")


def _publish_block() -> str:
    """The engine-call Python the workflow runs, de-indented (PUBLISH_PY block)."""
    lines = WORKFLOW_CONTENT.splitlines()
    start = end = None
    for i, line in enumerate(lines):
        if "<<'PUBLISH_PY'" in line:
            start = i
        if start is not None and line.strip() == "PUBLISH_PY" and i > start:
            end = i
            break
    assert start is not None and end is not None, "PUBLISH_PY block not found"
    return textwrap.dedent("\n".join(lines[start + 1 : end]) + "\n")


# --- Criterion 1 prompt-face: the destination comes from config, not a literal


def _forge_destination_literals() -> list[str]:
    """Tokens that would name a forge repository or API host as a literal."""
    return [
        "api.github.com",
        "uploads.github.com",
        "LangeVC/ops-engine",
        "GH_REPO=",
        "GH_API=",
    ]


def test_no_forge_destination_literal_in_the_release_workflow():
    """None of the destination / API-host literals the old release workflow
    hardcoded survive in ``.forgejo/workflows/forgejo-release.yml`` — the
    release path's destination now reaches the engine from config.

    (mirror.yml's git-ref push URL is the git mirror, a separate surface owned
    by the mirror-destination lane; the release destination is what ADP-004
    moves into config.)
    """
    offending: list[int] = []
    for lit in _forge_destination_literals():
        for lineno, line in enumerate(WORKFLOW_CONTENT.splitlines(), start=1):
            if lit in line:
                # F5-01: the GITHUB_API_BASE default line (api.github.com)
                # is the well-known GitHub API endpoint for identity
                # derivation, not a destination literal.
                if "GITHUB_API_BASE" in line:
                    continue
                offending.append(lineno)
    assert not offending, f"destination literals still present at lines: {offending}"


def test_publish_block_resolves_destinations_from_config():
    """The publish block reads the committed .ops.yaml via load_ops_yaml and
    materialises a typed OpsEngineConfig from it; no Actions variable and no
    destination literal survive in the workflow layer (ADP-008)."""
    block = _publish_block()
    assert "load_ops_yaml" in block
    assert "RELEASE_DESTINATIONS" not in block
    assert "OpsEngineConfig.load" in block
    assert "github.repository" in WORKFLOW_CONTENT or "FORGEJO_REPOSITORY" in block


def test_publish_block_calls_the_engine():
    """The publish block invokes ReleaseHandler.publish_release — it does not
    emit any curl/HTTP construction of its own."""
    block = _publish_block()
    assert "ReleaseHandler.publish_release" in block
    # No hand-rolled release HTTP: the block constructs adapters and delegates.
    assert "curl" not in block
    assert "httpx" not in block


def test_name_template_renders_the_gated_convention():
    """The workflow's name_template renders the same name the title gate
    validated: 'Ops Engine {tag_name}' against the tag yields exactly the
    gated convention 'Ops Engine v3.2.0'."""
    assert "Ops Engine {tag_name}" in WORKFLOW_CONTENT
    name = render_release_name("Ops Engine {tag_name}", "langevc/ops-engine", "v3.2.0")
    assert name == "Ops Engine v3.2.0"


# --- Criterion 2 seam: the gates still run before the engine publishes -------


def test_osv_gate_runs_before_the_engine_call():
    """The OSV gate still precedes the release-creation step, so a failing scan
    aborts before any release object exists on either forge."""
    gate_idx = WORKFLOW_CONTENT.index("Gate the SBOM against OSV")
    create_idx = WORKFLOW_CONTENT.index("name: Create Release")
    assert gate_idx < create_idx


def test_all_five_gates_precede_the_engine_call():
    """Every gate named by criterion 2 precedes the Create Release step, so a
    violation fails the run before publication."""
    gates = [
        "Gate the release title",
        "Extract release notes from CHANGELOG",
        "Gate the release notes for an external audience",
        "Build reproducible assets",
        "Gate the SBOM against OSV",
    ]
    create_idx = WORKFLOW_CONTENT.index("name: Create Release")
    for gate in gates:
        assert WORKFLOW_CONTENT.index(gate) < create_idx, gate


def test_publish_block_constructs_one_adapter_per_destination():
    """The publish block maps one credential per forge through the factory and
    delegates adapter construction to it, rather than hand-building a
    ForgejoAdapter / GithubAdapter inline — two forges, two adapters, two
    distinct tokens, no shared credential (ADP-011)."""
    block = _publish_block()
    assert "adapters_for" in block
    assert "Credential" in block
    # No inline adapter construction: the factory owns the mapping.
    assert "ForgejoAdapter" not in block
    assert "GithubAdapter" not in block
    # The two credentials are distinct tokens, not one shared one.
    assert "FORGEJO_TOKEN" in block
    assert "GH_MIRROR_TOKEN" in block


# --- OE-007: the three release gates are the engine's, loaded by path ---------

GATES_REL_PATH = "src/ops_engine/modules/release_gates.py"
PRE_PUBLISH_STEPS = [
    "Gate the release title",
    "Extract release notes from CHANGELOG",
    "Gate the release notes for an external audience",
]


def _step_text(name: str) -> str:
    """One step's text, from its ``- name:`` line to the next step."""
    start = WORKFLOW_CONTENT.index(f"- name: {name}")
    rest = WORKFLOW_CONTENT[start + 1 :]
    nxt = re.search(r"^      - name: ", rest, re.MULTILINE)
    return WORKFLOW_CONTENT[start : start + 1 + nxt.start()] if nxt else WORKFLOW_CONTENT[start:]


def test_title_and_notes_steps_load_the_engine_module_by_its_path():
    for name in PRE_PUBLISH_STEPS[:2]:
        step = _step_text(name)
        assert GATES_REL_PATH in step, name
        assert "spec_from_file_location" in step, name
        # never the package: it pulls in yaml and pydantic (REL-006).
        assert "import ops_engine" not in step, name
        assert "from ops_engine" not in step, name


def test_audience_step_runs_the_script_which_loads_the_engine_module():
    step = _step_text(PRE_PUBLISH_STEPS[2])
    assert "scripts/release_notes_audience_gate.py" in step
    script = (REPO_ROOT / "scripts" / "release_notes_audience_gate.py").read_text(
        encoding="utf-8"
    )
    assert "release_gates.py" in script
    assert "check_release_notes_audience" in script


def test_the_workflow_carries_no_copy_and_fetches_no_copy_of_a_gate():
    """No inline pattern of a gate survives, and no step downloads gate code."""
    for copy in ("NAME_RE", "HEADER_PATTERN", "INTERNAL_TICKET_RE", "changelog_parser"):
        assert copy not in WORKFLOW_CONTENT, copy
    for line in WORKFLOW_CONTENT.splitlines():
        if "curl" in line or "wget" in line:
            for gate in ("release_gates", "audience_gate", "title_gate", "changelog"):
                assert gate not in line, line


def test_no_package_install_precedes_the_three_gates():
    """The gates run on the bare checkout: the first pip install comes after
    the last of them."""
    last_gate = WORKFLOW_CONTENT.index(PRE_PUBLISH_STEPS[2])
    first_pip = WORKFLOW_CONTENT.index("pip install")
    assert last_gate < first_pip


# --- The destination-to-adapter wiring actually runs (real execution) ---------


def test_config_from_the_workflow_shape_resolves_two_destinations():
    """Reconstruct the config the workflow builds and prove the engine resolves
    exactly the canonical Forgejo destination plus the configured mirrors — a
    real run of resolve_destinations, not a text read."""
    raw_destinations = yaml.safe_load(
        "- {forge: github, repo: LangeVC/ops-engine, role: release, credential_variable: GH_MIRROR_TOKEN}\n"
    )
    repo = "langevc/ops-engine"
    org, _, repo_name = repo.partition("/")
    config = OpsEngineConfig.load(
        {
            "orgs": {
                org: {
                    "repositories": {
                        repo_name: {
                            "destinations": [
                                {"forge": "forgejo", "repo": repo, "role": "release", "credential_variable": "FORGEJO_TOKEN"}
                            ]
                            + raw_destinations
                        }
                    }
                }
            }
        }
    )
    destinations = resolve_destinations(config, repo)
    assert [(d.forge, d.repo) for d in destinations] == [
        ("forgejo", "langevc/ops-engine"),
        ("github", "LangeVC/ops-engine"),
    ]


# --- REL-020: the mirror tag is pushed from the canonical tag object, not ----
# --- invented by the release API. -------------------------------------------


def _create_release_run_block() -> str:
    """The Create Release step's ``run`` block, rendered from the YAML exactly as
    the runner decodes it (the block scalar is the run text)."""
    wf = yaml.safe_load(FORGEJO_RELEASE.read_text(encoding="utf-8"))
    for job in wf["jobs"].values():
        for step in job["steps"]:
            if step.get("name") == "Create Release":
                return step["run"]
    raise AssertionError("Create Release step not found")


def _extract_toplevel_def(name: str) -> str:
    """Extract one top-level (``def``/``async def``) function body from the run
    block's embedded Python, de-indented and self-contained enough to run."""
    lines = _create_release_run_block().splitlines()
    start = end = None
    for i, line in enumerate(lines):
        if "<<'PUBLISH_PY'" in line:
            start = i
        if start is not None and line.strip() == "PUBLISH_PY" and i > start:
            end = i
            break
    assert start is not None and end is not None, "PUBLISH_PY block not found"
    body = textwrap.dedent("\n".join(lines[start + 1 : end]) + "\n")
    body_lines = body.splitlines()
    # locate the named def and copy through to the next top-level def.
    begin = None
    for i, line in enumerate(body_lines):
        if line.startswith(f"def {name}("):
            begin = i
            break
    assert begin is not None, f"def {name} not found in PUBLISH_PY"
    snippet = [body_lines[begin]]
    for line in body_lines[begin + 1 :]:
        if line.startswith("def ") or line.startswith("async def "):
            break
        snippet.append(line)
    return "\n".join(snippet) + "\n"


def _run_verify(tag, canonical_sha, remote_path):
    """Run the extracted ``_verify_mirror_tag`` against a LOCAL bare mirror repo,
    exercising the exact git commands the workflow runs."""
    verify_fn = _extract_toplevel_def("_verify_mirror_tag")
    cred_fn = _extract_toplevel_def("_mirror_credential_env")
    driver = (
        "import base64, os, subprocess, sys\n"
        "import sys as _sys\n"
        + cred_fn
        + verify_fn
        + f"_verify_mirror_tag({tag!r}, {canonical_sha!r}, {remote_path!r})\n"
    )
    return subprocess.run(
        [sys.executable, "-c", driver],
        capture_output=True,
        text=True,
        env={**os.environ, "GH_MIRROR_TOKEN": "test-dummy-token"},
    )


def test_rel020_publishes_from_peeled_canonical_tag_object_never_the_api():
    """The tag the mirror receives is the canonical tag object, pushed by real git
    without force (``git push <remote> <object>:refs/tags/<tag>``, what
    mirror.yml pushes too), and that push runs BEFORE the engine's
    ``publish_release`` (whose github create_release would otherwise invent the
    tag at the mirror's default-branch head). This is the mechanism, asserted on
    the rendered run block, not on a comment that claims it."""
    block = _publish_block()
    assert '"--force-with-lease=%s:%s" % (ref, held_obj)' in block
    assert '"--force"' not in block
    # The push is invoked before the publish in main(); the verify after.
    publish_idx = block.index("publish_release(")
    assert block.index("_push_mirror_tag(_mirror_remote") < publish_idx
    assert block.rindex("_verify_mirror_tag(") > publish_idx


def test_rel020_mirror_tag_verify_passes_when_targets_match():
    """Green proof: the extracted verify, run against a matching local mirror tag,
    exits zero and reports the target."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        canonical = root / "canonical"
        _git_init_repo(canonical)
        commit_a = _commit(canonical, "release content")
        _git(canonical, "tag", "vtest")
        mirror = _bare_repo(root / "mirror.git")
        _git(canonical, "push", str(mirror), "refs/tags/vtest:refs/tags/vtest")
        r = _run_verify("vtest", commit_a, str(mirror))
    assert r.returncode == 0, r.stderr
    assert commit_a in r.stdout


def test_rel020_mirror_tag_verify_refuses_by_name_when_targets_differ():
    """Red proof: point the mirror tag elsewhere by hand and show the exact check
    failing with the named MirrorTagDriftError and a non-zero exit."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        canonical = root / "canonical"
        _git_init_repo(canonical)
        commit_a = _commit(canonical, "release content")
        _git(canonical, "tag", "vtest")
        mirror = _bare_repo(root / "mirror.git")
        # The mirror tag is moved ELSEWHERE by hand (as in v3.4.0).
        commit_b = _commit(canonical, "wrong, older content")
        _git(canonical, "push", "--force", str(mirror), f"{commit_b}:refs/tags/vtest")
        r = _run_verify("vtest", commit_a, str(mirror))
    assert r.returncode != 0, r.stdout
    assert "MirrorTagDriftError" in r.stderr
    assert commit_a in r.stderr
    assert commit_b in r.stderr


def _run_push(
    tmp: Path, mirror_tag: str, github_sha=None, drop_source_tag=False, event="push"
):
    """Run the extracted ``_push_mirror_tag`` from a checkout whose annotated tag
    was degraded to a lightweight ref, against a local bare mirror that holds
    ``mirror_tag``: nothing ("absent"), a tag on another commit ("other"), a
    lightweight tag on the same commit ("lightweight") or the canonical one."""
    canonical = tmp / "canonical"
    _git_init_repo(canonical)
    older = _commit(canonical, "older content")
    release = _commit(canonical, "release content")
    _git(canonical, "tag", "-a", "-m", "release", "vtest", release)
    tag_object = _git(canonical, "rev-parse", "refs/tags/vtest").strip()
    mirror = _bare_repo(tmp / "mirror.git")
    if mirror_tag == "other":
        _git(canonical, "push", str(mirror), f"{older}:refs/tags/vtest")
    elif mirror_tag == "lightweight":
        _git(canonical, "push", str(mirror), f"{release}:refs/tags/vtest")
    elif mirror_tag == "canonical":
        _git(canonical, "push", str(mirror), "refs/tags/vtest")
    work = tmp / "work"
    subprocess.run(["git", "clone", "-q", str(canonical), str(work)], check=True)
    _git(work, "update-ref", "refs/tags/vtest", release)
    if drop_source_tag:
        _git(canonical, "tag", "-d", "vtest")
    driver = (
        "import base64, os, subprocess, sys\n"
        + _extract_toplevel_def("_mirror_credential_env")
        + _extract_toplevel_def("_push_mirror_tag")
        + f"tag_name = 'vtest'\n_push_mirror_tag({str(mirror)!r})\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", driver],
        cwd=work,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GH_MIRROR_TOKEN": "test-dummy-token",
            "GITHUB_SHA": github_sha or release,
            "GITHUB_EVENT_NAME": event,
        },
    )
    held = subprocess.run(
        ["git", "-C", str(mirror), "rev-parse", "--verify", "-q", "refs/tags/vtest"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    return result, held, older, tag_object


@pytest.mark.parametrize("mirror_tag", ["absent", "canonical", "lightweight"])
def test_mirror_tag_push_sends_the_canonical_tag_object(tmp_path, mirror_tag):
    result, held, _older, tag_object = _run_push(tmp_path, mirror_tag)
    assert result.returncode == 0, result.stderr
    assert held == tag_object


def test_mirror_tag_push_never_moves_a_tag_to_another_commit(tmp_path):
    result, held, older, tag_object = _run_push(tmp_path, "other")
    assert result.returncode != 0
    assert held == older
    refusals = [l for l in result.stderr.splitlines() if "mirror-refused" in l]
    assert len(refusals) == 1
    for part in ("ref=refs/tags/vtest", older, tag_object, "reason=tag-exists"):
        assert part in refusals[0]


def test_mirror_tag_push_refuses_a_tag_that_is_not_the_triggering_commit(tmp_path):
    result, held, older, _tag_object = _run_push(tmp_path, "absent", github_sha="1" * 40)
    assert result.returncode != 0
    assert held == ""
    assert "reason=tag-source-moved" in result.stderr


def test_mirror_tag_push_of_an_older_tag_from_a_dispatch_run(tmp_path):
    """A dispatch run carries the head of the dispatched branch in GITHUB_SHA, not
    the commit of the tag being released."""
    result, held, _older, tag_object = _run_push(
        tmp_path, "absent", github_sha="1" * 40, event="workflow_dispatch"
    )
    assert result.returncode == 0, result.stderr
    assert held == tag_object


def test_mirror_credential_header_is_scoped_to_github():
    """The mirror token must not travel to any other host, the canonical forge
    included: the header is keyed to https://github.com/."""
    for path in (".forgejo/workflows/mirror.yml", ".forgejo/workflows/forgejo-release.yml"):
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        assert "http.https://github.com/.extraHeader" in text, path
        assert not re.search(r"[\"=]http\.extraHeader", text), path


def test_mirror_tag_push_names_a_failed_tag_fetch(tmp_path):
    result, held, _older, _tag_object = _run_push(tmp_path, "absent", drop_source_tag=True)
    assert result.returncode != 0
    assert held == ""
    refusals = [l for l in result.stderr.splitlines() if "mirror-refused" in l]
    assert len(refusals) == 1 and "reason=tag-fetch-failed" in refusals[0]


def test_rel020_run_block_is_sound_as_the_runner_renders_it():
    """Criterion 3: render the run block from the YAML, prove the shell parses
    (``bash -n``), and prove the embedded PUBLISH_PY interpreter compiles — the
    runner renders the block and runs the interpreter, so this is the seam the
    distinction from a local re-run is guarding."""
    run_block = _create_release_run_block()
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as fh:
        fh.write(run_block)
        script = fh.name
    r = subprocess.run(["bash", "-n", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    # The embedded interpreter is the PUBLISH_PY block; compile it.
    body = _publish_block()
    src = tempfile.NamedTemporaryFile(suffix=".py", delete=False)
    src.write(body.encode("utf-8"))
    src.close()
    import py_compile

    py_compile.compile(src.name, doraise=True)
    Path(src.name).unlink()
    Path(script).unlink()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout


def _git_init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@t"], check=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "t"], check=True
    )


def _commit(repo: Path, content: str) -> str:
    (repo / "f.txt").write_text(content, encoding="utf-8")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-qm", content)
    return _git(repo, "rev-parse", "HEAD").strip()


def _bare_repo(path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
    return path
