"""Shared test fixtures for ops-engine."""

import subprocess
import sys

import pytest

# The build set the release workflow provisions before it builds the artifacts
# (.forgejo/workflows/forgejo-release.yml, the RELEASE_VENV block): `build`,
# and hatchling pinned to the version pyproject.toml's [build-system] requires.
BUILD_PINS = ("build", "hatchling==1.32.0")


def _run_step(description: str, argv: list[str]) -> subprocess.CompletedProcess:
    """Run one provisioning step, naming it if it fails.

    A fixture that cannot provision a builder must make the test ERROR with the
    failed step in the message rather than skip: an environment that cannot
    build the artifact cannot verify the artifact either.
    """
    result = subprocess.run(argv, capture_output=True, text=True)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(
            f"builder provisioning failed at step {description!r} "
            f"(exit {result.returncode}): {detail}"
        )
    return result


def _interpreter_imports_build(python: str) -> bool:
    probe = subprocess.run(
        [python, "-c", "import build"],
        capture_output=True,
        text=True,
    )
    return probe.returncode == 0


@pytest.fixture(scope="session")
def python_with_build(tmp_path_factory: pytest.TempPathFactory) -> str:
    """A Python able to run ``-m build`` for the artifact tests.

    Prefers the interpreter running the suite when ``build`` already imports.
    Otherwise it provisions the pinned build set into a throwaway venv under
    ``tmp_path_factory`` — never inside the repository tree or a build clone,
    where the venv would be swept into the artifact (REL-008).
    """
    if _interpreter_imports_build(sys.executable):
        return sys.executable

    venv_dir = tmp_path_factory.mktemp("build-venv")
    _run_step("create venv", [sys.executable, "-m", "venv", str(venv_dir)])

    venv_python = str(venv_dir / "bin" / "python")
    _run_step(
        f"install {' '.join(BUILD_PINS)}",
        [venv_python, "-m", "pip", "install", "--quiet", *BUILD_PINS],
    )
    _run_step("verify the provisioned interpreter runs -m build", [venv_python, "-m", "build", "--version"])
    return venv_python


@pytest.fixture
def sample_push_event():
    """A GitHub push event with a tag."""
    return {
        "source": "github",
        "event_type": "push",
        "action": None,
        "repo": "TestOrg/test-repo",
        "sender": "testuser",
        "delivery_id": "test-delivery-001",
        "raw": {
            "ref": "refs/tags/v1.0.0",
            "after": "abc123def456",
            "repository": {"full_name": "TestOrg/test-repo"},
            "sender": {"login": "testuser"},
            "head_commit": {"id": "abc123def456"},
        },
    }


@pytest.fixture
def sample_pr_event():
    """A GitHub pull_request event (opened)."""
    return {
        "source": "github",
        "event_type": "pull_request",
        "action": "opened",
        "repo": "TestOrg/test-repo",
        "sender": "testuser",
        "delivery_id": "test-delivery-002",
        "raw": {
            "action": "opened",
            "pull_request": {
                "number": 42,
                "title": "feat: add new feature",
                "state": "open",
                "merged": False,
                "head": {"sha": "abc123", "ref": "feat/new-feature"},
                "labels": [{"name": "auto-merge"}],
            },
            "repository": {"full_name": "TestOrg/test-repo"},
            "sender": {"login": "testuser"},
        },
    }


@pytest.fixture
def sample_check_suite_event():
    """A GitHub check_suite completed event."""
    return {
        "source": "github",
        "event_type": "check_suite",
        "action": "completed",
        "repo": "TestOrg/test-repo",
        "sender": "github-actions",
        "delivery_id": "test-delivery-003",
        "raw": {
            "action": "completed",
            "check_suite": {
                "conclusion": "success",
                "head_sha": "abc123",
                "pull_requests": [{"number": 42}],
            },
            "repository": {"full_name": "TestOrg/test-repo"},
        },
    }


@pytest.fixture
def sample_changelog():
    """Sample CHANGELOG.md content."""
    return """# Changelog

## test-repo v1.0.0 — Initial Release (2026-05-25)

### New Features
- Feature A: Something great
- Feature B: Something else

### Bug Fixes
- Fixed a crash on startup

## v0.9.0 — Beta (2026-05-01)

### New Features
- Beta feature
"""
