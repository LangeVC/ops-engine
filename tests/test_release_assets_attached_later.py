"""The tag-push release path must not fail files the repository attaches later.

A tag push starts two publishers: the engine creates the release object, and the
repository's release workflow builds the declared files and attaches them with
``ops-engine-release-attach`` some seconds later. The engine's run builds
nothing, so a declared file it cannot find is on its way, not lost: it is
pending until the deadline, and the release reconcile reports it once the
deadline has passed.
"""

import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from ops_engine.config_loader import OpsEngineConfig, ReconcileConfig, ReleaseConfig
from ops_engine.modules import release as release_module
from ops_engine.modules.reconcile import ReconcileHandler
from ops_engine.modules.release import (
    ReleaseContext,
    ReleaseHandler,
    TagIdentitySpec,
)

REPO = "exampleorg/engine"
TAG = "v1.2.3"
CHANGELOG = "# Changes\n\n## v1.2.3\n\n- Faster start.\n"
FILES = ["engine-1.2.3.tar.gz", "SHA256SUMS"]
DESTINATIONS = """\
destinations:
  - {forge: forgejo, repo: exampleorg/engine, role: release, credential_variable: FORGEJO_TOKEN}
  - {forge: github, repo: exampleorg/engine, role: release, visibility: public, credential_variable: GITHUB_TOKEN}
"""
PLAIN = DESTINATIONS + """\
release:
  enabled: true
  assets:
    - {type: github_release_tarball, name: "engine-<version>.tar.gz"}
    - {type: github_release_tarball, name: "SHA256SUMS"}
"""
# The same files declared through a manifest, with a repository deadline.
MANIFEST = DESTINATIONS + """\
release:
  enabled: true
  manifest:
    deadline_minutes: 30
    assets:
      - {type: github_release_tarball, name: "engine-<version>.tar.gz", producer: forgejo, destinations: ["forgejo:exampleorg/engine", "github:exampleorg/engine"]}
      - {type: github_release_tarball, name: "SHA256SUMS", producer: forgejo, destinations: ["forgejo:exampleorg/engine", "github:exampleorg/engine"]}
"""
CONFIG = ReleaseConfig(enabled=True, trigger="tag_push", tag_pattern="v*")
SINCE = ReconcileConfig(since="v1.0.0")


class Forge:
    """One destination: a release object whose assets can appear later."""

    def __init__(self):
        self.release = None
        self.assets: list[dict] = []
        self.adapter = AsyncMock()
        self.adapter.release_exists = AsyncMock(side_effect=self._exists)
        self.adapter.create_release = AsyncMock(side_effect=self._create)
        self.adapter.find_release = AsyncMock(side_effect=self._find)
        self.adapter.list_release_assets = AsyncMock(side_effect=self._list)

    async def _exists(self, repo, tag):
        return self.release is not None

    async def _create(self, *args, **kwargs):
        # GitHub's ``created_at`` is the date of the tagged commit, which can be
        # days old; ``published_at`` is when the release appeared.
        self.release = {
            "id": 7,
            "created_at": _ago(minutes=3 * 24 * 60),
            "published_at": _ago(minutes=0),
        }
        return self.release

    async def _find(self, repo, tag):
        return self.release

    async def _list(self, repo, release_id):
        return list(self.assets)

    def attach(self, *names):
        self.assets += [{"name": name} for name in names]

    def age(self, *, minutes):
        self.release["published_at"] = _ago(minutes=minutes)


def _ago(*, minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _setup(tmp_path, monkeypatch, ops_yaml):
    source = AsyncMock()
    source.list_tags = AsyncMock(return_value={TAG: "a" * 40})

    async def get_file_content(repo, path, ref="main"):
        return {"CHANGELOG.md": CHANGELOG, ".ops.yaml": ops_yaml}[path]

    source.get_file_content = get_file_content
    forges = [Forge(), Forge()]
    (tmp_path / "dist").mkdir()
    monkeypatch.setattr(release_module, "push_canonical_tag", AsyncMock())
    context = ReleaseContext(
        ops_config=OpsEngineConfig.load(
            {"orgs": {"exampleorg": {"repositories": {"engine": {}}}}}
        ),
        artifact_dir=tmp_path / "dist",
        identity=TagIdentitySpec(
            repo_dir=str(tmp_path),
            canonical_url="https://forge.example/exampleorg/engine.git",
            canonical_token="tok",
            mirror_remote="https://mirror.example/exampleorg/engine.git",
        ),
        adapters=[f.adapter for f in forges],
        audit=[],
    )
    return source, forges, context


async def _push_tag(source, context):
    event = {
        "event_type": "push",
        "repo": REPO,
        "raw": {"ref": f"refs/tags/{TAG}"},
    }
    await ReleaseHandler.process_event(source, event, CONFIG, context)


async def _reconcile(source, context):
    return await ReconcileHandler.reconcile_release_tags(
        source, REPO, CONFIG, context, SINCE
    )


def _errors(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize("ops_yaml", [PLAIN, MANIFEST], ids=["assets", "manifest"])
@pytest.mark.asyncio
async def test_files_attached_after_the_release_exists_are_no_failure(
    tmp_path, monkeypatch, caplog, ops_yaml
):
    source, forges, context = _setup(tmp_path, monkeypatch, ops_yaml)

    await _push_tag(source, context)

    assert _errors(caplog) == []
    pending = [line for line in context.audit if "result=pending" in line]
    assert len(pending) == 2
    assert all(name in line for line in pending for name in FILES)

    for forge in forges:
        forge.attach(*FILES)
        forge.age(minutes=90)
    report = await _reconcile(source, context)

    assert report.up_to_date == [TAG]
    assert report.failed == {}
    assert _errors(caplog) == []


@pytest.mark.parametrize(
    ("ops_yaml", "age"), [(PLAIN, 61), (MANIFEST, 31)], ids=["assets", "manifest"]
)
@pytest.mark.asyncio
async def test_files_that_never_arrive_are_reported_after_the_deadline(
    tmp_path, monkeypatch, caplog, ops_yaml, age
):
    source, forges, context = _setup(tmp_path, monkeypatch, ops_yaml)
    await _push_tag(source, context)
    forges[0].attach(*FILES)
    forges[1].attach("SHA256SUMS")

    forges[1].age(minutes=age - 2)
    assert (await _reconcile(source, context)).failed == {}
    assert _errors(caplog) == []

    forges[1].age(minutes=age)
    report = await _reconcile(source, context)

    assert list(report.failed) == [TAG]
    assert "github:exampleorg/engine" in report.failed[TAG]
    assert "engine-1.2.3.tar.gz missing" in report.failed[TAG]
    assert "SHA256SUMS" not in report.failed[TAG]
    assert "forgejo:" not in report.failed[TAG]
    assert report.up_to_date == []
    assert any("engine-1.2.3.tar.gz missing" in e for e in _errors(caplog))


@pytest.mark.asyncio
async def test_the_tag_push_path_fails_an_old_release_without_its_files(
    tmp_path, monkeypatch, caplog
):
    source, forges, context = _setup(tmp_path, monkeypatch, PLAIN)
    for forge in forges:
        await forge._create()
        forge.age(minutes=61)

    await _push_tag(source, context)

    assert any("engine-1.2.3.tar.gz missing" in e for e in _errors(caplog))


@pytest.mark.asyncio
async def test_a_file_this_run_built_is_required_at_once(
    tmp_path, monkeypatch, caplog
):
    source, forges, context = _setup(tmp_path, monkeypatch, PLAIN)
    (tmp_path / "dist" / "SHA256SUMS").write_bytes(b"sums\n")

    await _push_tag(source, context)

    errors = _errors(caplog)
    assert any("SHA256SUMS missing" in e for e in errors)
    assert not any("engine-1.2.3.tar.gz missing" in e for e in errors)
