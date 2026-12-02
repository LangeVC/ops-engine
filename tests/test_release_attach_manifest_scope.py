"""RA-005: a selected destination requires only the pieces the manifest assigns to it.

The release-e2e fixture declares two release-object pieces in
``release.manifest``: a ZIP the Forgejo workflow builds and assigns to
``forgejo:langevc/release-e2e``, and a wheel the GitHub workflow builds and
assigns to ``github:LangeVC/release-e2e``. The GitHub runner selects the GitHub
destination alone and its build carries only the wheel.

Criterion 1 (red proof): an existing release created by the layover, only the
wheel in the artifacts and ``--destination github:LangeVC/release-e2e``. The
run exits 0 and only the wheel is verified on GitHub. Against origin/main
0407a61 the same run exits 1 with ``release-e2e-0.1.1.zip missing``:
``_judge_manifest_pieces`` (``src/ops_engine/modules/release.py``) also
demanded every ``release.assets`` file that was not a manifest piece of that
label, and the zip is a manifest piece of the Forgejo destination only.

Criterion 2: a piece the manifest assigns to the selected destination is still
required — the wheel absent past the deadline fails by name — while a piece
whose destinations all lie outside this run is not demanded. A declared file
with no manifest entry keeps its REA-014 rule, a run without
``--destination`` judges both destinations exactly as before, and the report
schema v1 is unchanged. That last clause is guarded explicitly: with no
selector both destinations are judged as on the base, so the GitHub
destination still fails naming the ZIP. The narrowing is a request, and the
engine honours it only when the request carries ``--destination``.

The fake destination is an ``httpx`` transport behind the real GitHub adapter,
the same shape ``tests/test_release_attach_body.py`` uses.
"""

import hashlib
import json
from datetime import datetime, timedelta, timezone

import httpx

from ops_engine.adapters.forgejo_adapter import ForgejoAdapter
from ops_engine.adapters.github_adapter import GithubAdapter
from ops_engine.release_attach import SCHEMA, main

REPO = "LangeVC/release-e2e"
FORGEJO_REPO = "langevc/release-e2e"
GITHUB_REPO = "LangeVC/release-e2e"
TAG = "v0.1.1"
VERSION = "0.1.1"
TITLE = "Release E2E v0.1.1"
RELEASE_ID = 520

ZIP_NAME = f"release-e2e-{VERSION}.zip"
WHEEL_NAME = f"release_e2e-{VERSION}-py3-none-any.whl"
CONTENT = {
    ZIP_NAME: b"the forgejo build\n",
    WHEEL_NAME: b"the github build\n",
}

# The body the layover composed. This run supplies no notes source, so it is
# never compared and must stay byte-identical.
LAYOVER_BODY = (
    f"## {TITLE}\n\n"
    "- A fixture change.\n\n"
    "See [CHANGELOG.md](https://git.invalid/LangeVC/release-e2e/src/tag/"
    f"{TAG}/CHANGELOG.md) for all changes.\n"
)


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _minutes_ago(minutes: int) -> str:
    moment = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).replace(
        second=0, microsecond=0
    )
    return moment.isoformat()


# The release-e2e manifest shape: each piece is built by one forge and stays on
# that forge's release (D4). ``release.assets`` still declares both names, as
# the fixture's .ops.yaml does.
OPS_YAML = "\n".join(
    [
        "destinations:",
        "  - forge: forgejo",
        f"    repo: {FORGEJO_REPO}",
        "    role: release",
        "    visibility: private",
        "    credential_variable: FORGEJO_TOKEN",
        "  - forge: github",
        f"    repo: {GITHUB_REPO}",
        "    role: release",
        "    visibility: private",
        "    credential_variable: GH_MIRROR_TOKEN",
        "release:",
        "  enabled: true",
        "  trigger: tag_push",
        "  tag_pattern: 'v*'",
        "  name_template: 'Release E2E {tag_name}'",
        "  assets:",
        "    - type: github_release_zip",
        "      name: 'release-e2e-<version>.zip'",
        "    - type: github_release_zip",
        "      name: 'release_e2e-<version>-py3-none-any.whl'",
        "  manifest:",
        "    deadline_minutes: 60",
        "    assets:",
        "      - type: github_release_zip",
        "        name: 'release-e2e-<version>.zip'",
        "        producer: forgejo",
        f"        destinations: ['forgejo:{FORGEJO_REPO}']",
        "      - type: github_release_zip",
        "        name: 'release_e2e-<version>-py3-none-any.whl'",
        "        producer: github",
        f"        destinations: ['github:{GITHUB_REPO}']",
    ]
) + "\n"

# The layover's Layer-2 file declares the title template and nothing else; the
# destinations, assets and manifest come from the repository's .ops.yaml.
CONFIG_YAML = "\n".join(
    [
        "orgs:",
        "  langevc:",
        "    repositories:",
        "      release-e2e:",
        "        enabled: true",
        "        release:",
        "          enabled: true",
        "          trigger: tag_push",
        "          tag_pattern: 'v*'",
        "          name_template: 'Release E2E {tag_name}'",
    ]
) + "\n"


def _write_repo(tmp_path) -> None:
    (tmp_path / ".ops.yaml").write_text(OPS_YAML, encoding="utf-8")
    (tmp_path / "config.yml").write_text(CONFIG_YAML, encoding="utf-8")


def _artifacts(tmp_path, names) -> None:
    art = tmp_path / "dist"
    art.mkdir(exist_ok=True)
    for name in names:
        (art / name).write_bytes(CONTENT[name])


def _argv(tmp_path, *extra: str) -> list[str]:
    return [
        "--config",
        str(tmp_path / "config.yml"),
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


def _environment(monkeypatch) -> None:
    """The GitHub runner: only the GitHub destination's credential is set."""
    monkeypatch.setenv("GH_MIRROR_TOKEN", "gh-token")
    monkeypatch.delenv("FORGEJO_TOKEN", raising=False)
    monkeypatch.delenv("FORGEJO_BASE_URL", raising=False)


class FakeDestination:
    """Serve the layover-created GitHub release and record every write.

    ``created_at`` is the release object's own clock, the manifest deadline's
    origin. The release starts with the layover's title and body and no
    assets, exactly as a layover-created release does before either workflow's
    attach has run.
    """

    def __init__(self, *, created_at: str):
        self.calls: list[tuple[str, str]] = []
        self.uploaded: list[str] = []
        self.release: dict = {
            "id": RELEASE_ID,
            "tag_name": TAG,
            "name": TITLE,
            "body": LAYOVER_BODY,
            "draft": False,
            "prerelease": False,
            "created_at": created_at,
            "assets": [],
        }

    def _asset(self, name: str, data: bytes) -> dict:
        return {
            "id": RELEASE_ID + len(self.release.get("assets") or []) + 1,
            "name": name,
            "size": len(data),
            "digest": _sha256(data),
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if request.method == "GET" and "/releases/tags/" in path:
            return httpx.Response(200, json=self.release)
        if request.method == "GET" and path.endswith("/releases"):
            return httpx.Response(200, json=[self.release])
        if request.method == "GET" and path.endswith(
            f"/releases/{RELEASE_ID}/assets"
        ):
            assets = list(self.release.get("assets") or [])
            page = request.url.params.get("page", "1")
            return httpx.Response(200, json=assets if page == "1" else [])
        if request.method == "PATCH" and path.endswith(f"/releases/{RELEASE_ID}"):
            body = json.loads(request.content)
            self.release = {**self.release, **body}
            return httpx.Response(200, json=self.release)
        if request.method == "POST" and path.endswith(
            f"/releases/{RELEASE_ID}/assets"
        ):
            name = request.url.params.get("name")
            self.uploaded.append(name)
            asset = self._asset(name, request.content)
            self.release = {
                **self.release,
                "assets": [*(self.release.get("assets") or []), asset],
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
                "created_at": self.release.get("created_at"),
                "assets": [],
            }
            return httpx.Response(201, json=self.release)
        return httpx.Response(
            500, json={"message": f"unexpected {request.method} {path}"}
        )


def _github(dest: FakeDestination) -> GithubAdapter:
    adapter = GithubAdapter(token="t", webhook_secret="s")
    adapter._client = httpx.AsyncClient(
        base_url="https://api.github.invalid",
        transport=httpx.MockTransport(dest.handler),
    )
    return adapter


def _forgejo(dest: FakeDestination) -> ForgejoAdapter:
    adapter = ForgejoAdapter(
        base_url="https://forge.invalid", token="t", webhook_secret="s"
    )
    adapter._client = httpx.AsyncClient(
        base_url="https://forge.invalid/api/v1",
        transport=httpx.MockTransport(dest.handler),
    )
    return adapter


def _entry(payload: dict, label: str) -> dict:
    return next(e for e in payload["destinations"] if e["destination"] == label)


def test_a_github_alone_run_verifies_only_the_github_assigned_wheel(
    tmp_path, monkeypatch, capsys
):
    """Criterion 1: the layover release exists, the build carries only the
    wheel and the run selects the GitHub destination. The zip belongs to the
    Forgejo destination, so the GitHub destination holds only the wheel; the
    run exits 0 and verifies exactly that wheel.

    RED on 0407a61: ``_judge_manifest_pieces`` also reads every declared file
    that is not a manifest piece of this label, so it demanded the zip and the
    run exited 1 with ``release-e2e-0.1.1.zip missing``.
    """
    _environment(monkeypatch)
    _write_repo(tmp_path)
    _artifacts(tmp_path, [WHEEL_NAME])
    github = FakeDestination(created_at=_now_iso())

    code = main(
        _argv(tmp_path, "--destination", f"github:{GITHUB_REPO}"),
        adapters=[_github(github)],
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0, payload
    assert payload["schema"] == SCHEMA
    assert payload["ok"] is True
    entry = _entry(payload, f"github:{GITHUB_REPO}")
    assert entry["outcome"] != "failed"
    assert entry["failure"] is None
    assert entry["verified"] == [
        f"{WHEEL_NAME} {_sha256(CONTENT[WHEEL_NAME])}"
    ]

    # Only the wheel is verified on GitHub: the zip is assigned to the Forgejo
    # destination and is not demanded here.
    for destination in payload["destinations"]:
        assert ZIP_NAME not in " ".join(destination["verified"])

    assert github.uploaded == [WHEEL_NAME]
    assert sorted(a["name"] for a in github.release["assets"]) == [WHEEL_NAME]


def test_the_github_assigned_wheel_is_still_required_by_name(
    tmp_path, monkeypatch, capsys
):
    """Criterion 2: the wheel is assigned to the selected GitHub destination,
    so it stays required. The release is past the 60-minute deadline and the
    build carries nothing: the destination fails by name, naming the wheel and
    not the zip it never required.
    """
    _environment(monkeypatch)
    _write_repo(tmp_path)
    _artifacts(tmp_path, [])
    github = FakeDestination(created_at=_minutes_ago(90))

    code = main(
        _argv(tmp_path, "--destination", f"github:{GITHUB_REPO}"),
        adapters=[_github(github)],
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 1, payload
    assert payload["ok"] is False and payload["exit_code"] == 1
    entry = _entry(payload, f"github:{GITHUB_REPO}")
    assert entry["outcome"] == "failed"
    assert entry["failure"] is not None
    assert WHEEL_NAME in entry["failure"]
    assert ZIP_NAME not in entry["failure"]


def test_a_run_without_destination_judges_both_destinations_as_before(
    tmp_path, monkeypatch, capsys
):
    """Criterion 2: ``--destination`` narrows WHICH destinations run, never what
    they are asked for. Without the option both declared destinations run and
    are judged exactly as they were before RA-005: the GitHub destination is
    still asked for the declared ZIP the manifest assigns to Forgejo, so it
    fails by that name. The narrowing must not leak into a full run.

    This is the guard for the defect the original skip introduced: an
    unconditional manifest-name skip made the GitHub destination converge in
    this exact fixture without ``--destination``, which the criterion forbids.
    """
    _environment(monkeypatch)
    _write_repo(tmp_path)
    _artifacts(tmp_path, [WHEEL_NAME])
    forgejo = FakeDestination(created_at=_minutes_ago(5))
    github = FakeDestination(created_at=_minutes_ago(5))

    code = main(
        _argv(tmp_path),
        adapters=[_forgejo(forgejo), _github(github)],
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 1, payload
    assert payload["ok"] is False
    for label in (f"forgejo:{FORGEJO_REPO}", f"github:{GITHUB_REPO}"):
        entry = _entry(payload, label)
        assert entry["outcome"] == "failed", entry
        assert entry["failure"] is not None
        assert ZIP_NAME in entry["failure"]
