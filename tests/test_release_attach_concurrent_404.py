"""OE-104: attach tolerates a concurrent run and a 404 from the asset upload.

Measured on elementeer-mcp (v2.5.2 on 3.7.4 and v2.5.7 on 3.8.3): the push
event and the tag-create event of one tag start two runs in the same second.
The loser's upload to ``uploads.github.com/.../releases/<id>/assets`` answered
404, the destination was reported ``failed`` and the report's ``failure`` was
``null``, although the other run ended with every file stored.

The fake is an ``httpx`` transport behind the real GitHub adapter. The
release the upload names (``stale_id``) no longer accepts uploads, the release
the tag resolves to now (``current_id``) does.
"""

import hashlib
import logging

import httpx
import pytest

from ops_engine.adapters.github_adapter import GithubAdapter
from ops_engine.config_loader import OpsEngineConfig
from ops_engine.modules.release import (
    AssetUploadConflict,
    ReleaseHandler,
    _apply_supplement,
    PublicationReport,
    _try_supplement_body,
    _try_supplement_without_body,
    _conflict_id,
    _Supplement,
    _upload_asset_converging,
    upload_failure_detail,
)
from ops_engine.release_attach import render_report

REPO = "elementeer/elementeer-mcp"
TAG = "v2.5.7"
NAME = "elementeer-mcp-v2.5.7.tgz"
DATA = b"built bytes\n"
STALE_ID = 479977714
CURRENT_ID = 479977999


class FakeGithub:
    def __init__(self, *, create_id=STALE_ID, current_id=CURRENT_ID,
                 uploads_404_always=False, stored=None, find_none=False, find_status=None,
                 find_ids=None, body=""):
        self.find_ids = list(find_ids or [])
        self.body = body
        self.find_status = find_status
        self.create_id = create_id
        self.current_id = current_id
        self.uploads_404_always = uploads_404_always
        self.find_none = find_none
        self.stored: dict[int, dict[str, bytes]] = {current_id: dict(stored or {})}
        self.calls: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        if method == "GET" and path == f"/repos/{REPO}/releases/tags/{TAG}":
            if self.find_status:
                return httpx.Response(self.find_status, json={"message": "boom"})
            if self.find_none:
                return httpx.Response(404, json={"message": "Not Found"})
            rid = self.find_ids.pop(0) if len(self.find_ids) > 1 else (self.find_ids[0] if self.find_ids else self.current_id)
            return httpx.Response(200, json=self._release(rid))
        if method == "GET" and path.endswith("/assets"):
            rid = int(path.split("/")[-2])
            return httpx.Response(200, json=self._assets(rid) if page(request) == "1" else [])
        if method == "PATCH" and path.startswith(f"/repos/{REPO}/releases/"):
            return httpx.Response(200, json={})
        if method == "POST" and path == f"/repos/{REPO}/releases":
            return httpx.Response(201, json={"id": self.create_id})
        if method == "POST" and path.endswith("/assets"):
            rid = int(path.split("/")[-2])
            if self.uploads_404_always or rid != self.current_id:
                return httpx.Response(404, json={"message": "Not Found"})
            self.stored[rid][request.url.params["name"]] = request.content
            return httpx.Response(201, json={"id": 1})
        return httpx.Response(500, json={"message": f"unexpected {method} {path}"})

    def _assets(self, rid):
        return [
            {"name": n, "size": len(b), "digest": "sha256:" + hashlib.sha256(b).hexdigest()}
            for n, b in self.stored.get(rid, {}).items()
        ]

    def _release(self, rid):
        return {"id": rid, "tag_name": TAG, "name": "x", "body": self.body, "assets": self._assets(rid)}

    def uploads(self) -> list[int]:
        return [int(p.split("/")[-2]) for m, p in self.calls if m == "POST" and p.endswith("/assets")]

    def deletes(self) -> list[str]:
        return [p for m, p in self.calls if m == "DELETE"]


def page(request):
    return request.url.params.get("page", "1")


def _adapter(fake: FakeGithub) -> GithubAdapter:
    adapter = GithubAdapter(token="t", webhook_secret="s")
    adapter._client = httpx.AsyncClient(
        base_url="https://api.github.invalid", transport=httpx.MockTransport(fake.handler)
    )
    return adapter


def _config() -> OpsEngineConfig:
    return OpsEngineConfig.load({"orgs": {"elementeer": {"repositories": {"elementeer-mcp": {
        "destinations": [{"forge": "github", "repo": REPO, "role": "release",
                          "credential_variable": "OPS_TOKEN"}]}}}}})


# --- task 1: a 404 on the upload is retried once, against the current release --


@pytest.mark.asyncio
async def test_a_404_upload_is_retried_once_against_the_release_the_tag_resolves_to():
    fake = FakeGithub()
    await _upload_asset_converging(_adapter(fake), REPO, STALE_ID, NAME, DATA, tag_name=TAG)
    assert fake.uploads() == [STALE_ID, CURRENT_ID]
    assert fake.stored[CURRENT_ID] == {NAME: DATA}
    assert fake.deletes() == []


@pytest.mark.asyncio
async def test_a_second_404_stays_a_failure_and_nothing_is_deleted_or_recreated():
    fake = FakeGithub(uploads_404_always=True)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await _upload_asset_converging(_adapter(fake), REPO, STALE_ID, NAME, DATA, tag_name=TAG)
    assert caught.value.response.status_code == 404
    assert fake.uploads() == [STALE_ID, CURRENT_ID]  # one retry, no third attempt
    assert fake.deletes() == []
    assert ("POST", f"/repos/{REPO}/releases") not in fake.calls


@pytest.mark.asyncio
async def test_no_release_for_the_tag_keeps_the_first_404():
    fake = FakeGithub(find_none=True)
    with pytest.raises(httpx.HTTPStatusError):
        await _upload_asset_converging(_adapter(fake), REPO, STALE_ID, NAME, DATA, tag_name=TAG)
    assert fake.uploads() == [STALE_ID]


@pytest.mark.asyncio
async def test_a_404_without_a_known_tag_is_not_retried():
    fake = FakeGithub()
    with pytest.raises(httpx.HTTPStatusError):
        await _upload_asset_converging(_adapter(fake), REPO, STALE_ID, NAME, DATA)
    assert fake.uploads() == [STALE_ID]


# --- task 2: a file the concurrent run stored is converged, not uploaded twice --


@pytest.mark.asyncio
async def test_a_file_the_other_run_stored_is_converged_after_the_404():
    fake = FakeGithub(stored={NAME: DATA})
    await _upload_asset_converging(_adapter(fake), REPO, STALE_ID, NAME, DATA, tag_name=TAG)
    assert fake.uploads() == [STALE_ID]  # the retry lists first and uploads nothing
    assert fake.stored[CURRENT_ID] == {NAME: DATA}


@pytest.mark.asyncio
async def test_a_stored_file_with_other_bytes_fails_by_name_after_the_404():
    fake = FakeGithub(stored={NAME: b"someone else's bytes"})
    with pytest.raises(AssetUploadConflict, match=NAME):
        await _upload_asset_converging(_adapter(fake), REPO, STALE_ID, NAME, DATA, tag_name=TAG)
    assert fake.stored[CURRENT_ID] == {NAME: b"someone else's bytes"}


# --- task 3: the report's "failure" is filled for a failed destination -------


@pytest.mark.asyncio
async def test_the_report_names_status_path_release_id_and_attempt(tmp_path):
    fake = FakeGithub(uploads_404_always=True)
    art = tmp_path / "dist"
    art.mkdir()
    (art / NAME).write_bytes(DATA)
    report = await ReleaseHandler.publish_release(
        _config(), REPO, TAG, "notes", art, adapters=[_adapter(fake)], skip_existing=False,
    )
    assert report.failed == ["github:" + REPO]
    rendered = render_report(report)["destinations"][0]
    assert rendered["outcome"] == "failed"
    failure = rendered["failure"]
    assert failure, "a failed destination must carry a failure"
    assert "http=404" in failure
    assert f"path=/repos/{REPO}/releases/{CURRENT_ID}/assets" in failure
    assert "?" not in failure and "name=" not in failure  # no query string
    assert f"release_id={CURRENT_ID}" in failure
    assert "attempt=2" in failure


def test_the_failure_detail_is_empty_for_an_error_without_an_http_answer():
    assert upload_failure_detail(RuntimeError("boom")) == ""


# --- task 4: one structured line per destination and attempt ------------------


@pytest.mark.asyncio
async def test_each_attempt_logs_one_structured_line(caplog):
    fake = FakeGithub()
    with caplog.at_level(logging.INFO, logger="ops_engine.modules.release"):
        await _upload_asset_converging(_adapter(fake), REPO, STALE_ID, NAME, DATA, tag_name=TAG)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("attach-attempt")]
    assert len(lines) == 2
    assert f"release_id={STALE_ID} attempt=1 status=404" in lines[0]
    assert f"release_id={CURRENT_ID} attempt=2 status=ok" in lines[1]
    assert all("destination=" in line and "duration_ms=" in line for line in lines)


# --- review of PR 93: behaviour through publish_release, one 404 per release --


def _artifacts(tmp_path, *names):
    art = tmp_path / "dist"
    art.mkdir(exist_ok=True)
    for name in names:
        (art / name).write_bytes(DATA + name.encode())
    return art


@pytest.mark.asyncio
async def test_publish_release_recovers_from_a_stale_release_id(tmp_path):
    # The release the run just created is not the one the tag resolves to now:
    # the first upload answers 404. On main the destination ends failed.
    fake = FakeGithub()
    report = await ReleaseHandler.publish_release(
        _config(), REPO, TAG, "notes", _artifacts(tmp_path, NAME),
        adapters=[_adapter(fake)], skip_existing=False,
    )
    assert report.failed == []
    assert report.published == ["github:" + REPO]
    assert fake.uploads() == [STALE_ID, CURRENT_ID]
    assert list(fake.stored[CURRENT_ID]) == [NAME]


@pytest.mark.asyncio
async def test_the_current_id_is_carried_on_to_the_next_file(tmp_path):
    fake = FakeGithub()
    other = "elementeer-mcp-v2.5.7.sha256"
    report = await ReleaseHandler.publish_release(
        _config(), REPO, TAG, "notes", _artifacts(tmp_path, NAME, other),
        adapters=[_adapter(fake)], skip_existing=False,
    )
    assert report.failed == []
    # one 404 for the release, not one per file
    assert fake.uploads() == [STALE_ID, CURRENT_ID, CURRENT_ID]
    assert set(fake.stored[CURRENT_ID]) == {NAME, other}


@pytest.mark.asyncio
async def test_a_failing_lookup_does_not_replace_the_first_404():
    fake = FakeGithub(find_status=500)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await _upload_asset_converging(_adapter(fake), REPO, STALE_ID, NAME, DATA, tag_name=TAG)
    assert caught.value.response.status_code == 404
    assert upload_failure_detail(caught.value).endswith(f"release_id={STALE_ID} attempt=1")


# --- review round 2: the report names the release the files landed on ---------


@pytest.mark.asyncio
async def test_a_supplement_that_moved_names_the_release_the_files_landed_on():
    # The plan was made about STALE_ID (notes and title judged there); the 404
    # retry wrote into CURRENT_ID, which nobody judged. The detail says so.
    fake = FakeGithub()
    plan = _Supplement(STALE_ID, None, [(NAME, DATA)])
    detail = await _apply_supplement(
        _adapter(fake), _destination(), "x", [(NAME, DATA)], plan, tag_name=TAG
    )
    assert f"existing_release_id={STALE_ID}" in detail
    assert f"files landed on release_id={CURRENT_ID}" in detail
    assert "not judged" in detail
    assert fake.uploads() == [STALE_ID, CURRENT_ID]


@pytest.mark.asyncio
async def test_a_supplement_that_did_not_move_adds_no_note():
    fake = FakeGithub(create_id=CURRENT_ID)
    plan = _Supplement(CURRENT_ID, None, [(NAME, DATA)])
    detail = await _apply_supplement(
        _adapter(fake), _destination(), "x", [(NAME, DATA)], plan, tag_name=TAG
    )
    assert "landed" not in detail


@pytest.mark.asyncio
async def test_a_conflict_after_the_retry_carries_the_retried_release_id():
    fake = FakeGithub(stored={NAME: b"other bytes"})
    with pytest.raises(AssetUploadConflict) as caught:
        await _upload_asset_converging(
            _adapter(fake), REPO, STALE_ID, NAME, DATA, tag_name=TAG
        )
    assert caught.value.release_id == CURRENT_ID
    assert _conflict_id(caught.value, STALE_ID) == CURRENT_ID
    # a conflict that never retried falls back to the planned id
    assert _conflict_id(AssetUploadConflict("x"), STALE_ID) == STALE_ID


def _destination():
    return _config().orgs["elementeer"].repositories["elementeer-mcp"].destinations[0]


# --- review round 3: every supplement path reports the landed release ---------

LABEL = "github:" + REPO
NOTES = "## notes\nbody"


async def _run_path(path, fake):
    adapter, dest, report = _adapter(fake), _destination(), PublicationReport()
    audit: list[str] = []
    arts = [(NAME, DATA)]
    if path == "without_body":
        await _try_supplement_without_body(
            adapter, dest, report, audit, TAG, LABEL, "title", arts
        )
    else:
        # "empty_body": found body is empty; "title_only": found body already
        # equals the body this call would write
        await _try_supplement_body(
            adapter, dest, report, audit, TAG, LABEL, "title", NOTES, NOTES, arts
        )
    return report, audit


def _fake_for(path, **kw):
    body = NOTES if path == "title_only" else ""
    return FakeGithub(find_ids=[STALE_ID, CURRENT_ID], body=body, **kw)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["without_body", "empty_body", "title_only"])
async def test_every_supplement_path_names_the_release_the_files_landed_on(path):
    fake = _fake_for(path)
    report, audit = await _run_path(path, fake)
    assert report.failed == []
    assert f"files landed on release_id={CURRENT_ID}" in " ".join(audit)
    assert report.supplemented == [LABEL]
    assert fake.uploads() == [STALE_ID, CURRENT_ID]
    assert list(fake.stored[CURRENT_ID]) == [NAME]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["without_body", "empty_body", "title_only"])
async def test_every_supplement_path_names_the_retried_release_in_a_conflict(path):
    fake = _fake_for(path, stored={NAME: b"other bytes"})
    report, _ = await _run_path(path, fake)
    assert report.failed == [LABEL]
    detail = report.failure_details[LABEL]
    assert f"existing_release_id={CURRENT_ID}" in detail
    assert str(STALE_ID) not in detail
