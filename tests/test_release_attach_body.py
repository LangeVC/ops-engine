"""RA-004: an attach without a notes source leaves an existing body alone.

A repository whose release was created by the layover carries the composed body
— heading, CHANGELOG section and a CHANGELOG link. The attach CLI is then run
with no ``--notes-file``, no ``--body-file``, no ``--changelog-url`` and an
``.ops.yaml`` that declares no ``forge_hosts`` (Capacium's shape). It has
nothing to compare the existing body against, so it must not compare: the
existing body stays byte-identical, the missing declared files are uploaded and
the run exits 0.

The rule, in full:

* no notes source (none of the three flags, no ``forge_hosts``) means no body
  comparison — an existing body is left untouched and an absent release is
  still created;
* with a notes source the comparison and the refusal stay (D3): a body that
  differs from the supplied notes still fails the destination and writes
  nothing.

Criterion 3 (red proof): against the RA-003 tip ``3d154ba`` the first test
fails with ``notes differ`` — the empty notes are compared against the
layover's body and the destination is refused. The docs test pins that
CONTRACT.md, README.md and CHANGELOG.md state the rule.

The fake destination is an ``httpx`` transport behind the real GitHub adapter,
the same shape ``tests/test_release_attach_destination.py`` uses.
"""

import hashlib
import json
from pathlib import Path

import httpx
import pytest

from ops_engine.adapters.github_adapter import GithubAdapter
from ops_engine.release_attach import SCHEMA, main

ROOT = Path(__file__).resolve().parent.parent
CONTRACT_TEXT = (ROOT / "CONTRACT.md").read_text(encoding="utf-8")
README_TEXT = (ROOT / "README.md").read_text(encoding="utf-8")
CHANGELOG_TEXT = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")

REPO = "Capacium/capacium"
TAG = "v1.1.11"
VERSION = "1.1.11"
RELEASE_ID = 611

FILES = [
    f"cap-{VERSION}-Linux-X64.tar.gz",
    f"cap-{VERSION}-macOS-ARM64.tar.gz",
    "SHA256SUMS",
]
CONTENT = {name: f"built bytes of {name}\n".encode() for name in FILES}

# The subset already on the layover-created release; the rest are uploaded by
# this run.
PREATTACHED = FILES[:1]

DECLARED = [
    {"type": "github_release_zip", "name": "cap-<version>-Linux-X64.tar.gz"},
    {"type": "github_release_zip", "name": "cap-<version>-macOS-ARM64.tar.gz"},
    {"type": "github_release_tarball", "name": "SHA256SUMS"},
]

# The layover-composed body: a CHANGELOG link and nothing this run supplied.
LAYOVER_BODY = (
    f"## Capacium {TAG}\n\n"
    "- A feature.\n\n"
    "See [CHANGELOG.md](https://forge.invalid/Capacium/capacium/src/tag/"
    f"{TAG}/CHANGELOG.md) for all changes.\n"
)

NOTES = "- A feature.\n"


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class FakeDestination:
    """Serve one GitHub release by tag and record every write."""

    def __init__(self, *, body: str | None = None):
        self.release: dict | None = None
        self.calls: list[tuple[str, str]] = []
        self.patches: list[dict] = []
        self.uploads: list[str] = []
        self._next_id = 700
        if body is not None:
            self.release = {
                "id": RELEASE_ID,
                "tag_name": TAG,
                # The gated title: the default ``{repo_name} {tag_name}``
                # renders the repository short name as it is spelled in
                # ``--repo`` (``capacium``), so nothing but the body differs.
                "name": f"capacium {TAG}",
                "body": body,
                "draft": False,
                "prerelease": False,
                "assets": [self._asset(name, CONTENT[name]) for name in PREATTACHED],
            }

    def _asset(self, name: str, data: bytes) -> dict:
        self._next_id += 1
        return {
            "id": self._next_id,
            "name": name,
            "size": len(data),
            "digest": _sha256(data),
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if request.method == "GET" and "/releases/tags/" in path:
            if self.release is None:
                return httpx.Response(404, json={"message": "not found"})
            return httpx.Response(200, json=self.release)
        if request.method == "GET" and path.endswith("/releases"):
            return httpx.Response(
                200, json=[] if self.release is None else [self.release]
            )
        if request.method == "GET" and path.endswith(
            f"/releases/{RELEASE_ID}/assets"
        ):
            assets = list((self.release or {}).get("assets") or [])
            page = request.url.params.get("page", "1")
            return httpx.Response(200, json=assets if page == "1" else [])
        if request.method == "PATCH" and path.endswith(f"/releases/{RELEASE_ID}"):
            body = json.loads(request.content)
            self.patches.append(body)
            self.release = {**(self.release or {}), **body}
            return httpx.Response(200, json=self.release)
        if request.method == "POST" and path.endswith(
            f"/releases/{RELEASE_ID}/assets"
        ):
            name = request.url.params.get("name")
            self.uploads.append(name)
            asset = self._asset(name, request.content)
            self.release = {
                **(self.release or {}),
                "assets": [*((self.release or {}).get("assets") or []), asset],
            }
            return httpx.Response(201, json=asset)
        if request.method == "POST" and path.endswith("/releases"):
            body = json.loads(request.content)
            self.release = {
                "id": RELEASE_ID,
                "tag_name": TAG,
                "name": body.get("name"),
                "body": body.get("body") or "",
                "draft": body.get("draft", False),
                "prerelease": body.get("prerelease", False),
                "assets": [],
            }
            return httpx.Response(201, json=self.release)
        return httpx.Response(
            500, json={"message": f"unexpected {request.method} {path}"}
        )

    def writes(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p in self.calls if m != "GET"]


def _github(dest: FakeDestination) -> GithubAdapter:
    adapter = GithubAdapter(token="t", webhook_secret="s")
    adapter._client = httpx.AsyncClient(
        base_url="https://api.github.invalid",
        transport=httpx.MockTransport(dest.handler),
    )
    return adapter


# No ``forge_hosts``: the CLI derives no CHANGELOG link, exactly Capacium's
# shape and the trigger of the defect.
OPS_YAML = "\n".join(
    [
        "destinations:",
        "  - forge: github",
        f"    repo: {REPO}",
        "    role: release",
        "    credential_variable: GH_MIRROR_TOKEN",
        "release:",
        "  enabled: true",
        "  assets:",
        "    - type: github_release_zip",
        "      name: 'cap-<version>-Linux-X64.tar.gz'",
        "    - type: github_release_zip",
        "      name: 'cap-<version>-macOS-ARM64.tar.gz'",
        "    - type: github_release_tarball",
        "      name: 'SHA256SUMS'",
    ]
) + "\n"


def _artifacts(tmp_path) -> None:
    art = tmp_path / "dist"
    art.mkdir(exist_ok=True)
    for name, data in CONTENT.items():
        (art / name).write_bytes(data)


def _argv(tmp_path, *extra: str) -> list[str]:
    return [
        "--repo",
        REPO,
        "--tag",
        TAG,
        "--artifacts",
        str(tmp_path / "dist"),
        "--repo-dir",
        str(tmp_path),
        "--destination",
        f"github:{REPO}",
        *extra,
    ]


def _environment(monkeypatch) -> None:
    monkeypatch.setenv("GH_MIRROR_TOKEN", "gh-token")
    monkeypatch.delenv("FORGEJO_BASE_URL", raising=False)


def _declared_verified() -> list[str]:
    return [
        f"{asset['name'].replace('<version>', VERSION)} "
        f"{_sha256(CONTENT[asset['name'].replace('<version>', VERSION)])}"
        for asset in DECLARED
    ]


def test_without_a_notes_source_the_existing_body_is_untouched(
    tmp_path, monkeypatch, capsys
):
    """Criterion 1 + 3: no notes source, an existing layover body with a
    CHANGELOG link. The attach uploads the missing files, exits 0 and leaves
    the body byte-identical.

    RED on 3d154ba: the empty notes are compared against the layover body and
    the destination is refused with ``notes differ``; nothing is uploaded.
    """
    _environment(monkeypatch)
    (tmp_path / ".ops.yaml").write_text(OPS_YAML, encoding="utf-8")
    _artifacts(tmp_path)
    dest = FakeDestination(body=LAYOVER_BODY)

    code = main(_argv(tmp_path), adapters=[_github(dest)])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0, payload
    assert payload["ok"] is True
    assert payload["schema"] == SCHEMA
    entry = payload["destinations"][0]
    assert entry["destination"] == f"github:{REPO}"
    assert entry["failure"] is None
    assert entry["outcome"] != "failed"
    assert entry["verified"] == _declared_verified()

    # The body is the layover composition, byte for byte, and was never
    # rewritten.
    assert dest.release["body"] == LAYOVER_BODY
    assert all("body" not in patch for patch in dest.patches)
    # The missing declared files were uploaded; all three are now attached.
    assert sorted(dest.uploads) == sorted(set(FILES) - set(PREATTACHED))
    assert sorted(a["name"] for a in dest.release["assets"]) == sorted(FILES)


def test_a_notes_source_that_differs_still_refuses_and_changes_nothing(
    tmp_path, monkeypatch, capsys
):
    """Criterion 2: with a notes source that differs from the existing body
    the attach still refuses and writes nothing (D3)."""
    _environment(monkeypatch)
    (tmp_path / ".ops.yaml").write_text(OPS_YAML, encoding="utf-8")
    _artifacts(tmp_path)
    (tmp_path / "notes.md").write_text(NOTES, encoding="utf-8")
    dest = FakeDestination(body=LAYOVER_BODY)

    code = main(
        _argv(tmp_path, "--notes-file", str(tmp_path / "notes.md")),
        adapters=[_github(dest)],
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 1, payload
    entry = payload["destinations"][0]
    assert entry["outcome"] == "failed"
    assert "notes differ" in entry["failure"]
    assert dest.writes() == []
    assert dest.release["body"] == LAYOVER_BODY


def test_an_absent_release_is_still_created(tmp_path, monkeypatch, capsys):
    """Criterion 2: an absent release is still created by a GitHub-only attach,
    with no notes source."""
    _environment(monkeypatch)
    (tmp_path / ".ops.yaml").write_text(OPS_YAML, encoding="utf-8")
    _artifacts(tmp_path)
    dest = FakeDestination(body=None)

    code = main(_argv(tmp_path), adapters=[_github(dest)])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0, payload
    assert payload["ok"] is True
    assert dest.release is not None
    assert sorted(a["name"] for a in dest.release["assets"]) == sorted(FILES)
    assert payload["destinations"][0]["verified"] == _declared_verified()


@pytest.mark.parametrize(
    "text,path",
    [
        (CONTRACT_TEXT, "CONTRACT.md"),
        (README_TEXT, "README.md"),
        (CHANGELOG_TEXT, "CHANGELOG.md"),
    ],
)
def test_the_rule_is_stated_in_the_texts(text, path):
    """Criterion 3: the three texts state the rule — no notes source means no
    body comparison, the existing body is left untouched, an absent release is
    still created."""
    lowered = text.lower()
    assert "no notes source" in lowered, path
    assert "left untouched" in lowered or "left byte-identical" in lowered, path
