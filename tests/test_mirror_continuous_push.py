"""OF-003: the push event pushes the mirror from its destinations.

The fleet's only mirror call site is ``MirrorHandler.process_event``, and on the
base it is verify-only (it returns at the ``mirror_url`` check and never pushes),
so a planning repository whose push is processed there never reaches GitHub.

The decided design (LVC-293) is that the engine pushes the mirror from the
``destinations`` configuration, with the visibility gate keyed on the
destination's declared visibility. These tests plant a planning file on a branch
and drive ``process_event`` against local bare remotes (no network):

- a private destination receives the planted branch;
- a public destination refuses it and names the offending path;
- a destination whose visibility is unknown is refused before any push (fail
  closed), while the private destination in the same list still receives it.

Real git, local bare repositories, no network.
"""

import asyncio
import os
import subprocess

import pytest

from ops_engine.config_loader import Destination, MirrorConfig
from ops_engine.modules.mirror import MirrorHandler

GLOBS = [".skillweave/**", "**/prd*.json"]


class _Forge:
    """A minimal adapter; the push path never calls it."""

    async def get_latest_commit_sha(self, repo, branch):
        raise AssertionError("the push path must not call the adapter")


def _git(cwd, *args, env=None):
    subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True,
        env={**os.environ, **(env or {})},
    )


def _has_ref(bare, ref):
    return subprocess.run(
        ["git", "rev-parse", "--verify", "-q", ref], cwd=bare, capture_output=True
    ).returncode == 0


def _objects(bare):
    return subprocess.run(
        ["git", "rev-list", "--all", "--objects"], cwd=bare,
        capture_output=True, text=True, check=True,
    ).stdout


@pytest.fixture
def world(tmp_path, monkeypatch):
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "a.txt").write_text("a\n")
    _git(work, "add", ".")
    _git(work, *ident, "commit", "-q", "-m", "base")
    _git(work, "checkout", "-q", "-b", "plan")
    (work / ".skillweave").mkdir()
    (work / ".skillweave" / "prd.json").write_text(
        '{"projectName": "Ship the continuous planning mirror"}\n'
    )
    _git(work, "add", ".")
    _git(work, *ident, "commit", "-q", "-m", "plan")
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    priv, pub = tmp_path / "priv.git", tmp_path / "pub.git"
    for bare in (priv, pub):
        _git(tmp_path, "init", "-q", "--bare", str(bare))
    rewrites = {
        "https://github.com/LangeVC/priv.git": f"file://{priv}",
        "https://github.com/LangeVC/pub.git": f"file://{pub}",
    }
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(rewrites)))
    for i, (url, local) in enumerate(rewrites.items()):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", f"url.{local}.insteadOf")
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", url)
    return work, priv, pub, sha


def _process(work, sha, dests, audit, globs=GLOBS):
    event = {
        "event_type": "push",
        "repo": "langevc/lvc-planning",
        "raw": {"ref": "refs/heads/plan", "after": sha, "before": "0" * 40},
    }
    return asyncio.run(
        MirrorHandler.process_event(
            _Forge(), event, MirrorConfig(enabled=True),
            destinations=dests, repo_dir=str(work), audit=audit,
            candidate_globs=globs,
        )
    )


def _priv():
    return Destination(forge="github", repo="LangeVC/priv", role="mirror", visibility="private")


def _pub():
    return Destination(forge="github", repo="LangeVC/pub", role="mirror", visibility="public")


def test_planted_planning_file_reaches_a_private_destination(world):
    work, priv, pub, sha = world
    audit = []
    lines = _process(work, sha, [_priv()], audit)
    assert _has_ref(priv, "refs/heads/plan")
    assert "prd.json" in _objects(priv)
    assert not any(l.startswith("mirror-refused") for l in lines)
    assert any(l.startswith("mirror-push") and "dest=github:LangeVC/priv" in l for l in lines)
    assert audit == lines


def test_the_same_planted_file_is_refused_for_a_public_destination(world):
    work, priv, pub, sha = world
    audit = []
    lines = _process(work, sha, [_pub()], audit)
    assert not _has_ref(pub, "refs/heads/plan")
    refused = [l for l in lines if l.startswith("mirror-refused")]
    assert len(refused) == 1
    assert "dest=github:LangeVC/pub" in refused[0]
    assert ".skillweave/prd.json" in refused[0]
    assert audit == lines


def test_unknown_visibility_is_refused_fail_closed_while_private_still_receives(world):
    work, priv, pub, sha = world
    unknown = Destination(forge="github", repo="LangeVC/pub", role="mirror", visibility="")
    audit = []
    lines = _process(work, sha, [unknown, _priv()], audit)
    assert not _has_ref(pub, "refs/heads/plan")
    assert _has_ref(priv, "refs/heads/plan")
    refused = [l for l in lines if l.startswith("mirror-refused")]
    assert any("reason=visibility-undeclared" in l for l in refused)
    assert any("dest=github:LangeVC/priv" in l and "exit=0" in l for l in lines)
    assert audit == lines
