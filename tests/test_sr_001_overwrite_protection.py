"""SR-001: no mirror push overwrites commits the source never had.

Real git against a local bare remote, no network. A destination branch is only
replaced when its tip is an ancestor of the new tip, or is exactly the previous
source tip (the webhook's ``before``, used as a lease). An existing tag is never
moved. Every refused ref is audited once, naming ref, destination and both SHAs.
"""

import asyncio
import subprocess
import warnings

import pytest

from ops_engine.config_loader import Destination, MirrorConfig, RepoConfig
from ops_engine.modules import mirror as mirror_module
from ops_engine.modules.mirror import MirrorHandler

URL = "https://github.com/exampleorg/app.git"
DEST = "dest=github:exampleorg/app"
ZERO = "0" * 40
MAIN = "refs/heads/main"


class World:
    """A source repository and one bare destination reached through ``URL``."""

    def __init__(self, tmp_path, monkeypatch):
        self.source = tmp_path / "source"
        self.dest = tmp_path / "dest.git"
        self.other = tmp_path / "other"
        self.source.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("init", "-q", "--bare", "-b", "main", str(self.dest), cwd=tmp_path)
        self.monkeypatch, self.urls = monkeypatch, []
        self.rewrite(URL)

    def rewrite(self, url):
        """Send ``url`` to the bare destination."""
        index = len(self.urls)
        self.urls.append(url)
        self.monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(self.urls)))
        self.monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", f"url.file://{self.dest}.insteadOf")
        self.monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", url)

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=cwd or self.source, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit(self, name, cwd=None):
        cwd = cwd or self.source
        (cwd / name).write_text(f"{name}\n")
        self.git("add", ".", cwd=cwd)
        self.git("commit", "-q", "-m", name, cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def seed(self, refspec=f"{MAIN}:{MAIN}"):
        self.git("push", "-q", str(self.dest), refspec)

    def foreign_commit(self, branch="main"):
        """Someone commits straight to the destination."""
        if not self.other.exists():
            self.git("clone", "-q", str(self.dest), str(self.other), cwd=self.source)
        self.git("fetch", "-q", "origin", cwd=self.other)
        self.git("checkout", "-q", "-B", branch, f"origin/{branch}", cwd=self.other)
        sha = self.commit(f"foreign-{branch}", cwd=self.other)
        self.git("push", "-q", "origin", branch, cwd=self.other)
        return sha

    def tip(self, ref=MAIN):
        return self.git("rev-parse", ref, cwd=self.dest)

    def exists(self, ref):
        return bool(self.git("for-each-ref", ref, cwd=self.dest))

    def destinations(self, **extra):
        return [
            Destination(
                forge="github", repo="exampleorg/app", role="mirror",
                visibility="private", **extra,
            )
        ]

    def event(self, ref, after, before=ZERO, **kw):
        audit = []
        asyncio.run(
            MirrorHandler.push_event(
                {"event_type": "push", "raw": {"ref": ref, "after": after, "before": before}},
                self.destinations(), repo_dir=str(self.source), audit=audit, **kw,
            )
        )
        return audit

    def sync(self, **extra):
        audit = []
        asyncio.run(
            MirrorHandler.sync_state(
                f"file://{self.source}", self.destinations(**extra), audit=audit
            )
        )
        return audit


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def _refusals(audit):
    return [l for l in audit if l.startswith(("mirror-refused", "mirror-ahead-kept"))]


def _assert_one_refusal(audit, ref, source_sha, dest_sha):
    refused = _refusals(audit)
    assert len(refused) == 1, audit
    line = refused[0]
    assert f"ref={ref} " in line and f"{DEST} " in line
    assert source_sha in line and dest_sha in line
    assert [l for l in audit if f"ref={ref} " in l] == refused


# -- criterion 1: a foreign commit survives both paths ------------------------


@pytest.mark.parametrize("source_moved", [True, False], ids=["diverged", "ahead"])
def test_event_push_keeps_a_foreign_commit(world, source_moved):
    base = world.commit("a")
    world.seed()
    foreign = world.foreign_commit()
    new = world.commit("b") if source_moved else base
    audit = world.event(MAIN, new, before=base if source_moved else ZERO)
    assert world.tip() == foreign
    _assert_one_refusal(audit, MAIN, new, foreign)
    assert not any(l.startswith("mirror-push") for l in audit)


def test_full_sync_keeps_a_foreign_commit_on_a_diverged_branch(world):
    world.commit("a")
    world.seed()
    foreign = world.foreign_commit()
    new = world.commit("b")
    audit = world.sync()
    assert world.tip() == foreign
    _assert_one_refusal(audit, MAIN, new, foreign)


def test_full_sync_keeps_a_foreign_commit_on_an_ahead_branch(world):
    base = world.commit("a")
    world.seed()
    foreign = world.foreign_commit()
    audit = world.sync()
    assert world.tip() == foreign
    _assert_one_refusal(audit, MAIN, base, foreign)


def test_full_sync_still_mirrors_the_other_refs_beside_a_refused_one(world):
    world.commit("a")
    world.seed()
    world.git("branch", "feature")
    world.git("push", "-q", str(world.dest), "feature")
    foreign = world.foreign_commit()
    world.commit("b")
    world.git("checkout", "-q", "feature")
    feature = world.commit("f")
    world.git("tag", "v1")
    world.git("branch", "fresh")
    audit = world.sync()
    assert world.tip() == foreign
    assert world.tip("refs/heads/feature") == feature
    assert world.tip("refs/heads/fresh") == feature
    assert world.tip("refs/tags/v1") == feature
    assert any(l.startswith("mirror-state-push") and l.endswith("exit=0") for l in audit)


def test_event_push_fast_forwards_and_creates(world):
    base = world.commit("a")
    audit = world.event(MAIN, base)
    assert world.tip() == base and audit[-1].endswith("exit=0")
    new = world.commit("b")
    audit = world.event(MAIN, new, before=base)
    assert world.tip() == new and audit[-1].endswith("exit=0")


def test_event_push_accepts_a_destination_that_is_behind_by_more_than_one_push(world):
    world.commit("a")
    world.seed()
    middle = world.commit("b")
    new = world.commit("c")
    audit = world.event(MAIN, new, before=middle)
    assert world.tip() == new and not _refusals(audit)


# -- criterion 2: a rebased source branch still mirrors -----------------------


def _rebase(world):
    """Source main: a -> b, mirrored, then rewritten to a -> c."""
    base = world.commit("a")
    old = world.commit("b")
    world.seed()
    world.git("reset", "-q", "--hard", base)
    return old, world.commit("c")


def test_rebased_branch_mirrors_when_the_destination_holds_the_previous_tip(world):
    old, new = _rebase(world)
    audit = world.event(MAIN, new, before=old)
    assert world.tip() == new
    assert audit[-1].startswith("mirror-push") and audit[-1].endswith("exit=0")


def test_rebased_branch_is_refused_when_the_destination_moved_past_the_previous_tip(world):
    old, new = _rebase(world)
    foreign = world.foreign_commit()
    audit = world.event(MAIN, new, before=old)
    assert world.tip() == foreign
    _assert_one_refusal(audit, MAIN, new, foreign)


def test_the_previous_tip_is_a_lease_a_commit_landing_before_the_push_survives(world):
    old, new = _rebase(world)
    landed = []

    async def runner(argv, cwd):
        if argv[1] == "push" and not landed:
            landed.append(world.foreign_commit())
        return await mirror_module._run_git(argv, cwd)

    audit = world.event(MAIN, new, before=old, runner=runner)
    assert world.tip() == landed[0]
    assert audit[-1].startswith("mirror-push") and not audit[-1].endswith("exit=0")


# -- criterion 3: one audit line per refusal; an existing tag never moves -----


@pytest.mark.parametrize("path", ["event", "sync"])
@pytest.mark.parametrize("annotated", [False, True], ids=["lightweight", "annotated"])
def test_an_existing_tag_with_another_sha_is_refused(world, path, annotated):
    world.commit("a")
    tag_args = ["-a", "-m", "t"] if annotated else []
    world.git("tag", *tag_args, "v1")
    world.seed("refs/tags/v1:refs/tags/v1")
    held = world.tip("refs/tags/v1")
    new_commit = world.commit("b")  # a descendant: a tag still does not move
    world.git("tag", "-f", *tag_args, "v1")
    new = world.git("rev-parse", "refs/tags/v1")
    if path == "event":
        audit = world.event("refs/tags/v1", new, before=held)
    else:
        audit = world.sync()
        assert world.tip() == new_commit
    assert world.tip("refs/tags/v1") == held
    _assert_one_refusal(audit, "refs/tags/v1", new, held)


def test_an_unchanged_tag_is_not_a_refusal(world):
    world.commit("a")
    world.git("tag", "-a", "-m", "t", "v1")
    tag = world.git("rev-parse", "refs/tags/v1")
    assert world.event("refs/tags/v1", tag)[-1].endswith("exit=0")
    assert not _refusals(world.event("refs/tags/v1", tag))
    assert not _refusals(world.sync())
    assert world.tip("refs/tags/v1") == tag


def test_event_push_to_an_unreadable_destination_writes_nothing(world):
    sha = world.commit("a")
    calls = []

    async def runner(argv, cwd):
        calls.append(argv[1])
        return (128, "") if argv[1] == "ls-remote" else (0, "")

    audit = world.event(MAIN, sha, runner=runner)
    assert "push" not in calls
    assert len(audit) == 1 and "reason=destination-unreadable" in audit[0]


def test_the_destination_is_read_with_the_push_credential(monkeypatch):
    seen = []

    async def fake_git(argv, cwd, *, env=None):
        seen.append((argv[1], bool(env)))
        return 0, ""

    monkeypatch.setattr(mirror_module, "_run_git", fake_git)
    asyncio.run(
        MirrorHandler.push_event(
            {"event_type": "push", "raw": {"ref": MAIN, "after": "a" * 40}},
            [Destination(forge="github", repo="o/r", visibility="private")],
            repo_dir="/x",
            credentials={"github": "test-token"},
        )
    )
    assert seen == [("ls-remote", True), ("push", True)]


# -- overwrite_ahead is removed: no configuration rewinds a destination --------


def test_a_config_with_overwrite_ahead_loads_warns_and_rewinds_nothing(world):
    world.commit("a")
    world.seed()
    foreign = world.foreign_commit()
    with pytest.warns(FutureWarning, match="overwrite_ahead"):
        audit = world.sync(overwrite_ahead=True)
    assert world.tip() == foreign
    assert len(_refusals(audit)) == 1


def test_the_removed_key_is_not_a_field_and_only_its_presence_warns():
    with pytest.warns(FutureWarning, match="overwrite_ahead"):
        config = RepoConfig.model_validate(
            {"destinations": [{"repo": "o/r", "visibility": "private", "overwrite_ahead": True}]}
        )
    assert "overwrite_ahead" not in Destination.model_fields
    assert not hasattr(config.destinations[0], "overwrite_ahead")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        Destination(repo="o/r")


# -- one repository declared twice: public or undeclared wins ------------------


PLANNING = [".planning/**"]


def _declared(visibility, role="mirror", repo="exampleorg/app"):
    return Destination(forge="github", repo=repo, role=role, visibility=visibility)


def _commit_planning(world):
    (world.source / ".planning").mkdir()
    return world.commit(".planning/plan.md")


def _write(world, path, dests, sha):
    audit = []
    event = {"event_type": "push", "repo": "exampleorg/app", "raw": {"ref": MAIN, "after": sha}}
    kwargs = dict(audit=audit, candidate_globs=PLANNING)
    if path == "sync":
        call = MirrorHandler.sync_state(f"file://{world.source}", dests, **kwargs)
    elif path == "event":
        call = MirrorHandler.push_event(event, dests, repo_dir=str(world.source), **kwargs)
    else:
        call = MirrorHandler.process_event(
            None, event, MirrorConfig(enabled=True),
            destinations=dests, repo_dir=str(world.source), **kwargs,
        )
    asyncio.run(call)
    return audit


@pytest.mark.parametrize("path", ["event", "sync", "process"])
@pytest.mark.parametrize("private_first", [True, False])
@pytest.mark.parametrize(
    "other",
    [("public", "mirror"), ("public", "release"), ("", "release")],
    ids=["public-mirror", "public-release", "undeclared-release"],
)
def test_a_private_duplicate_does_not_open_the_gate(world, path, private_first, other):
    sha = _commit_planning(world)
    # Forges match owner and name without regard to case.
    dests = [_declared("private"), _declared(*other, repo="ExampleOrg/App")]
    if not private_first:
        dests.reverse()
    # Both spellings must reach the one bare repository.
    world.rewrite("https://github.com/ExampleOrg/App.git")
    audit = _write(world, path, dests, sha)
    assert not world.exists(MAIN)
    assert audit and all(l.startswith("mirror-refused") for l in audit)


def test_a_private_declaration_of_another_repository_is_unaffected(world):
    sha = _commit_planning(world)
    audit = _write(
        world, "event", [_declared("private"), _declared("public", "release", "exampleorg/other")], sha
    )
    assert world.tip() == sha and audit[-1].endswith("exit=0")


def test_the_verify_path_writes_nothing_even_with_duplicates(world):
    sha = _commit_planning(world)
    calls = []

    class Mirror:
        async def get_latest_commit_sha(self, repo, branch):
            return sha

    async def runner(argv, cwd):
        calls.append(argv)
        return 0, ""

    asyncio.run(
        MirrorHandler.process_event(
            Mirror(),
            {"event_type": "push", "repo": "exampleorg/app", "raw": {"ref": MAIN, "after": sha}},
            MirrorConfig(enabled=True, mirror_url="exampleorg/app", max_drift_seconds=0),
            destinations=[_declared("private"), _declared("public")],
            repo_dir=str(world.source),
            runner=runner,
        )
    )
    assert calls == []


# -- the same repository is the same remote URL, whatever the forge is called --


SAME_REMOTE = {
    "gitlab-name": dict(forge="gitlab", host="github.com"),
    "forgejo-name": dict(forge="forgejo", host="github.com"),
    "host-case": dict(forge="forgejo", host="GitHub.COM"),
    "default-port": dict(forge="forgejo", host="github.com:443"),
    "empty-port": dict(forge="forgejo", host="github.com:"),
    "trailing-dot": dict(forge="forgejo", host="github.com."),
    "dot-and-port": dict(forge="forgejo", host="github.com.:443"),
    "userinfo": dict(forge="forgejo", host="git@github.com"),
    "owner-in-host": dict(forge="forgejo", host="github.com/exampleorg", repo="app"),
    "git-suffix": dict(forge="forgejo", host="github.com", repo="ExampleOrg/App.git"),
    "trailing-slash": dict(forge="forgejo", host="github.com", repo="exampleorg/app/"),
    "double-slash": dict(forge="forgejo", host="github.com", repo="exampleorg//app"),
    "dot-segment": dict(forge="forgejo", host="github.com", repo="exampleorg/x/../app"),
}


@pytest.mark.parametrize("path", ["event", "sync"])
@pytest.mark.parametrize("spelling", list(SAME_REMOTE))
def test_another_spelling_of_the_remote_does_not_open_the_gate(world, monkeypatch, path, spelling):
    sha = _commit_planning(world)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")  # never the network
    fields = {"repo": "exampleorg/app", **SAME_REMOTE[spelling]}
    world.rewrite(f"https://{fields['host']}/{fields['repo']}.git")
    dests = [_declared("public"), Destination(role="mirror", visibility="private", **fields)]
    audit = _write(world, path, dests, sha)
    assert not world.exists(MAIN), audit
    assert audit and all(l.startswith("mirror-refused") for l in audit)


@pytest.mark.parametrize("host", ["git.example.org", "github.com:8443", "github.com.example.org"])
def test_the_same_name_on_another_host_is_another_repository(world, host):
    sha = _commit_planning(world)
    world.rewrite(f"https://{host}/exampleorg/app.git")
    private = Destination(forge="github", host=host, repo="exampleorg/app", visibility="private")
    audit = _write(world, "event", [_declared("public", "release"), private], sha)
    assert world.tip() == sha and audit[-1].endswith("exit=0")
