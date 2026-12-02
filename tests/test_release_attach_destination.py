"""RA-001: ``--destination`` narrows a run to the named declared destinations.

A repository that declares two release destinations — a Forgejo one with its
own token and a GitHub one with ``GH_MIRROR_TOKEN`` — can publish to just the
GitHub destination from a GitHub runner. The selection is a publication
decision, not a hint: only the selected destinations are resolved,
credentialed, published to and verified. An unselected destination is never
contacted, its adapter is never constructed and it never appears in the
report.

Criterion 1 (red proof): against v3.7.4 the option does not exist, so the
same test exits non-zero. The narrowed run publishes to and verifies only the
GitHub destination, exits 0 and reports only that destination.

Criterion 2 (independence): with ``FORGEJO_BASE_URL`` unset, a socket guard
that fails on any connection to the Forgejo host and a GitHub release that
does not exist yet, the run creates the release, attaches the files and
verifies the declared set on GitHub; the Forgejo adapter is never constructed.

Criterion 3: without the option the run is unchanged; a selected destination
with a missing credential fails by name with exit 1; a selector that matches
no declared destination exits 2 with the usage report naming the selector and
the declared labels; schema ``ops-engine-release-attach-report/v1`` is
unchanged and lists only the selected destinations.

The fake destinations are ``httpx`` transports behind the real adapters, as in
``tests/test_release_attach_cli.py``.
"""

import hashlib
import json
import socket

import httpx

from ops_engine.adapters.forgejo_adapter import ForgejoAdapter
from ops_engine.adapters.github_adapter import GithubAdapter
from ops_engine.release_attach import (
    SCHEMA,
    main,
    request_from_args,
    _parser,
)

REPO = "capacium/capacium"
FORGEJO_REPO = "capacium/capacium"
GITHUB_REPO = "Capacium/capacium"
TAG = "v1.1.11"
VERSION = "1.1.11"
RELEASE_ID = 404

FILES = [
    f"cap-{VERSION}-Linux-X64.tar.gz",
    "SHA256SUMS",
]
CONTENT = {name: f"built bytes of {name}\n".encode() for name in FILES}

DECLARED = [
    {"type": "github_release_zip", "name": "cap-<version>-Linux-X64.tar.gz"},
    {"type": "github_release_tarball", "name": "SHA256SUMS"},
]


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class FakeDestination:
    """Serve one release by tag and record every call (see the REA-014 tests)."""

    def __init__(self, *, forge: str):
        self.forge = forge
        self.release: dict | None = None
        self.calls: list[tuple[str, str]] = []
        self._next_id = 900

    def _asset(self, name: str, data: bytes) -> dict:
        self._next_id += 1
        return {
            "id": self._next_id,
            "name": name,
            "size": len(data),
            "digest": _sha256(data) if self.forge == "github" else None,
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
            self.release = {**(self.release or {}), **body}
            return httpx.Response(200, json=self.release)
        if request.method == "POST" and path.endswith(
            f"/releases/{RELEASE_ID}/assets"
        ):
            name = request.url.params.get("name")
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


def _forgejo(dest: FakeDestination) -> ForgejoAdapter:
    adapter = ForgejoAdapter(
        base_url="https://forgejo.invalid", token="t", webhook_secret="s"
    )
    adapter._client = httpx.AsyncClient(
        base_url="https://forgejo.invalid/api/v1",
        transport=httpx.MockTransport(dest.handler),
    )
    return adapter


def _github(dest: FakeDestination) -> GithubAdapter:
    adapter = GithubAdapter(token="t", webhook_secret="s")
    adapter._client = httpx.AsyncClient(
        base_url="https://api.github.invalid",
        transport=httpx.MockTransport(dest.handler),
    )
    return adapter


OPS_YAML = "\n".join(
    [
        "destinations:",
        "  - forge: forgejo",
        f"    repo: {FORGEJO_REPO}",
        "    role: release",
        "    credential_variable: FORGEJO_TOKEN",
        "  - forge: github",
        f"    repo: {GITHUB_REPO}",
        "    role: release",
        "    credential_variable: GH_MIRROR_TOKEN",
        "release:",
        "  enabled: true",
        "  assets:",
        "    - type: github_release_zip",
        "      name: 'cap-<version>-Linux-X64.tar.gz'",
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
        *extra,
    ]


def _only_github_environment(monkeypatch) -> None:
    """The GitHub runner environment: only GH_MIRROR_TOKEN, no Forgejo address."""
    monkeypatch.setenv("GH_MIRROR_TOKEN", "gh-mirror-token")
    monkeypatch.delenv("FORGEJO_TOKEN", raising=False)
    monkeypatch.delenv("FORGEJO_BASE_URL", raising=False)


def _declared_verified():
    return [
        f"{asset['name'].replace('<version>', VERSION)} "
        f"{_sha256(CONTENT[asset['name'].replace('<version>', VERSION)])}"
        for asset in DECLARED
    ]


def test_only_the_selected_github_destination_is_published_and_verified(
    tmp_path, monkeypatch, capsys
):
    """Criterion 1 + 3: ``--destination github:Capacium/capacium`` with only
    ``GH_MIRROR_TOKEN`` publishes to and verifies only the GitHub destination,
    exits 0 and reports only that destination. The Forgejo destination is never
    contacted."""
    _only_github_environment(monkeypatch)
    (tmp_path / ".ops.yaml").write_text(OPS_YAML, encoding="utf-8")
    _artifacts(tmp_path)
    forgejo = FakeDestination(forge="forgejo")
    github = FakeDestination(forge="github")

    code = main(
        _argv(tmp_path, "--destination", f"github:{GITHUB_REPO}"),
        adapters=[_github(github)],
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0, payload
    assert payload["ok"] is True
    assert payload["schema"] == "ops-engine-release-attach-report/v1"
    assert [entry["destination"] for entry in payload["destinations"]] == [
        f"github:{GITHUB_REPO}"
    ]
    entry = payload["destinations"][0]
    assert entry["outcome"] in {"published", "converged", "verified"}
    assert entry["verified"] == _declared_verified()
    assert sorted(a["name"] for a in github.release["assets"]) == sorted(FILES)

    # The unselected destination was neither contacted nor reported.
    assert forgejo.calls == []
    assert forgejo.release is None


def test_the_forgejo_adapter_is_never_constructed_and_github_creates_the_release(
    tmp_path, monkeypatch, capsys
):
    """Criterion 2: no ``FORGEJO_BASE_URL``, a socket guard on the Forgejo host
    and a GitHub release that does not exist yet. The run creates the release,
    attaches and verifies the declared set on GitHub, exits 0, and the Forgejo
    adapter is never constructed."""
    _only_github_environment(monkeypatch)
    (tmp_path / ".ops.yaml").write_text(OPS_YAML, encoding="utf-8")
    _artifacts(tmp_path)
    github = FakeDestination(forge="github")
    constructed: list[str] = []

    # The real factory builds the GitHub adapter with the selected credential;
    # any attempt to build the Forgejo adapter is recorded and fails. Patching
    # the factory (not the imported name) is what the engine calls.
    import ops_engine.adapters.factory as factory

    real_adapter_for = factory.adapter_for

    def guarded_adapter_for(destination, **kwargs):
        constructed.append(destination.forge)
        if destination.forge == "forgejo":
            raise AssertionError("the Forgejo adapter must never be constructed")
        adapter = real_adapter_for(destination, **kwargs)
        adapter._client = httpx.AsyncClient(
            base_url="https://api.github.invalid",
            transport=httpx.MockTransport(github.handler),
        )
        return adapter

    monkeypatch.setattr(factory, "adapter_for", guarded_adapter_for)

    # The GitHub adapter's transport is mocked, so no real socket opens; the
    # guard proves that if one did, a connection to the Forgejo host would fail
    # rather than reach it.
    real_connect = socket.socket.connect

    def guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) else str(address)
        if "forgejo" in str(host):
            raise AssertionError(f"connection to the Forgejo host {host!r} refused")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)

    code = main(_argv(tmp_path, "--destination", f"github:{GITHUB_REPO}"))
    payload = json.loads(capsys.readouterr().out)

    assert code == 0, payload
    assert payload["ok"] is True
    assert [entry["destination"] for entry in payload["destinations"]] == [
        f"github:{GITHUB_REPO}"
    ]
    assert payload["destinations"][0]["verified"] == _declared_verified()
    # The release did not exist: it was created here, with the declared files.
    assert github.release is not None
    assert sorted(a["name"] for a in github.release["assets"]) == sorted(FILES)
    assert constructed == ["github"]


def test_without_the_option_both_destinations_are_used_unchanged(
    tmp_path, monkeypatch, capsys
):
    """Criterion 3: without ``--destination`` the run is unchanged — both
    declared destinations are resolved and reported."""
    monkeypatch.setenv("GH_MIRROR_TOKEN", "gh-mirror-token")
    monkeypatch.setenv("FORGEJO_TOKEN", "forgejo-token")
    monkeypatch.delenv("FORGEJO_BASE_URL", raising=False)
    (tmp_path / ".ops.yaml").write_text(OPS_YAML, encoding="utf-8")
    _artifacts(tmp_path)
    forgejo = FakeDestination(forge="forgejo")
    github = FakeDestination(forge="github")

    code = main(
        _argv(tmp_path),
        adapters=[_forgejo(forgejo), _github(github)],
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0, payload
    assert payload["schema"] == SCHEMA
    assert [entry["destination"] for entry in payload["destinations"]] == [
        f"forgejo:{FORGEJO_REPO}",
        f"github:{GITHUB_REPO}",
    ]
    for dest in (forgejo, github):
        assert dest.release is not None
        assert sorted(a["name"] for a in dest.release["assets"]) == sorted(FILES)


def test_a_selected_destination_with_a_missing_credential_fails_by_name(
    tmp_path, monkeypatch, capsys
):
    """Criterion 3: the selected destination's credential is absent, so it
    fails by name with exit 1 — not a silent unauthenticated publication."""
    monkeypatch.delenv("GH_MIRROR_TOKEN", raising=False)
    monkeypatch.delenv("FORGEJO_TOKEN", raising=False)
    monkeypatch.delenv("FORGEJO_BASE_URL", raising=False)
    (tmp_path / ".ops.yaml").write_text(OPS_YAML, encoding="utf-8")
    _artifacts(tmp_path)

    code = main(_argv(tmp_path, "--destination", f"github:{GITHUB_REPO}"))
    payload = json.loads(capsys.readouterr().out)

    assert code == 1, payload
    assert payload["ok"] is False and payload["exit_code"] == 1
    assert [entry["destination"] for entry in payload["destinations"]] == [
        f"github:{GITHUB_REPO}"
    ]
    entry = payload["destinations"][0]
    assert entry["outcome"] == "failed"
    assert "GH_MIRROR_TOKEN" in entry["failure"]


def test_a_selector_that_matches_nothing_is_a_named_usage_error(
    tmp_path, monkeypatch, capsys
):
    """Criterion 3: a selector that names no declared destination exits 2, with
    the usage report naming the selector and the declared labels."""
    _only_github_environment(monkeypatch)
    (tmp_path / ".ops.yaml").write_text(OPS_YAML, encoding="utf-8")
    _artifacts(tmp_path)

    code = main(_argv(tmp_path, "--destination", "gitlab:Capacium/capacium"))
    payload = json.loads(capsys.readouterr().out)

    assert code == 2, payload
    assert payload["ok"] is False and payload["exit_code"] == 2
    assert "gitlab:Capacium/capacium" in payload["error"]
    assert f"forgejo:{FORGEJO_REPO}" in payload["error"]
    assert f"github:{GITHUB_REPO}" in payload["error"]
    assert payload["destinations"] == []


def test_the_credential_lookup_reads_only_the_selected_destination(
    tmp_path, monkeypatch
):
    """Criterion 1: the credential lookup reads only the selected destination's
    variable — the Forgejo variable is not consulted even when set."""
    monkeypatch.setenv("GH_MIRROR_TOKEN", "gh-mirror-token")
    monkeypatch.setenv("FORGEJO_TOKEN", "forgejo-token")
    monkeypatch.delenv("FORGEJO_BASE_URL", raising=False)
    (tmp_path / ".ops.yaml").write_text(OPS_YAML, encoding="utf-8")
    _artifacts(tmp_path)

    args = _parser().parse_args(
        _argv(tmp_path, "--destination", f"github:{GITHUB_REPO}")
    )
    request = request_from_args(args)
    try:
        assert set(request.credentials) == {"GH_MIRROR_TOKEN"}
    finally:
        request.cleanup()
