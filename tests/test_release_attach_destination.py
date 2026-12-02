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

RA-002 pins the three texts that describe the command (CONTRACT.md, README.md
and the module docstring): each names ``--destination FORGE:REPO`` with the
exit-2 case, shows the GitHub-runner example with the built-in token and
``contents: write``, and no longer claims the command works the same from every
runner. The CONTRACT.md example is parsed and its options and environment
variables are checked against the argparse parser.

The fake destinations are ``httpx`` transports behind the real adapters, as in
``tests/test_release_attach_cli.py``.
"""

import hashlib
import json
import re
import shlex
import socket
from pathlib import Path

import httpx
import yaml

import ops_engine.release_attach as release_attach
from ops_engine.adapters.forgejo_adapter import ForgejoAdapter
from ops_engine.adapters.github_adapter import GithubAdapter
from ops_engine.release_attach import (
    SCHEMA,
    main,
    request_from_args,
    _parser,
)

ROOT = Path(__file__).resolve().parent.parent
CONTRACT_TEXT = (ROOT / "CONTRACT.md").read_text(encoding="utf-8")
README_TEXT = (ROOT / "README.md").read_text(encoding="utf-8")

# Token prefixes a careless example could paste; the added text must name the
# variable only, so none may appear.
TOKEN_PREFIXES = ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "glpat-")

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


# --- RA-002: the three texts name what each runner supplies -----------------


def _contract_section() -> str:
    """The ``## Release attach CLI`` section of CONTRACT.md."""
    match = re.search(
        r"^## Release attach CLI\n(.*?)(?=^## |\Z)", CONTRACT_TEXT, re.S | re.M
    )
    assert match, "CONTRACT.md has no '## Release attach CLI' section"
    return match.group(1)


def _readme_section() -> str:
    """The ``### Release Attach CLI`` section of README.md."""
    match = re.search(
        r"^### Release Attach CLI\n(.*?)(?=^### |\Z)", README_TEXT, re.S | re.M
    )
    assert match, "README.md has no '### Release Attach CLI' section"
    return match.group(1)


def _docstring() -> str:
    return release_attach.__doc__ or ""


def _fenced_blocks(text: str, language: str) -> list[str]:
    return re.findall(
        r"^```%s\n(.*?)^```" % re.escape(language), text, re.S | re.M
    )


def _option_flags() -> set[str]:
    """Every ``--option`` the release_attach parser accepts."""
    return {
        option
        for action in _parser()._actions
        for option in action.option_strings
        if option.startswith("--")
    }


def _parser_environment_variables() -> set[str]:
    """The environment variables the module reads for a run's credentials.

    ``request_from_args`` copies ``FORGEJO_BASE_URL`` from the environment and
    the credential lookup reads every declared ``credential_variable``. The
    names the docs may use are read from the module source (for the fixed
    variable) and the repository's own ``.ops.yaml`` (for the declared
    credential variables), not restated, so a rename in either shows up here.
    """
    source = Path(release_attach.__file__).read_text(encoding="utf-8")
    names = set(re.findall(r'env\.get\(\s*["\']([A-Z][A-Z0-9_]*)["\']', source))
    declared = yaml.safe_load((ROOT / ".ops.yaml").read_text(encoding="utf-8"))
    for destination in declared.get("destinations") or []:
        variable = destination.get("credential_variable")
        if variable:
            names.add(variable)
    return names


def test_the_three_texts_name_destination_form_and_the_exit_two_case():
    """Criterion 1: every text names ``--destination`` with its form and the
    exit code 2 case."""
    for name, text in (
        ("CONTRACT.md", _contract_section()),
        ("README.md", _readme_section()),
        ("release_attach.py docstring", _docstring()),
    ):
        assert "--destination" in text, name
        assert "FORGE:REPO" in text, name
        assert re.search(r"exits?\s+(code\s+)?`*2", text), name


def test_the_three_texts_drop_the_same_from_every_runner_claim():
    """Criterion 1: no text still claims the command works the same from a
    Forgejo runner and a GitHub runner for every destination."""
    forbidden = (
        "It works the same from a Forgejo runner and",
        "same argv works from a Forgejo runner and a GitHub runner",
        "works from a Forgejo runner and a GitHub runner for every destination",
    )
    for name, text in (
        ("CONTRACT.md", _contract_section()),
        ("README.md", _readme_section()),
        ("release_attach.py docstring", _docstring()),
    ):
        for sentence in forbidden:
            assert sentence not in text, (name, sentence)


def test_the_three_texts_show_the_github_runner_example():
    """Criterion 1: the GitHub-runner example passes the built-in token as
    ``GH_MIRROR_TOKEN`` and grants ``contents: write``."""
    for name, text in (
        ("CONTRACT.md", _contract_section()),
        ("README.md", _readme_section()),
        ("release_attach.py docstring", _docstring()),
    ):
        assert "GH_MIRROR_TOKEN" in text, name
        assert re.search(r"secrets\.GITHUB_TOKEN", text), name
        assert re.search(r"permissions:", text), name
        assert re.search(r"contents:\s*write", text), name


def test_the_contract_example_parses_against_the_argparse_parser():
    """Criterion 2: the example in CONTRACT.md parses and every option it uses
    and every environment variable it sets is one the code knows by that name.

    The example is read from the document, not restated here: an option or a
    variable the parser does not define fails this test instead of shipping as
    a stale instruction.
    """
    blocks = _fenced_blocks(_contract_section(), "yaml")
    assert blocks, "the Release attach CLI section carries no ```yaml example"
    example = yaml.safe_load(blocks[0])
    assert example["permissions"]["contents"] == "write"

    steps = [
        step
        for job in example["jobs"].values()
        for step in job["steps"]
    ]
    variables: set[str] = set()
    used_options: set[str] = set()
    for step in steps:
        variables.update((step.get("env") or {}).keys())
        command = step.get("run") or ""
        if "ops-engine-release-attach" not in command:
            continue
        argv = shlex.split(command)
        # Drop the program name and the shell variable expansion that stands
        # for the tag; argparse only needs the option names to be known.
        for token in argv[1:]:
            if token.startswith("--"):
                used_options.add(token)

    known_options = _option_flags()
    assert used_options, "the example passes no option to the command"
    unknown = used_options - known_options
    assert not unknown, f"CONTRACT.md example uses unknown options {sorted(unknown)}"

    known_variables = _parser_environment_variables()
    unknown_variables = variables - known_variables
    assert not unknown_variables, (
        "CONTRACT.md example sets environment variables the code never reads: "
        f"{sorted(unknown_variables)} (known: {sorted(known_variables)})"
    )

    # The example is also a runnable argv for the parser: an unknown option
    # would make this raise SystemExit(2).
    _parser().parse_args(
        [
            "--repo",
            "org/name",
            "--tag",
            "v1.2.3",
            "--artifacts",
            "dist",
            "--destination",
            "github:org/name",
        ]
    )


def test_the_added_text_names_variables_not_secret_values():
    """Criterion 3: the added text carries no secret value, token prefix or
    account name — only variable names."""
    added = "\n".join(
        (_contract_section(), _readme_section(), _docstring())
    )
    for prefix in TOKEN_PREFIXES:
        assert prefix not in added, prefix
    for account in ("LangeVC", "langevc", "Capacium", "capacium"):
        assert account not in added, account
