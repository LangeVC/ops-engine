"""RN-002: the ops-engine mirror workflow skips renovate branches.

The push step is extracted verbatim from ``.forgejo/workflows/mirror.yml`` and
run for real against a local bare repository; the GitHub remote URL is routed
to that bare repository with ``url.<base>.insteadOf``, so no test touches the
network. A push of ``refs/heads/renovate/x`` must not create that ref on the
remote, while ``main``, another branch and a ``v*`` tag must still be
mirrored exactly as before.
"""

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MIRROR = REPO_ROOT / ".forgejo" / "workflows" / "mirror.yml"


def _mirror_run_script() -> str:
    """The shell body of mirror.yml's "Push to GitHub mirror" step.

    In the file the body is indented as a YAML block scalar; CI decodes it to
    column 0. Dedent the extracted body the same way before running it.
    """
    lines = MIRROR.read_text(encoding="utf-8").splitlines()
    step = next(
        i for i, ln in enumerate(lines) if ln.strip() == "- name: Push to GitHub mirror"
    )
    run = next(
        i for i in range(step, len(lines)) if lines[i].strip() == "run: |"
    )
    run_indent = len(lines[run]) - len(lines[run].lstrip(" "))
    body = []
    for ln in lines[run + 1:]:
        if ln.strip() and len(ln) - len(ln.lstrip(" ")) <= run_indent:
            break
        body.append(ln)
    pad = min(len(ln) - len(ln.lstrip(" ")) for ln in body if ln.strip())
    return "\n".join(ln[pad:] if ln.strip() else ln for ln in body)


def _git(*argv: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", *argv], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def world(tmp_path: Path):
    """A checkout with main, feature, renovate/x and an annotated v* tag, plus a
    local bare repository standing in for the GitHub mirror."""
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    work = tmp_path / "work"
    work.mkdir()
    remote = tmp_path / "mirror.git"
    _git("init", "-q", "--bare", str(remote))
    _git("init", "-q", "-b", "main", cwd=work)
    (work / "a.txt").write_text("a\n")
    _git("add", ".", cwd=work)
    _git(*ident, "commit", "-q", "-m", "a", cwd=work)
    _git("checkout", "-q", "-b", "feature", cwd=work)
    (work / "b.txt").write_text("b\n")
    _git("add", ".", cwd=work)
    _git(*ident, "commit", "-q", "-m", "b", cwd=work)
    _git("checkout", "-q", "-b", "renovate/x", "main", cwd=work)
    (work / "c.txt").write_text("c\n")
    _git("add", ".", cwd=work)
    _git(*ident, "commit", "-q", "-m", "c", cwd=work)
    _git(*ident, "tag", "-a", "v1.2.3", "-m", "v1.2.3", "main", cwd=work)
    (work / ".ops.yaml").write_text(
        (REPO_ROOT / ".ops.yaml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    # The checkout's origin: a tag push takes the tag object from it.
    _git("remote", "add", "origin", str(work), cwd=work)
    # The workflow resolves the GitHub destination from .ops.yaml and pushes to
    # https://github.com/LangeVC/ops-engine.git; send that to the bare repo.
    _git(
        "config",
        f"url.{remote.as_uri()}.insteadOf",
        "https://github.com/LangeVC/ops-engine.git",
        cwd=work,
    )
    return work, remote


def _has_ref(bare: Path, ref: str) -> bool:
    return (
        subprocess.run(
            ["git", "rev-parse", "--verify", "-q", ref],
            cwd=bare,
            capture_output=True,
        ).returncode
        == 0
    )


def _run_mirror(work: Path, ref: str) -> subprocess.CompletedProcess:
    sha = _git("rev-parse", ref + "^{commit}", cwd=work)
    env = {
        **os.environ,
        "GITHUB_REF": ref,
        "GITHUB_SHA": sha,
        "GITHUB_EVENT_NAME": "push",
        "GH_MIRROR_TOKEN": "test-token",
    }
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", _mirror_run_script()],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
    )


def test_renovate_branch_is_not_pushed(world):
    work, remote = world
    result = _run_mirror(work, "refs/heads/renovate/x")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not _has_ref(remote, "refs/heads/renovate/x")


def test_main_other_branch_and_v_tag_are_still_pushed(world):
    work, remote = world
    for ref in ("refs/heads/main", "refs/heads/feature", "refs/tags/v1.2.3"):
        result = _run_mirror(work, ref)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _has_ref(remote, ref), f"{ref} was not mirrored"
        assert _git("rev-parse", ref, cwd=remote) == _git("rev-parse", ref, cwd=work)
