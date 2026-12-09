"""SR-020: a repository declares what an endpoint may contribute (sources)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from ops_engine.config_loader import (
    OpsEngineConfig,
    OpsYamlError,
    RepoConfig,
    SourceDeclaration,
    import_is_noop,
    load_config_file,
    load_ops_yaml,
)

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures"
SHA = "a" * 40
OTHER = "b" * 40


def declared(**over) -> dict:
    src = {
        "forge": "github",
        "repo": "contributor/ops-engine",
        "accepts": ["branches", "pull_requests"],
        "branches": ["main", "release/*"],
    }
    src.update(over)
    return src


def org_with(repo_cfg: dict) -> OpsEngineConfig:
    return OpsEngineConfig.load(
        {"orgs": {"acme": {"repositories": {"widget": repo_cfg}}}}
    )


# --- criterion 1: the declaration -------------------------------------------


def test_a_repository_declares_sources() -> None:
    cfg = org_with({"sources": [declared()]}).get_repo_config("acme", "widget")
    assert len(cfg.sources) == 1
    src = cfg.sources[0]
    assert isinstance(src, SourceDeclaration)
    assert (src.forge, src.repo) == ("github", "contributor/ops-engine")
    assert src.accepts == ["branches", "pull_requests"]
    assert src.branches == ["main", "release/*"]
    assert cfg.sources_accepting("branches") == [src]
    assert cfg.sources_accepting("pull_requests") == [src]


def test_accepts_selects_the_kind() -> None:
    cfg = org_with(
        {"sources": [declared(accepts=["pull_requests"], branches=[])]}
    ).get_repo_config("acme", "widget")
    assert cfg.sources_accepting("branches") == []
    assert len(cfg.sources_accepting("pull_requests")) == 1


@pytest.mark.parametrize(
    "bad",
    [
        {"accepts": []},
        {"accepts": ["tags"]},
        {"accepts": ["branches"], "branches": []},
        {"accepts": ["branches"], "branches": ["main", " "]},
        {"forge": ""},
        {"repo": ""},
        {"unknown_key": 1},
    ],
)
def test_a_malformed_declaration_is_refused(bad: dict) -> None:
    with pytest.raises((ValidationError, ValueError, TypeError)):
        org_with({"sources": [declared(**bad)]})


def test_sources_are_not_read_from_ops_yaml(tmp_path: Path) -> None:
    (tmp_path / ".ops.yaml").write_text(
        yaml.safe_dump({"sources": [declared()]}), encoding="utf-8"
    )
    with pytest.raises(OpsYamlError, match="sources"):
        load_ops_yaml(tmp_path)


def test_sources_have_no_org_default() -> None:
    with pytest.raises((ValidationError, ValueError, TypeError)):
        OpsEngineConfig.load({"orgs": {"acme": {"sources": [declared()]}}})


# --- criterion 2: no declaration, nothing imported --------------------------


def _configs() -> list[Path]:
    found = sorted(FIXTURES.glob("*.yml"))
    root = os.environ.get("OPS_ENGINE_LAYOVER_CONFIGS")
    if root:
        found += sorted(Path(root).glob("*-ops/config.yml"))
    return [p for p in found if p.name not in {"no-orgs.yml", "orgs-mapping.yml"}]


@pytest.mark.parametrize("path", _configs(), ids=lambda p: f"{p.parent.name}/{p.name}")
def test_a_config_without_declaration_imports_nothing(path: Path) -> None:
    config = load_config_file(path)
    for org, org_cfg in config.orgs.items():
        for repo in org_cfg.repositories:
            resolved = config.get_repo_config(org, repo)
            assert resolved.sources == []
            assert resolved.sources_accepting("branches") == []
            assert resolved.sources_accepting("pull_requests") == []


def test_the_six_current_layover_configs_are_covered() -> None:
    root = os.environ.get("OPS_ENGINE_LAYOVER_CONFIGS")
    if not root:
        pytest.skip("OPS_ENGINE_LAYOVER_CONFIGS not set (directory holding *-ops checkouts)")
    names = sorted(p.parent.name for p in Path(root).glob("*-ops/config.yml"))
    assert names == [
        "capacium-ops",
        "elementeer-ops",
        "fusionaize-ops",
        "lvc-ops",
        "skillweave-ops",
        "veeona-ops",
    ]


def test_a_repository_without_the_key_has_no_sources() -> None:
    assert RepoConfig().sources == []
    assert org_with({}).get_repo_config("acme", "widget").sources == []


# --- criterion 3: no loop ---------------------------------------------------


def test_a_known_sha_is_a_no_op() -> None:
    assert import_is_noop(SHA, {SHA}) is True
    assert import_is_noop(SHA.upper(), {SHA}) is True
    assert import_is_noop(OTHER, {SHA}) is False
    assert import_is_noop(OTHER, set()) is False


def test_an_unusable_sha_is_never_imported() -> None:
    for bad in ("", "abc", "z" * 40, None):
        assert import_is_noop(bad, set()) is True


def test_an_endpoint_that_is_source_and_destination_is_reported() -> None:
    cfg = org_with(
        {
            "destinations": [
                {"forge": "github", "repo": "contributor/ops-engine", "role": "mirror", "visibility": "private"}
            ],
            "sources": [declared(), declared(repo="other/ops-engine")],
        }
    ).get_repo_config("acme", "widget")
    assert cfg.looped_endpoints() == [("github", "contributor/ops-engine")]
