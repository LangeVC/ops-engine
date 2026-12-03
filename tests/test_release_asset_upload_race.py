"""RA-114: an asset upload that races a concurrent attacher converges.

The supplement path lists a release's assets, plans the missing ones and
uploads them. A concurrent attacher — a second run of the same workflow, or
the harness racing the real release run (measured 2026-12-03, RA-103 run 2) —
can store the same file between the listing and the upload. GitHub then
answers the upload with its duplicate status (422) although the release
already holds exactly the file this run would have stored.

Criterion 1: such an attach converges — no failed destination, the file
present exactly once. The RED proof: against ops-engine main 15c29ff the
duplicate answer fails the destination (``partial publication ... http=422``),
because nothing re-reads the release after the upload.

Criterion 2: a duplicate answer whose re-listing does not show the name, or
shows it with another digest, still fails the destination naming the file; a
stored file is never overwritten or deleted.

The fake destination is an ``httpx`` transport behind the real adapters; every
test drives ``ReleaseHandler.publish_release`` — the call shape the shipped
workflow uses. ``RacingDestination`` runs one attach against a release that
already holds one of the build's two files; the wheel the plan is about to
upload is stored by the "concurrent attacher" inside the upload call itself,
so the listing really did happen before the file appeared.
"""

import ast
import hashlib
import inspect
import json
from collections import Counter

import httpx
import pytest

from ops_engine.adapters.github_adapter import GithubAdapter
from ops_engine.config_loader import OpsEngineConfig
from ops_engine.modules import release as release_module
from ops_engine.modules.release import ReleaseHandler

REPO = "langevc/ops-engine"
TAG = "v3.5.1"
TITLE = "Ops Engine v3.5.1"
TEMPLATE = "Ops Engine {tag_name}"
RELEASE_ID = 77

WHEEL = "release_e2e-0.1.4-py3-none-any.whl"
SUMS = "SHA256SUMS"
CONTENT = {WHEEL: b"wheel bytes of this build\n", SUMS: b"sums bytes\n"}

# GitHub's duplicate answer for an existing release-asset name, with the error
# shape its "Validation Failed" body uses.
GITHUB_DUPLICATE = {
    "message": "Validation Failed",
    "errors": [
        {"resource": "ReleaseAsset", "code": "already_exists", "field": "name"}
    ],
}


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _config() -> OpsEngineConfig:
    return OpsEngineConfig.load(
        {
            "orgs": {
                "langevc": {
                    "repositories": {
                        "ops-engine": {
                            "destinations": [
                                {
                                    "forge": "github",
                                    "repo": REPO,
                                    "role": "release",
                                    "credential_variable": "OPS_TOKEN",
                                }
                            ]
                        }
                    }
                }
            }
        }
    )


class RacingDestination:
    """A GitHub release whose upload races a concurrent attacher.

    ``stored`` is what the release holds before the attach (name -> bytes).
    ``race`` maps a name to the bytes the concurrent attacher stores inside
    the upload call, just before answering the duplicate status 422 with
    GitHub's error shape; ``store_raced=False`` answers the duplicate without
    storing anything, so the re-listing does not show the name.
    """

    def __init__(self, *, stored=None, race=None, store_raced=True):
        self.release = {
            "id": RELEASE_ID,
            "tag_name": TAG,
            "name": TITLE,
            "body": "layover-composed body\n",
            "draft": False,
            "prerelease": False,
            "assets": [],
        }
        self._assets: dict[str, dict] = {}
        self.race = dict(race or {})
        self.store_raced = store_raced
        self.calls: list[tuple[str, str]] = []
        self.upload_attempts: list[str] = []
        self.stored_by_race: list[str] = []
        self.stored_by_run: list[str] = []
        for name, data in (stored or {}).items():
            self._attach(name, data, by_initial=True)

    def _asset_object(self, name: str, data: bytes) -> dict:
        return {"name": name, "size": len(data), "digest": _digest(data)}

    def _attach(
        self,
        name: str,
        data: bytes,
        *,
        by_race: bool = False,
        by_initial: bool = False,
    ) -> None:
        asset = self._asset_object(name, data)
        self._assets[name] = asset
        self.release["assets"] = [*self.release["assets"], asset]
        if by_initial:
            # Held before the attach; not stored by anyone during this run.
            return
        (self.stored_by_race if by_race else self.stored_by_run).append(name)

    def asset(self, name: str) -> dict:
        return self._assets[name]

    def stored_names(self) -> list[str]:
        return [asset["name"] for asset in self.release["assets"]]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if request.method == "GET" and "/releases/tags/" in path:
            return httpx.Response(200, json=self.release)
        if request.method == "GET" and path.endswith("/releases"):
            return httpx.Response(200, json=[self.release])
        if (
            request.method == "GET"
            and path.endswith(f"/releases/{RELEASE_ID}/assets")
        ):
            page = request.url.params.get("page", "1")
            body = self.release["assets"] if page == "1" else []
            return httpx.Response(200, json=body)
        if request.method == "PATCH" and path.endswith(f"/releases/{RELEASE_ID}"):
            self.release = {**self.release, **json.loads(request.content)}
            return httpx.Response(200, json=self.release)
        if request.method == "POST" and path.endswith(
            f"/releases/{RELEASE_ID}/assets"
        ):
            name = request.url.params.get("name")
            data = request.content
            self.upload_attempts.append(name)
            if name in self.race:
                # The concurrent attacher wins between the listing and here.
                if self.store_raced:
                    self._attach(name, self.race[name], by_race=True)
                return httpx.Response(422, json=GITHUB_DUPLICATE)
            self._attach(name, data)
            return httpx.Response(201, json=self._assets[name])
        if request.method == "POST" and path.endswith("/releases"):
            return httpx.Response(409, json={"message": "exists"})
        return httpx.Response(
            500, json={"message": f"unexpected {request.method} {path}"}
        )

    def writes(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p in self.calls if m != "GET"]


def _github(dest: RacingDestination) -> GithubAdapter:
    adapter = GithubAdapter(token="t", webhook_secret="s")
    adapter._client = httpx.AsyncClient(
        base_url="https://api.github.invalid",
        transport=httpx.MockTransport(dest.handler),
    )
    return adapter


def _artifacts(tmp_path) -> None:
    art = tmp_path / "dist"
    art.mkdir(exist_ok=True)
    for name, data in CONTENT.items():
        (art / name).write_bytes(data)


async def _publish(dest: RacingDestination, tmp_path):
    """Attach with no notes source (RA-004): only the title and the files are
    judged, and the missing wheel is uploaded."""
    _artifacts(tmp_path)
    audit: list[str] = []
    report = await ReleaseHandler.publish_release(
        _config(),
        REPO,
        TAG,
        "",
        tmp_path / "dist",
        name_template=TEMPLATE,
        adapters=[_github(dest)],
        skip_existing=True,
        audit=audit,
    )
    return report, audit


LABEL = f"github:{REPO}"


# --- Criterion 1: the duplicate answer converges ----------------------------


@pytest.mark.asyncio
async def test_a_concurrent_attacher_storing_the_same_file_converges(tmp_path):
    """The listing misses the wheel, a concurrent attacher stores the same
    bytes before the upload lands, and the upload answers GitHub's duplicate
    422. The attach must converge: no failed destination, the wheel present
    once, nothing deleted. RED against 15c29ff: the 422 fails the destination.
    """
    dest = RacingDestination(
        stored={SUMS: CONTENT[SUMS]}, race={WHEEL: CONTENT[WHEEL]}
    )

    report, audit = await _publish(dest, tmp_path)

    # The listing really was before the upload: one attempt, answered as a
    # duplicate, and the file appeared through the concurrent attacher.
    assert dest.upload_attempts == [WHEEL]
    assert dest.stored_by_race == [WHEEL]

    assert report.failed == []
    assert report.failure_details == {}
    assert report.partial is False
    assert report.supplemented == [LABEL]

    # The file is present exactly once, and this run deleted nothing.
    assert Counter(dest.stored_names()) == Counter({WHEEL: 1, SUMS: 1})
    assert not any(method == "DELETE" for method, _ in dest.calls)
    assert len(audit) == 1 and "result=supplemented" in audit[0]
    assert WHEEL in audit[0]
    # The stored wheel is the concurrent attacher's object, untouched: the only
    # write this run issued is the upload attempt that was answered 422.
    assert dest.stored_by_run == []
    assert dest.writes() == [
        ("POST", f"/repos/{REPO}/releases/{RELEASE_ID}/assets")
    ]


# --- Criterion 2: another digest still fails, storage untouched -------------


@pytest.mark.asyncio
async def test_a_duplicate_with_another_digest_fails_naming_the_file(tmp_path):
    """The concurrent attacher stored the wheel's name with OTHER bytes. The
    duplicate answer must not converge: the destination fails, the message
    names the file, and the stored asset is neither overwritten nor deleted.
    """
    other = b"other bytes of a stale upload\n"
    dest = RacingDestination(
        stored={SUMS: CONTENT[SUMS]}, race={WHEEL: other}
    )

    report, audit = await _publish(dest, tmp_path)

    assert report.failed == [LABEL]
    assert report.partial is True
    assert report.supplemented == []
    detail = report.failure_details[LABEL]
    assert WHEEL in detail
    # The stored object is the concurrent attacher's and was not replaced.
    assert dest.asset(WHEEL)["digest"] == _digest(other)
    assert Counter(dest.stored_names()) == Counter({WHEEL: 1, SUMS: 1})
    assert not any(method == "DELETE" for method, _ in dest.calls)
    assert not any(method == "PATCH" for method, _ in dest.calls)
    assert dest.stored_by_run == []


@pytest.mark.asyncio
async def test_a_duplicate_whose_relisting_lacks_the_name_fails_naming_the_file(
    tmp_path,
):
    """The duplicate answer does not store the file (it vanished, or the
    listing cannot see it): the name is absent after the re-listing, so the
    destination fails naming the file instead of claiming convergence."""
    dest = RacingDestination(
        stored={SUMS: CONTENT[SUMS]}, race={WHEEL: CONTENT[WHEEL]},
        store_raced=False,
    )

    report, audit = await _publish(dest, tmp_path)

    assert report.failed == [LABEL]
    assert report.partial is True
    assert WHEEL in report.failure_details[LABEL]
    assert WHEEL not in dest.stored_names()
    assert dest.stored_by_run == []
    assert not any(method == "DELETE" for method, _ in dest.calls)


# --- Criterion 3: one converging helper owns every upload ------------------


def test_every_upload_of_release_assets_goes_through_one_helper():
    """Every ``upload_release_asset`` call in modules/release.py comes from a
    single helper, and no other function calls the adapter's upload.

    The AST is read, not grepped: a call is a node whose function is an
    attribute named ``upload_release_asset``. All of them must sit in one
    function; every other function that uploads goes through that one.
    """
    source = inspect.getsource(release_module)
    tree = ast.parse(source)

    # name of the function enclosing each call, in module order
    callers: list[str] = []

    def _walk(node, enclosing: str) -> None:
        for child in ast.iter_child_nodes(node):
            child_enclosing = enclosing
            if isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                child_enclosing = child.name
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "upload_release_asset"
            ):
                callers.append(enclosing)
            _walk(child, child_enclosing)

    _walk(tree, "<module>")

    assert callers, "no upload_release_asset call found; the AST walk is wrong"
    unique = sorted(set(callers))
    assert len(unique) == 1, (
        "upload_release_asset is called from more than one function: "
        f"{unique}; every upload must go through the one converging helper"
    )
