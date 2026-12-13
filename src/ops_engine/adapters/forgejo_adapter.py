"""CORE-001: ForgejoAdapter — Real HTTP implementation via httpx (Gitea-compatible API)."""

import hashlib
import hmac
import json
import logging
from typing import Any, Optional

import httpx

from .base import ForgeAdapter
from ops_engine.config_loader import canonical_org_key

logger = logging.getLogger(__name__)

RETRY_DELAYS = [1.0, 2.0, 4.0]
MAX_PAGES = 1000


def _row_key(row: Any) -> str:
    """Identity of one list row: its whole JSON text.

    Not the ``id`` field: tag rows share one ``id`` (the tag object) across
    different tags, so an id alone would read distinct rows as repeats.
    """
    return json.dumps(row, sort_keys=True, default=str)


class ForgejoAdapter(ForgeAdapter):
    def __init__(self, base_url: str, token: str, webhook_secret: str):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.webhook_secret = webhook_secret
        self._client: httpx.AsyncClient | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=f"{self.base_url}/api/v1",
                headers={
                    "Authorization": f"token {self.token}",
                    "Accept": "application/json",
                },
                timeout=30.0,
            )
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        """Make an HTTP request with retry logic."""
        last_exc: Exception | None = None
        for attempt, delay in enumerate(RETRY_DELAYS):
            try:
                resp = await self.client.request(method, path, **kwargs)
                resp.raise_for_status()
                return resp
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (429, 502, 503):
                    logger.warning(f"Forgejo {e.response.status_code} on {path}, retry {attempt + 1}")
                    last_exc = e
                    import asyncio
                    await asyncio.sleep(delay)
                    continue
                raise
            except httpx.TransportError as e:
                logger.warning(f"Transport error on {path}, retry {attempt + 1}: {e}")
                last_exc = e
                import asyncio
                await asyncio.sleep(delay)
        raise last_exc  # type: ignore[misc]

    # --- Webhook ---

    async def parse_webhook(self, headers: dict[str, str], payload: bytes) -> dict[str, Any]:
        self._verify_signature(headers, payload)
        event_type = headers.get("x-forgejo-event") or headers.get("x-gitea-event", "unknown")
        data = json.loads(payload)
        repository = data.get("repository", {}) or {}
        org_key = canonical_org_key(repository)
        repo_name = repository.get("name") or data.get("repository", {}).get("full_name", "").split("/")[-1]
        return {
            "source": "forgejo",
            "event_type": event_type,
            "action": data.get("action"),
            "org": org_key,
            "repo": f"{org_key}/{repo_name}",
            "sender": data.get("sender", {}).get("username"),
            "delivery_id": headers.get("x-forgejo-delivery") or headers.get("x-gitea-delivery"),
            "raw": data,
        }

    def _verify_signature(self, headers: dict[str, str], payload: bytes) -> None:
        if not self.webhook_secret:
            raise ValueError(
                "refusing to parse webhook: no webhook_secret configured; an "
                "unsigned ingress accepts every payload"
            )
        sig_header = headers.get("x-forgejo-signature") or headers.get("x-gitea-signature", "")
        if not sig_header:
            raise ValueError("missing webhook signature header")
        expected = hmac.new(
            self.webhook_secret.encode(), payload, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig_header, expected):
            raise ValueError("Invalid webhook signature")

    # --- Issues & Comments (v1, now with real HTTP) ---

    async def create_comment(self, repo_full_name: str, issue_or_pr_number: int, body: str) -> None:
        await self._request(
            "POST",
            f"/repos/{repo_full_name}/issues/{issue_or_pr_number}/comments",
            json={"body": body},
        )

    async def add_labels(self, repo_full_name: str, issue_or_pr_number: int, labels: list[str]) -> None:
        # Forgejo needs label IDs, not names — resolve first
        resp = await self._request("GET", f"/repos/{repo_full_name}/labels")
        all_labels = resp.json()
        label_map = {lbl["name"]: lbl["id"] for lbl in all_labels}
        label_ids = [label_map[name] for name in labels if name in label_map]
        if label_ids:
            await self._request(
                "POST",
                f"/repos/{repo_full_name}/issues/{issue_or_pr_number}/labels",
                json={"labels": label_ids},
            )

    async def list_issues(self, repo_full_name: str, state: str = "open") -> list[dict[str, Any]]:
        resp = await self._request(
            "GET", f"/repos/{repo_full_name}/issues", params={"state": state, "limit": 50}
        )
        return resp.json()

    async def update_issue(
        self, repo_full_name: str, issue_number: int,
        state: Optional[str] = None, labels: Optional[list[str]] = None,
    ) -> None:
        data: dict[str, Any] = {}
        if state:
            data["state"] = state
        if data:
            await self._request("PATCH", f"/repos/{repo_full_name}/issues/{issue_number}", json=data)

    async def dispatch_workflow(
        self, repo_full_name: str, event_type: str,
        client_payload: Optional[dict[str, Any]] = None,
    ) -> None:
        # Forgejo uses repository_dispatch via the API
        await self._request(
            "POST",
            f"/repos/{repo_full_name}/dispatches",
            json={"event_type": event_type, "client_payload": client_payload or {}},
        )

    # --- v2: Release, Merge, CI, Files ---

    async def create_release(
        self, repo_full_name: str, tag_name: str, name: str, body: str,
        draft: bool = False, prerelease: bool = False,
    ) -> dict[str, Any]:
        path = f"/repos/{repo_full_name}/releases"
        payload = {
            "tag_name": tag_name,
            "name": name,
            "body": body,
            "draft": draft,
            "prerelease": prerelease,
        }
        try:
            resp = await self._request("POST", path, json=payload)
        except httpx.HTTPStatusError as first:
            if first.response.status_code != 500:
                raise
            return await self._create_release_once_more(
                first, path, payload, repo_full_name, tag_name
            )
        return resp.json()

    async def _create_release_once_more(
        self,
        first: httpx.HTTPStatusError,
        path: str,
        payload: dict[str, Any],
        repo_full_name: str,
        tag_name: str,
    ) -> dict[str, Any]:
        """Send the create exactly once more after a 500 nobody can explain.

        Measured 2026-12-13 on Forgejo 17.0.2 (two writers right after a
        ``git push`` of the tag): the create can run while Forgejo's push
        handler inserts the hidden tag row, and answers 500 (``UNIQUE
        constraint failed: release.repo_id, release.tag_name``) although the
        lookup after it shows no release. By then the tag row exists, and a
        second create converts it into the release (every such case converged
        on one rerun).

        Bounds: only a 500; only when the lookup (by tag, then the list)
        shows nothing, because a visible release is a duplicate that
        ``release_conflict`` already judges; exactly one more POST, sent
        past ``_request`` so its own 502/503 resend cannot multiply it. The
        tag is never deleted or recreated. A lookup error re-raises the first
        500. A second answer that is an error propagates and is judged as
        before (409 -> duplicate, a 5xx with a visible release -> duplicate,
        else failed); a second 500 with nothing visible is the wedged tag
        row measured on 2026-12-13 and stays a failure, marked
        ``ops_engine_create`` so the report names the retry.
        """
        try:
            visible = await self.release_exists(repo_full_name, tag_name)
        except Exception:  # noqa: BLE001 (the first 500 stays the story)
            raise first
        if visible:
            raise first
        logger.warning(
            f"Forgejo 500 on create of {tag_name} in {repo_full_name} and no "
            "release visible; sending the create once more"
        )
        resp = await self.client.request("POST", path, json=payload)
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as second:
            second.ops_engine_create = {"attempt": 2, "first_status": 500}
            if second.response.status_code >= 500:
                logger.error(
                    f"Forgejo create of {tag_name} in {repo_full_name} answered "
                    f"{second.response.status_code} after a 500 retry; the tag "
                    "row is probably wedged (the tag is not touched)"
                )
            raise second from first
        return resp.json()

    async def upload_release_asset(
        self, repo_full_name: str, release_id: int, asset_name: str, data: bytes,
        content_type: str = "application/octet-stream",
    ) -> dict[str, Any]:
        # Forgejo (Gitea-compatible) attaches assets on the API host, under the
        # release the workflow fetches by tag before uploading. This mirrors the
        # proven shape in .forgejo/workflows/forgejo-release.yml:
        #   POST /api/v1/repos/{repo}/releases/{id}/assets?name={name}
        resp = await self._request(
            "POST",
            f"/repos/{repo_full_name}/releases/{release_id}/assets",
            params={"name": asset_name},
            content=data,
            headers={"Content-Type": content_type},
        )
        return resp.json()

    async def list_release_assets(
        self, repo_full_name: str, release_id: int
    ) -> list[dict[str, Any]]:
        # GET /repos/{repo}/releases/{id}/assets, every page. A Forgejo asset
        # object carries ``name`` and ``size`` and reports ``digest`` as null
        # (measured 2026-07-28), so a comparison must fall back to ``size``.
        return await self._list_all_pages(
            f"/repos/{repo_full_name}/releases/{release_id}/assets"
        )

    async def update_release_title(
        self, repo_full_name: str, release_id: int, name: str
    ) -> dict[str, Any]:
        # PATCH /repos/{repo}/releases/{id} with only ``name``: EditReleaseOption.name (swagger, Forgejo 16 / Gitea 1.22).
        # The other fields are left out, so the notes and the state stay.
        resp = await self._request(
            "PATCH",
            f"/repos/{repo_full_name}/releases/{release_id}",
            json={"name": name},
        )
        return resp.json()

    async def update_release_body(
        self, repo_full_name: str, release_id: int, body: str
    ) -> dict[str, Any]:
        # PATCH /repos/{repo}/releases/{id} with only ``body``: EditReleaseOption.note (swagger, Forgejo 16 / Gitea 1.22).
        resp = await self._request(
            "PATCH",
            f"/repos/{repo_full_name}/releases/{release_id}",
            json={"body": body},
        )
        return resp.json()

    async def create_tag(
        self, repo_full_name: str, tag_name: str, target: str = "main",
        message: Optional[str] = None,
    ) -> dict[str, Any]:
        resp = await self._request(
            "POST",
            f"/repos/{repo_full_name}/tags",
            json={
                "tag_name": tag_name,
                "target": target,
                "message": message or "",
            },
        )
        return resp.json()

    async def merge_pull_request(
        self, repo_full_name: str, pr_number: int,
        merge_method: str = "squash", delete_branch: bool = True,
    ) -> dict[str, Any]:
        # Forgejo merge method mapping
        do_map = {"squash": "squash", "merge": "merge", "rebase": "rebase-merge"}
        resp = await self._request(
            "POST",
            f"/repos/{repo_full_name}/pulls/{pr_number}/merge",
            json={
                "Do": do_map.get(merge_method, "squash"),
                "delete_branch_after_merge": delete_branch,
            },
        )
        return resp.json() if resp.content else {}

    async def get_pull_request(self, repo_full_name: str, pr_number: int) -> dict[str, Any]:
        resp = await self._request("GET", f"/repos/{repo_full_name}/pulls/{pr_number}")
        return resp.json()

    async def get_ci_status(self, repo_full_name: str, ref: str) -> dict[str, Any]:
        resp = await self._request("GET", f"/repos/{repo_full_name}/commits/{ref}/status")
        return resp.json()

    async def get_file_content(self, repo_full_name: str, file_path: str, ref: str = "main") -> str:
        resp = await self._request(
            "GET", f"/repos/{repo_full_name}/raw/{file_path}", params={"ref": ref}
        )
        return resp.text

    async def get_latest_commit_sha(self, repo_full_name: str, branch: str = "main") -> str:
        resp = await self._request("GET", f"/repos/{repo_full_name}/branches/{branch}")
        return resp.json()["commit"]["id"]

    async def find_release(
        self, repo_full_name: str, tag_name: str
    ) -> Optional[dict[str, Any]]:
        try:
            resp = await self._request(
                "GET", f"/repos/{repo_full_name}/releases/tags/{tag_name}"
            )
            return resp.json()
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 404:
                raise
        # By-tag said 404. Look in the release list, which carries drafts for a
        # token with write access, before saying the destination is empty.
        try:
            rows = await self._list_all_pages(f"/repos/{repo_full_name}/releases")
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise
        return next((r for r in rows if r.get("tag_name") == tag_name), None)

    async def release_exists(self, repo_full_name: str, tag_name: str) -> bool:
        return await self.find_release(repo_full_name, tag_name) is not None

    async def release_conflict(
        self, exc: Exception, repo_full_name: str, tag_name: str
    ) -> bool:
        # Forgejo answers 409 when a release row for the tag exists, in any
        # state (CreateRelease: ErrReleaseAlreadyExist / existing non-tag row).
        if not isinstance(exc, httpx.HTTPStatusError):
            return False
        status = exc.response.status_code
        if status == 409:
            return True
        # Two creators racing on one tag: Forgejo answers the loser 500 instead
        # of 409 (measured 2026-12-10, release-e2e ``concurrent``). A server
        # error is a duplicate only when a lookup now shows the release; a
        # lookup error or an empty answer leaves it a failure.
        if status >= 500:
            try:
                return await self.release_exists(repo_full_name, tag_name)
            except Exception:  # noqa: BLE001 (the original error stays the story)
                return False
        return False

    async def create_pull_request(
        self, repo_full_name: str, title: str, body: str,
        head: str, base: str, labels: list[str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "title": title,
            "body": body,
            "head": head,
            "base": base,
        }
        # Forgejo supports label IDs on PR creation — resolve names to IDs
        if labels:
            resp = await self._request("GET", f"/repos/{repo_full_name}/labels")
            all_labels = resp.json()
            label_map = {lbl["name"]: lbl["id"] for lbl in all_labels}
            label_ids = [label_map[name] for name in labels if name in label_map]
            if label_ids:
                payload["labels"] = label_ids
        resp = await self._request(
            "POST", f"/repos/{repo_full_name}/pulls", json=payload,
        )
        return resp.json()

    async def list_pull_requests(
        self, repo_full_name: str, state: str = "open",
        head: str | None = None, base: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"state": state, "limit": 50}
        # Forgejo doesn't support head/base query params natively — filter client-side
        resp = await self._request("GET", f"/repos/{repo_full_name}/pulls", params=params)
        pulls = resp.json()
        if head:
            pulls = [p for p in pulls if p.get("head", {}).get("ref") == head]
        if base:
            pulls = [p for p in pulls if p.get("base", {}).get("ref") == base]
        return pulls

    async def _list_all_pages(self, path: str) -> list[dict[str, Any]]:
        """Collect every page of a list endpoint; stops at the first empty page."""
        items: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            resp = await self._request(
                "GET", path, params={"limit": "50", "page": str(page)}
            )
            chunk = resp.json()
            if not chunk:
                return items
            # Some Forgejo list routes (release assets) ignore ``page`` and
            # return the whole list every time, so the empty page never comes.
            # A page that adds nothing new ends the walk instead of looping.
            seen = {_row_key(row) for row in items}
            fresh = [row for row in chunk if _row_key(row) not in seen]
            if not fresh:
                return items
            items.extend(fresh)
        raise RuntimeError(f"{path}: more than {MAX_PAGES} pages, refusing to truncate")

    async def list_branches(self, repo_full_name: str) -> dict[str, str]:
        rows = await self._list_all_pages(f"/repos/{repo_full_name}/branches")
        return {r["name"]: r["commit"]["id"] for r in rows}

    async def list_tags(self, repo_full_name: str) -> dict[str, str]:
        # /tags reports the dereferenced commit for annotated tags as well.
        rows = await self._list_all_pages(f"/repos/{repo_full_name}/tags")
        return {r["name"]: r["commit"]["sha"] for r in rows}
