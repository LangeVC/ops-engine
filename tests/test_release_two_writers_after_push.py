"""Two production-style writers on one Forgejo tag right after a ``git push``.

Measured 2026-12-13 on a throwaway Forgejo 17.0.2 (SQLite, the image the host
runs), engine 3.8.4 code, 400 paired runs: the layover's ``publish_release``
and the workflow's ``release-attach`` both with ``skip_existing=True``.

1. Create 500, nothing visible (M1). The create races the push handler that
   inserts the hidden tag row: ``POST /releases`` answers 500 (``UNIQUE
   constraint failed: release.repo_id, release.tag_name``), and the lookup
   after it (by tag 404, empty list) shows nothing, so the 3.8.3 rule (a 5xx
   is a duplicate only when a lookup shows the release) leaves it failed. In
   the large repository 8 of 50 tags ended with no release at all. A single
   rerun converged every such tag: the second create converts the tag row.
2. Duplicate assets (M2/M3). Forgejo accepts the same asset name twice (201):
   with a 3 s pause 49 of 50 tags carried the file twice, without one up to
   20 of 50.
3. Silent overwrite. Both creates answered 201 on the SAME release id (each
   converts the tag row), the last writer's title and notes stayed, and both
   audits said ``published``.

The fake is an ``httpx`` transport behind the real ``ForgejoAdapter``, so the
adapter's own request pipeline runs; only the socket is replaced. Every test
enters through ``ReleaseHandler.publish_release(skip_existing=True)``. The
other writer acts inside the fake at the moment the measurement shows it
acting: between this run's plan and its first request to the release's
asset endpoint (its upload, or the listing right before it).
"""

import json

import httpx
import pytest

from ops_engine.adapters.forgejo_adapter import ForgejoAdapter
from ops_engine.config_loader import OpsEngineConfig
from ops_engine.modules.release import ReleaseHandler

REPO = "exampleorg/engine"
TAG = "v9.9.9"
TITLE = "engine v9.9.9"  # the default name template rendered for REPO and TAG
LABEL = f"forgejo:{REPO}"
ASSET = "engine-9.9.9.tar.gz"
DATA = b"bytes of this build\n"
RELEASE_ID = 4242

UNIQUE_500 = {
    "message": "UNIQUE constraint failed: release.repo_id, release.tag_name",
}


def _config() -> OpsEngineConfig:
    return OpsEngineConfig.load(
        {
            "orgs": {
                "exampleorg": {
                    "repositories": {
                        "engine": {
                            "destinations": [
                                {
                                    "forge": "forgejo",
                                    "repo": REPO,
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


class ForgejoAfterPush:
    """One Forgejo repository whose tag was just pushed.

    ``create_answers`` scripts the answers to ``POST /releases`` in order; a
    ``201`` converts the tag row into the release (always the same id, as
    measured), an error answer leaves the release as it is. ``visible_after``
    makes a release visible after that many create calls without this run's
    create having made it (the other writer won). ``existing`` is a release
    already there before the run. ``other_writer`` runs once, at this run's
    first request to the release's asset endpoint. Asset uploads are always
    accepted, also for a name already stored, like Forgejo.
    """

    def __init__(self, create_answers=(201,), *, existing=None,
                 visible_after=None, other_writer=None, bytag_after_create=None):
        self.create_answers = list(create_answers)
        self.release = dict(existing) if existing else None
        if self.release is not None:
            self.release.setdefault("assets", [])
        self.visible_after = visible_after
        self.other_writer = other_writer
        self.bytag_after_create = bytag_after_create
        self.calls: list[tuple[str, str]] = []
        self._asset_ids = 900

    # -- what the other writer does ------------------------------------
    def store(self, name: str, data: bytes) -> None:
        self._asset_ids += 1
        self.release["assets"].append(
            {"id": self._asset_ids, "name": name, "size": len(data), "digest": None}
        )

    def overwrite(self, *, name: str, body: str) -> None:
        self.release["name"] = name
        self.release["body"] = body

    # -- the transport --------------------------------------------------
    def creates(self) -> int:
        return sum(1 for m, p in self.calls if m == "POST" and p.endswith("/releases"))

    def uploads(self) -> int:
        return sum(1 for m, p in self.calls if m == "POST" and p.endswith("/assets"))

    def stored_names(self) -> list[str]:
        return [a["name"] for a in (self.release or {}).get("assets", [])]

    def _visible(self):
        if self.release is not None:
            return self.release
        return None

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        base = f"/api/v1/repos/{REPO}/releases"
        if path.startswith(f"{base}/{RELEASE_ID}/assets") and self.other_writer:
            writer, self.other_writer = self.other_writer, None
            writer(self)
        if method == "GET" and path == f"{base}/tags/{TAG}":
            if self.bytag_after_create is not None and self.creates():
                return httpx.Response(self.bytag_after_create, json={"message": "boom"})
            found = self._visible()
            if found is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json=found)
        if method == "GET" and path == base:
            found = self._visible()
            page = request.url.params.get("page", "1")
            return httpx.Response(200, json=[found] if found and page == "1" else [])
        if method == "POST" and path == base:
            status = self.create_answers.pop(0) if self.create_answers else 409
            if self.visible_after is not None and self.creates() >= self.visible_after:
                self._other_release()
            if status == 201:
                sent = json.loads(request.content)
                self.release = {
                    "id": RELEASE_ID, "tag_name": TAG, "name": sent["name"],
                    "body": sent["body"], "draft": sent["draft"],
                    "assets": (self.release or {}).get("assets", []),
                }
                return httpx.Response(201, json=self.release)
            body = UNIQUE_500 if status == 500 else {"message": "release exists"}
            return httpx.Response(status, json=body)
        if method == "GET" and path == f"{base}/{RELEASE_ID}/assets":
            page = request.url.params.get("page", "1")
            return httpx.Response(200, json=self.release["assets"] if page == "1" else [])
        if method == "POST" and path == f"{base}/{RELEASE_ID}/assets":
            self.store(request.url.params["name"], request.content)
            return httpx.Response(201, json=self.release["assets"][-1])
        if method == "PATCH" and path == f"{base}/{RELEASE_ID}":
            self.release.update(json.loads(request.content))
            return httpx.Response(200, json=self.release)
        return httpx.Response(418, json={"message": f"unexpected {method} {path}"})

    def _other_release(self):
        if self.release is None:
            self.release = {
                "id": RELEASE_ID, "tag_name": TAG, "name": TITLE, "body": "notes",
                "draft": False, "assets": [],
            }


def _adapter(fake: ForgejoAfterPush) -> ForgejoAdapter:
    adapter = ForgejoAdapter(base_url="https://forge.invalid", token="t", webhook_secret="s")
    adapter._client = httpx.AsyncClient(
        base_url="https://forge.invalid/api/v1", transport=httpx.MockTransport(fake.handler)
    )
    return adapter


async def _publish(fake, tmp_path, *, notes="notes", release_body=None, files=((ASSET, DATA),)):
    art = tmp_path / "dist"
    art.mkdir(exist_ok=True)
    for name, data in files:
        (art / name).write_bytes(data)
    audit: list[str] = []
    report = await ReleaseHandler.publish_release(
        _config(), REPO, TAG, notes, art,
        adapters=[_adapter(fake)], skip_existing=True, audit=audit,
        release_body=release_body,
    )
    return report, audit


# --- M1: a create 500 that no lookup explains is sent exactly once more -------


@pytest.mark.asyncio
async def test_create_500_with_nothing_visible_is_sent_once_more_and_publishes(tmp_path):
    # RED against origin/main 1e21aff: one POST, the 500 stays, failed == [LABEL]
    # with ``http=500``; no release exists afterwards.
    fake = ForgejoAfterPush([500, 201])
    report, audit = await _publish(fake, tmp_path)
    assert report.failed == [], report.failure_details
    assert report.published == [LABEL]
    assert fake.creates() == 2
    assert fake.stored_names() == [ASSET]
    assert audit == [f"release-publish tag={TAG} dest={LABEL} result=published"]


@pytest.mark.asyncio
async def test_a_second_500_stays_a_named_failure_and_nothing_more_is_sent(tmp_path):
    # The wedged tag row: every create answers 500 and nothing is visible.
    # RED against origin/main: one POST only, and the failure does not name
    # the retry.
    fake = ForgejoAfterPush([500, 500, 500])
    report, _ = await _publish(fake, tmp_path)
    assert report.failed == [LABEL]
    assert fake.creates() == 2
    detail = report.failure_details[LABEL]
    assert "http=500" in detail
    assert "create_attempt=2 after_http=500" in detail
    assert "tag row probably wedged" in detail
    # The tag is never deleted or recreated, nothing else is written.
    assert all(
        m in ("GET", "POST") and "/tags" not in p.replace(f"/releases/tags/{TAG}", "")
        for m, p in fake.calls
    ), fake.calls
    assert fake.uploads() == 0


@pytest.mark.asyncio
async def test_a_409_on_the_second_create_is_judged_as_a_duplicate(tmp_path):
    # The other writer's create landed between the two POSTs: the second
    # answer is 409 and the release is visible. It is judged as today (the
    # missing file supplemented). RED against origin/main: failed http=500.
    fake = ForgejoAfterPush([500, 409], visible_after=2)
    report, audit = await _publish(fake, tmp_path)
    assert fake.creates() == 2
    assert report.failed == [], report.failure_details
    assert report.supplemented == [LABEL]
    assert "http=409 existing_release_id=4242" in audit[0]
    assert fake.stored_names() == [ASSET]


@pytest.mark.asyncio
async def test_a_500_with_the_release_visible_is_not_sent_again(tmp_path):
    # PR 90's contract stays: the release is visible after the 500, so it is a
    # duplicate, judged at once, and the create is not repeated.
    fake = ForgejoAfterPush([500, 201], visible_after=1)
    report, audit = await _publish(fake, tmp_path)
    assert fake.creates() == 1
    assert "http=500 existing_release_id=4242" in audit[0]
    assert report.supplemented == [LABEL]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 409, 504])
async def test_only_a_500_is_sent_again(status, tmp_path):
    fake = ForgejoAfterPush([status, 201])
    await _publish(fake, tmp_path)
    assert fake.creates() == 1


@pytest.mark.asyncio
async def test_a_failing_lookup_after_the_500_keeps_the_500_and_sends_nothing_more():
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(500, json=UNIQUE_500)
        return httpx.Response(403, json={"message": "forbidden"})

    adapter = ForgejoAdapter(base_url="https://forge.invalid", token="t", webhook_secret="s")
    adapter._client = httpx.AsyncClient(
        base_url="https://forge.invalid/api/v1", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await adapter.create_release(REPO, TAG, TITLE, "notes")
    assert caught.value.response.status_code == 500
    assert not hasattr(caught.value, "ops_engine_create")
    assert sum(1 for m, _ in calls if m == "POST") == 1


@pytest.mark.asyncio
async def test_the_generic_request_path_never_resends_a_post_after_a_500():
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request.url.path)
        return httpx.Response(500, json={"message": "boom"})

    adapter = ForgejoAdapter(base_url="https://forge.invalid", token="t", webhook_secret="s")
    adapter._client = httpx.AsyncClient(
        base_url="https://forge.invalid/api/v1", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(httpx.HTTPStatusError):
        await adapter.create_comment(REPO, 1, "x")
    assert len(posts) == 1


# --- M2/M3: a file already stored is not uploaded twice -----------------------


def _same_file(fake):
    fake.store(ASSET, DATA)


def _other_file(fake):
    fake.store(ASSET, DATA + b"other build\n")


EXISTING_PATHS = {
    # _try_supplement_without_body: no notes source (RA-004)
    "no-notes-source": dict(
        existing={"id": RELEASE_ID, "tag_name": TAG, "name": TITLE, "body": "layover body"},
        notes="", release_body=None, outcome="supplemented",
    ),
    # _try_supplement_body, empty body: body supplemented
    "empty-body": dict(
        existing={"id": RELEASE_ID, "tag_name": TAG, "name": TITLE, "body": ""},
        notes="notes", release_body="BODY notes", outcome="supplemented",
    ),
    # _try_supplement_body, same body and another title: retitled
    "retitle": dict(
        existing={"id": RELEASE_ID, "tag_name": TAG, "name": "old title", "body": "BODY notes"},
        notes="notes", release_body="BODY notes", outcome="supplemented",
    ),
    # _try_supplement -> _apply_supplement: same notes, files missing
    "plan-supplement": dict(
        existing={"id": RELEASE_ID, "tag_name": TAG, "name": TITLE, "body": "notes"},
        notes="notes", release_body=None, outcome="supplemented",
    ),
    # the create path (_publish_to_destination)
    "create": dict(existing=None, notes="notes", release_body=None, outcome="published"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", sorted(EXISTING_PATHS))
async def test_a_file_the_other_writer_stored_meanwhile_is_not_uploaded_twice(path, tmp_path):
    # RED against origin/main: the plan (made from the release seen before)
    # uploads the file again and Forgejo stores it a second time.
    case = EXISTING_PATHS[path]
    fake = ForgejoAfterPush(existing=case["existing"], other_writer=_same_file)
    report, _ = await _publish(
        fake, tmp_path, notes=case["notes"], release_body=case["release_body"]
    )
    assert report.failed == [], report.failure_details
    assert getattr(report, case["outcome"]) == [LABEL]
    assert fake.stored_names() == [ASSET]
    assert fake.uploads() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("path", sorted(EXISTING_PATHS))
async def test_a_file_the_other_writer_stored_with_other_bytes_fails_by_name(path, tmp_path):
    # RED against origin/main: the file is uploaded next to the other one and
    # the destination is reported published/supplemented.
    case = EXISTING_PATHS[path]
    fake = ForgejoAfterPush(existing=case["existing"], other_writer=_other_file)
    report, _ = await _publish(
        fake, tmp_path, notes=case["notes"], release_body=case["release_body"]
    )
    assert report.failed == [LABEL]
    detail = report.failure_details[LABEL]
    assert f"asset {ASSET} differs (size is {len(DATA) + 12}, expected {len(DATA)})" in detail
    if case["existing"] is not None:
        assert f"existing_release_id={RELEASE_ID}" in detail
    assert fake.uploads() == 0
    assert fake.stored_names() == [ASSET]


@pytest.mark.asyncio
async def test_a_file_nobody_stored_is_uploaded_once(tmp_path):
    fake = ForgejoAfterPush()
    report, _ = await _publish(fake, tmp_path)
    assert report.published == [LABEL]
    assert fake.uploads() == 1
    assert fake.stored_names() == [ASSET]


# --- Silent overwrite: both creates 201 on the same id ------------------------


def _overwrites_with(name: str, body: str):
    def writer(fake):
        fake.overwrite(name=name, body=body)
    return writer


@pytest.mark.asyncio
async def test_notes_another_writer_wrote_over_this_create_are_judged_not_published(tmp_path):
    # body_overwrite_check.log: both writers 201 on one id, the last one's
    # notes stayed and both audits said published. RED against origin/main:
    # result=published although the release carries the other writer's notes.
    fake = ForgejoAfterPush(other_writer=_overwrites_with(TITLE, "body from layover\n"))
    report, audit = await _publish(fake, tmp_path, notes="body from workflow\n")
    assert report.published == []
    assert report.failed == [LABEL]
    assert "notes differ" in report.failure_details[LABEL]
    assert "http=201 existing_release_id=4242 changed_by_another_writer" in audit[0]
    assert "result=incomplete" in audit[0] or "result=failed" in audit[0]


@pytest.mark.asyncio
async def test_a_composed_body_another_writer_replaced_fails_by_name(tmp_path):
    # The same race through the body-writer rule (a release_body passed).
    fake = ForgejoAfterPush(other_writer=_overwrites_with(TITLE, "body from layover\n"))
    report, audit = await _publish(
        fake, tmp_path, notes="workflow notes", release_body="BODY workflow notes"
    )
    assert report.failed == [LABEL]
    assert "does not contain the CHANGELOG section" in report.failure_details[LABEL]
    assert "changed_by_another_writer" in audit[0]


@pytest.mark.asyncio
async def test_a_title_another_writer_spelled_otherwise_is_converged_back(tmp_path):
    # Same notes, the title differs in case and hyphen only: the existing
    # judgement supplements (corrects) the title. RED against origin/main:
    # published, and the other writer's title stays.
    fake = ForgejoAfterPush(other_writer=_overwrites_with("Engine-V9.9.9", "notes"))
    report, audit = await _publish(fake, tmp_path, notes="notes")
    assert report.supplemented == [LABEL]
    assert report.published == []
    assert "changed_by_another_writer" in audit[0]
    assert "title corrected from 'Engine-V9.9.9'" in audit[0]
    assert fake.release["name"] == TITLE


@pytest.mark.asyncio
async def test_another_title_written_over_this_create_is_incomplete(tmp_path):
    # RED against origin/main: published.
    fake = ForgejoAfterPush(other_writer=_overwrites_with("engine 9.9.9 (layover)", "notes"))
    report, audit = await _publish(fake, tmp_path, notes="notes")
    assert report.failed == [LABEL]
    assert "title is 'engine 9.9.9 (layover)'" in report.failure_details[LABEL]
    assert "changed_by_another_writer" in audit[0]


@pytest.mark.asyncio
async def test_an_emptied_body_is_supplemented_with_this_runs_body(tmp_path):
    fake = ForgejoAfterPush(other_writer=_overwrites_with(TITLE, ""))
    report, audit = await _publish(
        fake, tmp_path, notes="notes", release_body="BODY notes"
    )
    assert report.supplemented == [LABEL]
    assert fake.release["body"] == "BODY notes"
    assert "changed_by_another_writer" in audit[0]


@pytest.mark.asyncio
async def test_a_fresh_create_reads_its_own_text_back_and_stays_published(tmp_path):
    fake = ForgejoAfterPush()
    report, audit = await _publish(
        fake, tmp_path, notes="notes", release_body="BODY notes\r\n"
    )
    assert report.published == [LABEL]
    assert audit == [f"release-publish tag={TAG} dest={LABEL} result=published"]
    bytag_after_create = [
        (m, p) for m, p in fake.calls[[c[0] for c in fake.calls].index("POST"):]
        if m == "GET" and p.endswith(f"/releases/tags/{TAG}")
    ]
    assert len(bytag_after_create) == 1


@pytest.mark.asyncio
async def test_a_read_back_that_fails_keeps_the_create_published(tmp_path):
    fake = ForgejoAfterPush(bytag_after_create=500)
    report, audit = await _publish(fake, tmp_path)
    assert report.published == [LABEL]
    assert report.failed == []
    assert audit == [f"release-publish tag={TAG} dest={LABEL} result=published"]
