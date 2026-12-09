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
    branch_matches,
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
    assert cfg.looped_endpoints() == [("github", "github.com", "contributor/ops-engine")]


# --- review round: one test per refusal -------------------------------------


def refused(**over) -> None:
    with pytest.raises((ValidationError, ValueError, TypeError)):
        org_with({"sources": [declared(**over)]})


def test_host_key_is_refused() -> None:
    refused(host="evil.example")


@pytest.mark.parametrize("forge", ["forgejo", "local", "svn", "GitHub2"])
def test_forge_is_a_closed_set(forge: str) -> None:
    refused(forge=forge)


def test_forge_is_stored_lower_case() -> None:
    cfg = org_with({"sources": [declared(forge="GitHub")]}).get_repo_config("acme", "widget")
    assert cfg.sources[0].forge == "github"


@pytest.mark.parametrize(
    "repo",
    ["name", "a/b/c", "https://github.com/a/b", "a/../b", "../b", "a/..", "a/ b",
     "a/b\n", "/a/b", "a/b/", "a//b", "a/b?x=1", "a/."],
)
def test_repo_is_strictly_owner_name(repo: str) -> None:
    refused(repo=repo)


@pytest.mark.parametrize(
    "branch",
    ["refs/heads/main", "-main", "a..b", "a b", "a\tb", "a~1", "a^", "a:b", "a?b",
     "a[b", "a\\b", "/main", "main/", "main.", "main.lock", "a//b", "a@{b",
     "@", ".hidden", "a/.hidden", "*", "**", "a/**", "\x7f"],
)
def test_branch_names_follow_ref_rules(branch: str) -> None:
    refused(branches=[branch])


def test_duplicate_branches_are_refused() -> None:
    refused(branches=["main", "main"])


def test_branches_without_accepting_branches_are_refused() -> None:
    refused(accepts=["pull_requests"], branches=["main"])


def test_duplicate_endpoints_are_refused_case_insensitively() -> None:
    with pytest.raises((ValidationError, ValueError, TypeError)):
        org_with({"sources": [declared(), declared(repo="Contributor/OPS-engine")]})


def test_a_source_on_the_canonical_forge_is_refused() -> None:
    # canonical is forgejo; a source equal to the repository's own canonical
    # endpoint is refused through the forge rule
    refused(forge="forgejo", repo="acme/widget")


def test_glob_dialect_star_does_not_cross_slash() -> None:
    assert branch_matches("release/*", "release/1.0")
    assert not branch_matches("release/*", "release/1/0")
    assert not branch_matches("release/*", "release")
    assert branch_matches("main", "main")
    assert not branch_matches("main", "mainx")
    assert branch_matches("fix-*-x", "fix-abc-x")
    assert not branch_matches("a.b", "aXb")


def test_none_known_shas_is_a_clear_error() -> None:
    with pytest.raises(TypeError, match="known_shas"):
        import_is_noop(SHA, None)


def test_non_hex_sha_fails_closed() -> None:
    assert import_is_noop("a" * 39, set()) is True
    assert import_is_noop("a" * 64, set()) is True


def test_head_is_not_a_branch() -> None:
    refused(branches=["HEAD"])


@pytest.mark.parametrize("repo", ["-x/y", "x/-y", ".x/y", "x/.y", "a/.git", "a/b.git", "a.git/b"])
def test_repo_parts_refuse_dash_dot_and_dot_git(repo: str) -> None:
    refused(repo=repo)
