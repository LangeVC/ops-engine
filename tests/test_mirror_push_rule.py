"""OF-049: one mirror rule in the engine.

The engine decides from the repository configuration what a push event mirrors:
only ``role: mirror`` destinations declared ``visibility: private``; no mirror
block means enabled; ``mirror.enabled`` false means nothing; branch and tag
pushes alike; public or undeclared destinations never. A layover supplies only
the synced ``repo_dir`` and the credentials.

Two public entry points:

- ``mirror_push_destinations(repo_config)`` answers which destinations a push
  mirrors (an empty list means nothing to sync, so a layover knows when to
  sync);
- ``push_repo_event(repo_config, event, ...)`` runs the rule for a push event
  and pushes the triggering ref to exactly those destinations.

These tests are red on the 3.8.2 base (the two names do not exist) and green
after the fix. Real git, local bare repositories, no network.
"""

import asyncio
import os
import subprocess

import pytest

try:
    from ops_engine import mirror_push_destinations, push_repo_event
except ImportError:  # red on the 3.8.2 base: the two entry points do not exist yet
    mirror_push_destinations = None
    push_repo_event = None

from ops_engine.config_loader import Destination, MirrorConfig, RepoConfig

SHA = "a" * 40


def _private():
    return Destination(forge="github", repo="LangeVC/priv", role="mirror", visibility="private")


def _public():
    return Destination(forge="github", repo="LangeVC/pub", role="mirror", visibility="public")


def _release():
    return Destination(forge="github", repo="LangeVC/rel", role="release", visibility="private")


def _replica():
    return Destination(forge="github", repo="LangeVC/rep", role="replica", visibility="")


# ── mirror_push_destinations: the rule, as a pure query ──────────────────────


def test_entry_points_exist_on_the_public_surface():
    assert callable(mirror_push_destinations), (
        "mirror_push_destinations must be exported by ops_engine (OF-049)"
    )
    assert callable(push_repo_event), (
        "push_repo_event must be exported by ops_engine (OF-049)"
    )


def test_returns_only_private_mirror_destinations():
    cfg = RepoConfig(
        destinations=[_private(), _public(), _release(), _replica()],
        visibility_candidate_globs=["docs/**"],
    )
    assert mirror_push_destinations(cfg) == [_private()]


def test_no_mirror_block_means_enabled():
    cfg = RepoConfig(destinations=[_private()])
    assert mirror_push_destinations(cfg) == [_private()]


def test_mirror_enabled_false_means_nothing():
    cfg = RepoConfig(destinations=[_private()], mirror=MirrorConfig(enabled=False))
    assert mirror_push_destinations(cfg) == []


def test_mirror_enabled_true_pushes_the_private_destination():
    cfg = RepoConfig(destinations=[_private()], mirror=MirrorConfig(enabled=True))
    assert mirror_push_destinations(cfg) == [_private()]


def _alias(visibility="private", enabled=True):
    return RepoConfig(
        mirror=MirrorConfig(enabled=enabled, github="LangeVC/alias", visibility=visibility),
        visibility_candidate_globs=["docs/**"],
    )


def test_deprecated_mirror_alias_is_resolved_like_a_destination():
    assert [(d.forge, d.repo) for d in mirror_push_destinations(_alias())] == [
        ("github", "LangeVC/alias")
    ]


def test_deprecated_alias_obeys_visibility_and_enabled():
    assert mirror_push_destinations(_alias(visibility="public")) == []
    assert mirror_push_destinations(_alias(enabled=False)) == []


def test_push_reaches_a_destination_declared_by_the_deprecated_alias():
    runner, audit = Runner(), []
    _run(_alias(), _event(), runner, audit)
    assert [argv[2] for argv, _ in _pushes(runner)] == ["https://github.com/LangeVC/alias.git"]


def test_empty_configuration_means_nothing_to_sync():
    assert mirror_push_destinations(RepoConfig()) == []


def test_public_destination_alone_means_nothing_to_sync():
    cfg = RepoConfig(destinations=[_public()], visibility_candidate_globs=["docs/**"])
    assert mirror_push_destinations(cfg) == []


# ── push_repo_event: the rule applied to a push event ────────────────────────


class Runner:
    def __init__(self, codes=None):
        self.calls = []
        self.codes = codes or {}

    async def __call__(self, argv, cwd):
        self.calls.append((list(argv), cwd))
        return self.codes.get(argv[-1], 0), ""


def _pushes(runner):
    return [(argv, cwd) for argv, cwd in runner.calls if argv[1] == "push"]


def _event(ref="refs/heads/feature-x", after=SHA):
    return {
        "event_type": "push",
        "repo": "langevc/ops-engine",
        "raw": {"ref": ref, "after": after},
    }


def _run(cfg, event, runner, audit, repo_dir="/work/repo"):
    return asyncio.run(
        push_repo_event(
            cfg, event, repo_dir=repo_dir, runner=runner, audit=audit
        )
    )


def test_pushes_a_branch_to_the_private_destination():
    cfg = RepoConfig(destinations=[_private()])
    runner, audit = Runner(), []
    lines = _run(cfg, _event(), runner, audit)
    assert len(_pushes(runner)) == 1
    argv, cwd = _pushes(runner)[0]
    assert cwd == "/work/repo"
    assert argv[:2] == ["git", "push"]
    assert argv[2] == "https://github.com/LangeVC/priv.git"
    assert argv[-1] == f"{SHA}:refs/heads/feature-x"
    assert any("exit=0" in l for l in lines)
    assert audit == lines


def test_pushes_a_tag_as_itself():
    cfg = RepoConfig(destinations=[_private()])
    runner, audit = Runner(), []
    _run(cfg, _event(ref="refs/tags/v1.2.3"), runner, audit)
    assert _pushes(runner)[0][0][-1] == f"{SHA}:refs/tags/v1.2.3"


def test_never_pushes_public_release_or_replica_destinations():
    cfg = RepoConfig(
        destinations=[_private(), _public(), _release(), _replica()],
        visibility_candidate_globs=["docs/**"],
    )
    runner, audit = Runner(), []
    _run(cfg, _event(), runner, audit)
    assert len(_pushes(runner)) == 1
    assert {argv[2] for argv, _ in runner.calls} == {"https://github.com/LangeVC/priv.git"}


def test_nothing_to_push_makes_no_git_call():
    cfg = RepoConfig(destinations=[_public()], visibility_candidate_globs=["docs/**"])
    runner, audit = Runner(), []
    lines = _run(cfg, _event(), runner, audit)
    assert runner.calls == []
    assert lines == []
    assert audit == []


def test_mirror_disabled_makes_no_git_call():
    cfg = RepoConfig(destinations=[_private()], mirror=MirrorConfig(enabled=False))
    runner, audit = Runner(), []
    lines = _run(cfg, _event(), runner, audit)
    assert runner.calls == []
    assert lines == []


def test_non_push_event_pushes_nothing():
    cfg = RepoConfig(destinations=[_private()])
    runner, audit = Runner(), []
    ev = _event()
    ev["event_type"] = "issues"
    lines = _run(cfg, ev, runner, audit)
    assert runner.calls == []
    assert lines == []


# ── real git: the triggering ref reaches the private bare remote ─────────────


def _git(cwd, *args, env=None):
    subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True,
        env={**os.environ, **(env or {})},
    )


def _has_ref(bare, ref):
    return subprocess.run(
        ["git", "rev-parse", "--verify", "-q", ref], cwd=bare, capture_output=True
    ).returncode == 0


def test_real_git_branch_and_tag_reach_the_private_destination(tmp_path, monkeypatch):
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "a.txt").write_text("a\n")
    _git(work, "add", ".")
    _git(work, *ident, "commit", "-q", "-m", "base")
    bare = tmp_path / "priv.git"
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.file://{bare}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/LangeVC/priv.git")

    cfg = RepoConfig(destinations=[_private()])

    # branch push
    _git(work, "checkout", "-q", "-b", "feature")
    (work / "b.txt").write_text("b\n")
    _git(work, "add", ".")
    _git(work, *ident, "commit", "-q", "-m", "b")
    branch_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    asyncio.run(
        push_repo_event(
            cfg,
            {"event_type": "push", "repo": "langevc/ops-engine",
             "raw": {"ref": "refs/heads/feature", "after": branch_sha}},
            repo_dir=str(work),
        )
    )
    assert _has_ref(bare, "refs/heads/feature")

    # tag push
    _git(work, *ident, "tag", "-a", "v1.2.3", "-m", "v1.2.3")
    tag_sha = subprocess.run(
        ["git", "rev-parse", "v1.2.3"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    asyncio.run(
        push_repo_event(
            cfg,
            {"event_type": "push", "repo": "langevc/ops-engine",
             "raw": {"ref": "refs/tags/v1.2.3", "after": tag_sha}},
            repo_dir=str(work),
        )
    )
    assert _has_ref(bare, "refs/tags/v1.2.3")


# ── one repository declared twice: public or undeclared wins ─────────────────


@pytest.mark.parametrize(
    "visibility, role", [("public", "mirror"), ("public", "release"), ("", "release"), ("", "replica")]
)
def test_a_public_or_undeclared_duplicate_stops_the_private_alias(visibility, role):
    cfg = RepoConfig(
        destinations=[
            Destination(forge="github", repo="langevc/Alias", role=role, visibility=visibility)
        ],
        mirror=MirrorConfig(enabled=True, github="LangeVC/alias", visibility="private"),
        visibility_candidate_globs=["docs/**"],
    )
    assert mirror_push_destinations(cfg) == []
    runner, audit = Runner(), []
    assert _run(cfg, _event(), runner, audit) == []
    assert runner.calls == []


def test_a_public_alias_stops_the_private_destination():
    cfg = RepoConfig(
        destinations=[_private()],
        mirror=MirrorConfig(enabled=True, github="LangeVC/priv", visibility="public"),
        visibility_candidate_globs=["docs/**"],
    )
    assert mirror_push_destinations(cfg) == []


def _hosted(forge, visibility, role="mirror", host="", repo="o/app"):
    return Destination(forge=forge, host=host, repo=repo, role=role, visibility=visibility)


def test_a_private_entry_under_another_forge_name_stops_at_the_public_declaration():
    cfg = RepoConfig(
        destinations=[
            _hosted("github", "public", role="release"),
            _hosted("gitlab", "private", host="github.com"),
        ],
        visibility_candidate_globs=["docs/**"],
    )
    assert mirror_push_destinations(cfg) == []


def test_a_declaration_without_a_host_still_counts_for_its_forge():
    cfg = RepoConfig(
        destinations=[
            _hosted("forgejo", "public", role="release"),
            _hosted("forgejo", "private", host="git.example.org"),
        ],
    )
    assert mirror_push_destinations(cfg) == []
