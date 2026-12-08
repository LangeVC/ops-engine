"""OF-013: a tag older than the repository's .ops.yaml is not a reconcile error.

The Layer-3 ``.ops.yaml`` is read at the tag. A tag cut before the file existed
has no such file at that ref, and the organisation (Layer-2) configuration
applies. A release that already exists on those destinations is up to date: no
error and no publication. Any other read failure is still an error.
"""

import logging
from unittest.mock import AsyncMock

import httpx
import pytest

from ops_engine.config_loader import OpsEngineConfig, ReconcileConfig, ReleaseConfig
from ops_engine.modules import release as release_module
from ops_engine.modules.reconcile import ReconcileHandler
from ops_engine.modules.release import ReleaseContext, TagIdentitySpec

REPO = "exampleorg/engine"
TAG = "v1.2.3"
CHANGELOG = "# Changes\n\n## v1.2.3\n\n- Faster start.\n"
CONFIG = ReleaseConfig(enabled=True, trigger="tag_push", tag_pattern="v*")
SINCE = ReconcileConfig(since="v1.0.0")


def _ops_config() -> OpsEngineConfig:
    """Layer-2 config: one release destination for the repo, no .ops.yaml."""
    return OpsEngineConfig.load(
        {
            "orgs": {
                "exampleorg": {
                    "repositories": {
                        "engine": {
                            "destinations": [
                                {
                                    "forge": "forgejo",
                                    "repo": "exampleorg/engine",
                                    "role": "release",
                                    "credential_variable": "FORGEJO_TOKEN",
                                }
                            ]
                        }
                    }
                }
            }
        }
    )


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request(
        "GET",
        "https://forge.example/api/v1/repos/exampleorg/engine/raw/.ops.yaml",
        params={"ref": TAG},
    )
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError(
        f"{status} on .ops.yaml", request=request, response=response
    )


def _source(ops_yaml_error: Exception) -> AsyncMock:
    source = AsyncMock()
    source.list_tags = AsyncMock(return_value={TAG: "a" * 40})

    async def get_file_content(repo, path, ref="main"):
        if path == ".ops.yaml":
            raise ops_yaml_error
        return CHANGELOG

    source.get_file_content = get_file_content
    return source


def _target(existing=()) -> AsyncMock:
    target = AsyncMock()

    async def release_exists(repo, tag):
        return tag in existing

    target.release_exists = AsyncMock(side_effect=release_exists)
    target.create_release = AsyncMock(return_value={"id": 7})
    return target


def _context(tmp_path, adapters, monkeypatch):
    (tmp_path / "dist").mkdir(exist_ok=True)
    identity = AsyncMock()
    monkeypatch.setattr(release_module, "push_canonical_tag", identity)
    context = ReleaseContext(
        ops_config=_ops_config(),
        artifact_dir=tmp_path / "dist",
        identity=TagIdentitySpec(
            repo_dir=str(tmp_path),
            canonical_url="https://forge.example/exampleorg/engine.git",
            canonical_token="tok",
            mirror_remote="https://mirror.example/exampleorg/engine.git",
        ),
        adapters=adapters,
    )
    return context, identity


def _errors(caplog) -> list[str]:
    return [
        r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR
    ]


@pytest.mark.asyncio
async def test_a_tag_without_ops_yaml_whose_release_exists_is_up_to_date(
    tmp_path, monkeypatch, caplog
):
    """Criterion 1+2: absent .ops.yaml, release exists -> no error, no publication."""
    source = _source(ops_yaml_error=_http_error(404))
    target = _target(existing={TAG})
    context, identity = _context(tmp_path, [target], monkeypatch)

    with caplog.at_level(logging.ERROR):
        report = await ReconcileHandler.reconcile_release_tags(
            source, REPO, CONFIG, context, SINCE
        )

    assert report.up_to_date == [TAG]
    assert report.failed == {}
    target.create_release.assert_not_called()
    identity.assert_not_called()
    assert _errors(caplog) == []


@pytest.mark.asyncio
async def test_other_http_errors_still_surface_as_errors(
    tmp_path, monkeypatch, caplog
):
    """Criterion 3: a 500 reading .ops.yaml is still an error."""
    source = _source(ops_yaml_error=_http_error(500))
    target = _target(existing={TAG})
    context, _ = _context(tmp_path, [target], monkeypatch)

    with caplog.at_level(logging.ERROR):
        report = await ReconcileHandler.reconcile_release_tags(
            source, REPO, CONFIG, context, SINCE
        )

    assert list(report.failed) == [TAG]
    assert "HTTPStatusError" in report.failed[TAG]
    target.create_release.assert_not_called()
    assert any(TAG in line for line in _errors(caplog))
