"""FFR-200-5: ReconcileHandler — reconcile tags that exist but have no release.

Detection makes the ``tag exists, release missing`` state visible per repo by
checking each tag that exists against the releases that already cover it. A
reconcile run then creates the release for each missing one, with the name
rendered from the configured ``name_template``, idempotently.

Release and mirror state are queryable as records, not only visible in a log:
:class:`ReconcileRecord` and :class:`MirrorState` serialize to plain dicts via
``to_dict`` so a cockpit can read them without parsing log lines.
"""

import fnmatch
import logging
import re
import tempfile
from datetime import date, datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Iterable, Optional, Sequence

import httpx

from ops_engine.adapters.base import ForgeAdapter
from ops_engine.adapters.factory import MissingCredentialError, adapters_for
from ops_engine.config_loader import Destination, ReconcileConfig, ReleaseConfig
from ops_engine.modules.mirror import MirrorHandler, resolve_destinations
from ops_engine.modules.release import (
    ReleaseContext,
    _release_tag,
    overdue_release_assets,
)

logger = logging.getLogger(__name__)


class MirrorListMismatchError(ValueError):
    """``reconcile_mirror`` was given different lists to measure and to sync (OE-035)."""


@dataclass
class MirrorState:
    """Queryable snapshot of one repo's cross-forge mirror sync.

    A mirror's state is normally only written to a log line by the mirror
    handler. This record captures the primary and mirror SHAs plus whether they
    agree, so the state can be queried instead of grep'd.
    """

    repo: str = ""
    primary_sha: str = ""
    mirror_sha: str = ""
    in_sync: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.repo,
            "primary_sha": self.primary_sha,
            "mirror_sha": self.mirror_sha,
            "in_sync": self.in_sync,
        }


@dataclass
class ReleaseBodyDrift:
    """Read-only snapshot of a release body on one destination (P36-018).

    The drift check reads the release object and reports whether its body is
    empty or lacks the CHANGELOG section. It never writes — the report is for
    a cockpit or a monitoring check.
    """

    repo: str = ""
    tag_name: str = ""
    release_id: int | None = None
    empty: bool = False
    missing_changelog: bool = False

    @property
    def ok(self) -> bool:
        return not self.empty and not self.missing_changelog

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.repo,
            "tag_name": self.tag_name,
            "release_id": self.release_id,
            "empty": self.empty,
            "missing_changelog": self.missing_changelog,
        }


@dataclass
class DriftReport:
    """Ref-level drift between a primary repo and its mirror (OE-024).

    Heads and tags are compared by name and head SHA (tags dereferenced to the
    commit). ``missing`` and ``differing`` mean the mirror is BEHIND; ``extra``
    refs exist only on the mirror and are never a reason to sync (state sync
    does not delete).
    """

    repo: str = ""
    missing: list[str] = field(default_factory=list)
    differing: list[str] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)
    # OE-036: mirror heads ahead of canonical (kept, not overwritten) and
    # sync failures (clone or push), both distinct from "behind".
    ahead: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    @property
    def behind(self) -> bool:
        return bool(self.missing or self.differing)

    @property
    def green(self) -> bool:
        """True only when nothing is behind, ahead, or failed."""
        return not (self.behind or self.ahead or self.failed)

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.repo,
            "missing_on_mirror": list(self.missing),
            "differing": list(self.differing),
            "extra_on_mirror": list(self.extra),
            "behind": self.behind,
            "ahead": list(self.ahead),
            "failed": list(self.failed),
            "green": self.green,
        }


@dataclass
class ReconcileRecord:
    """Queryable record of a release reconcile over one repo.

    Carries the tags that exist without a release and the ones a reconcile run
    actually created, plus the mirror state under the same repo. Serializes to a
    plain dict so a cockpit can query it rather than reading log output.
    """

    repo: str = ""
    missing: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    mirror: MirrorState = field(default_factory=MirrorState)

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.repo,
            "missing_releases": list(self.missing),
            "created_releases": list(self.created),
            "mirror": self.mirror.to_dict(),
        }


class ReconcileSinceError(ValueError):
    """``reconcile.since`` is missing or cannot be applied (OE-010, D17)."""


_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CommitDate = Callable[[str, str], Awaitable[datetime]]


async def _read_ops_yaml_at_tag(
    adapter: ForgeAdapter,
    repo: str,
    tag_name: str,
) -> Optional[str]:
    """The ``.ops.yaml`` at the tag, or ``None`` when the tag has none.

    A tag cut before the file existed answers ``404`` at that ref; the
    organisation (Layer-2) configuration applies to it. Every other failure is
    raised so it still surfaces as the error it is.
    """
    try:
        return await adapter.get_file_content(repo, ".ops.yaml", ref=tag_name)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise


def _release_destinations(
    context: "ReleaseContext",
    repo: str,
    ops_yaml: Optional[str],
) -> list[Destination]:
    """Release-role destinations from the tag's ``.ops.yaml`` or Layer 2.

    ``ops_yaml`` is the Layer-3 file read at the tag. When it is absent
    (``None``) the organisation configuration is used unchanged, exactly as
    :func:`resolve_destinations` does for a missing file.
    """
    if ops_yaml is None:
        resolved = resolve_destinations(context.ops_config, repo)
    else:
        with tempfile.TemporaryDirectory() as layer3_dir:
            (Path(layer3_dir) / ".ops.yaml").write_text(ops_yaml, encoding="utf-8")
            resolved = resolve_destinations(
                context.ops_config, repo, repo_dir=layer3_dir
            )
    return [d for d in resolved if d.role == "release"]


def _version_key(tag_name: str) -> tuple[int, ...]:
    """Order key of a tag: its numeric components (``v1.10.0`` -> ``(1, 10, 0)``)."""
    return tuple(int(n) for n in re.findall(r"\d+", tag_name))


async def _tags_since(
    since: str,
    tags: dict[str, str],
    repo: str,
    commit_date: Optional[CommitDate],
) -> list[str]:
    """The tags at or after ``since``: a tag name or an ISO date."""
    if _ISO_DATE.match(since):
        if commit_date is None:
            raise ReconcileSinceError(
                f"reconcile.since is the date {since!r} but no commit-date source "
                "was given; name a tag instead"
            )
        floor = datetime.combine(date.fromisoformat(since), datetime.min.time(), timezone.utc)
        kept = []
        for tag_name, sha in tags.items():
            when = await commit_date(repo, sha)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when >= floor:
                kept.append(tag_name)
        return kept
    floor_key = _version_key(since)
    if not floor_key:
        raise ReconcileSinceError(
            f"reconcile.since {since!r} has no version number to order tags by"
        )
    return [t for t in tags if (key := _version_key(t)) and key >= floor_key]


@dataclass
class ReleaseReconcileReport:
    """Queryable result of one release reconcile over one repository (OE-010).

    ``published`` are the tags a release was published for through the OE-009
    path; ``failed`` maps a tag to the reason it was refused or could not be
    published (the other tags still run); ``up_to_date`` are the matching tags
    that already have a release on every release destination.
    """

    repo: str = ""
    published: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    up_to_date: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.repo,
            "published_releases": list(self.published),
            "failed_releases": dict(self.failed),
            "up_to_date_releases": list(self.up_to_date),
        }


class ReconcileHandler:
    """Detects and reconciles tags that exist but lack a release, and exposes
    the release and mirror state as queryable records."""
    """Detects and reconciles tags that exist but lack a release."""

    @staticmethod
    async def detect_missing_releases(
        adapter: ForgeAdapter,
        repo: str,
        tag_names: Iterable[str],
    ) -> list[str]:
        """Return the tags from ``tag_names`` that have no release on ``repo``.

        ``tag_names`` are the tags that currently exist in the repo. Each tag is
        checked with ``adapter.release_exists``; the ones without a release are
        returned. The call is read-only: nothing is created, deleted, or
        otherwise mutated, so the ``tag exists, release missing`` state is made
        visible without reconciling it.
        """
        if not repo:
            return []

        missing: list[str] = []
        for tag_name in tag_names:
            if not await adapter.release_exists(repo, tag_name):
                missing.append(tag_name)
        return missing

    @staticmethod
    async def check_release_body(
        adapter: ForgeAdapter,
        repo: str,
        tag_name: str,
        *,
        release_notes: str = "",
    ) -> ReleaseBodyDrift | None:
        """Read-only drift check for a release body on one destination (P36-018).

        Looks up the release object for ``tag_name``. Returns a
        :class:`ReleaseBodyDrift` when the body is empty or lacks the
        CHANGELOG section. Returns ``None`` when there is no release for the
        tag. The check never writes — the report is for a cockpit or
        monitoring check.
        """
        if not repo:
            return None
        found = await adapter.find_release(repo, tag_name)
        if not isinstance(found, dict) or found.get("id") is None:
            return None
        existing_body = (found.get("body") or "").strip()
        result = ReleaseBodyDrift(
            repo=repo,
            tag_name=tag_name,
            release_id=found.get("id"),
        )
        if not existing_body:
            result.empty = True
            return result
        if not release_notes.strip():
            raise ValueError(
                "check_release_body: release_notes is required to compare "
                "the CHANGELOG section; the body is non-empty but the "
                "comparison cannot be made without the expected notes"
            )
        if release_notes.strip() not in existing_body:
            result.missing_changelog = True
            return result
        return None

    @staticmethod
    async def reconcile_release_tags(
        adapter: ForgeAdapter,
        repo: str,
        release_config: ReleaseConfig,
        context: ReleaseContext,
        reconcile_config: Optional[ReconcileConfig] = None,
        commit_date: Optional[CommitDate] = None,
    ) -> ReleaseReconcileReport:
        """Publish every release that is missing on a release destination.

        For a release-enabled repository, compares each tag of ``repo`` that
        matches ``release_config.tag_pattern`` with the release objects on EVERY
        release-role destination (resolved from ``.ops.yaml`` at that tag over
        the Layer-2 config, like the webhook path). A tag missing on at least
        one destination goes through the OE-009 path (gates, tag identity,
        ``publish_release``), so a destination that already holds the release
        is left alone: a duplicate answer to the create call continues with the
        existing object (REA-011).

        A tag whose release exists everywhere is checked read-only for its
        declared files: one still absent after the deadline is recorded in
        ``failed`` and logged on every cycle until it is attached.

        A tag that is refused or fails is recorded in the report and the other
        tags still run. A repository without ``release.enabled``, or with ``release.reconcile`` set
        to false (the switch that disables the reconcile), is not read.
        This never calls the mirror state sync.

        ``reconcile_config.since`` (a tag or an ISO date, D17) is required: only
        tags at or after it are considered, and without it this raises
        :class:`ReconcileSinceError` naming ``reconcile.since`` before any forge
        call. A date is compared with ``commit_date(repo, sha)``.
        """
        report = ReleaseReconcileReport(repo=repo)
        if not release_config.enabled or not release_config.reconcile:
            return report
        since = reconcile_config.since if reconcile_config else None
        if not since:
            raise ReconcileSinceError(
                f"reconcile.since is not set for {repo}: set it to a tag or a date "
                "to run the release reconcile"
            )

        tags = await adapter.list_tags(repo)
        for tag_name in sorted(await _tags_since(since, tags, repo, commit_date)):
            if not fnmatch.fnmatch(tag_name, release_config.tag_pattern):
                continue
            try:
                checked: list[tuple[Destination, ForgeAdapter]] = []
                if not await ReconcileHandler._missing_on_a_destination(
                    adapter, repo, tag_name, context, checked
                ):
                    ops_yaml = await _read_ops_yaml_at_tag(adapter, repo, tag_name)
                    overdue = await overdue_release_assets(
                        context.ops_config,
                        repo,
                        tag_name,
                        ops_yaml or "",
                        checked,
                    )
                    if overdue:
                        reason = "; ".join(overdue)
                        logger.error(
                            f"release reconcile: {tag_name} on {repo} is "
                            f"incomplete: {reason}"
                        )
                        report.failed[tag_name] = reason
                    else:
                        report.up_to_date.append(tag_name)
                    continue
                await _release_tag(adapter, repo, tag_name, release_config, context)
            except Exception as exc:  # noqa: BLE001 (record — the report, not abort)
                logger.error(f"release reconcile: {tag_name} on {repo} failed: {exc}")
                report.failed[tag_name] = f"{type(exc).__name__}: {exc}"
            else:
                report.published.append(tag_name)
        return report

    @staticmethod
    async def _missing_on_a_destination(
        adapter: ForgeAdapter,
        repo: str,
        tag_name: str,
        context: ReleaseContext,
        checked: list[tuple[Destination, ForgeAdapter]],
    ) -> bool:
        """True when ``tag_name`` has no release on some release destination.

        Every destination found to hold one is appended to ``checked``.
        """
        ops_yaml = await _read_ops_yaml_at_tag(adapter, repo, tag_name)
        destinations = _release_destinations(context, repo, ops_yaml)
        adapters = context.adapters
        if adapters is None:
            if context.credentials is not None:
                # P36-002 criterion 3: build per-destination; a missing
                # credential fails only that destination. A destination we
                # can't check is treated as missing so the release path
                # records it.
                for destination in destinations:
                    try:
                        dest_adapters = adapters_for(
                            [destination],
                            base_url=context.base_url,
                            credentials=context.credentials,
                        )
                    except MissingCredentialError:
                        return True
                    if not await dest_adapters[0].release_exists(
                        destination.repo, tag_name
                    ):
                        return True
                    checked.append((destination, dest_adapters[0]))
                return False
            adapters = adapters_for(
                destinations,
                token=context.token,
                webhook_secret=context.webhook_secret,
                base_url=context.base_url,
            )
        if len(adapters) != len(destinations):
            raise ValueError(
                f"{len(destinations)} release destinations but {len(adapters)} adapters"
            )
        for destination, dest_adapter in zip(destinations, adapters):
            if not await dest_adapter.release_exists(destination.repo, tag_name):
                return True
            checked.append((destination, dest_adapter))
        return False

    @staticmethod
    async def query_mirror_state(
        adapter: ForgeAdapter,
        repo: str,
        mirror_url: str,
        branch: str = "main",
        primary_sha: str = "",
    ) -> MirrorState:
        """Query the mirror sync state of ``repo`` as a record.

        Fetches the primary SHA (when not supplied) and the mirror's latest
        commit SHA, then returns a :class:`MirrorState` describing whether they
        agree. The query never writes; it only reads both forges, so the mirror
        state is queryable without mutating anything.
        """
        if not repo or not mirror_url:
            return MirrorState(repo=repo, primary_sha=primary_sha)

        if not primary_sha:
            try:
                primary_sha = await adapter.get_latest_commit_sha(repo, branch)
            except Exception as e:  # noqa: BLE001 (broad — record, not abort)
                logger.error(f"Failed to query primary {repo}: {e}")

        try:
            mirror_sha = await adapter.get_latest_commit_sha(mirror_url, branch)
        except Exception as e:  # noqa: BLE001 (broad — record, not abort)
            logger.error(f"Failed to query mirror {mirror_url}: {e}")
            return MirrorState(
                repo=repo,
                primary_sha=primary_sha,
                mirror_sha="",
                in_sync=False,
            )

        return MirrorState(
            repo=repo,
            primary_sha=primary_sha,
            mirror_sha=mirror_sha,
            in_sync=bool(primary_sha) and mirror_sha == primary_sha,
        )

    @staticmethod
    async def query_state(
        adapter: ForgeAdapter,
        repo: str,
        tag_names: Iterable[str],
        *,
        mirror_url: str = "",
        branch: str = "main",
        primary_sha: str = "",
    ) -> ReconcileRecord:
        """Return the release and mirror state of ``repo`` as a single record.

        Read-only: it detects the tags that exist without a release and queries
        the mirror sync state, then returns a :class:`ReconcileRecord` that
        serializes both to a plain dict. A cockpit can query this record instead
        of reading log output.
        """
        missing = await ReconcileHandler.detect_missing_releases(adapter, repo, tag_names)
        mirror = await ReconcileHandler.query_mirror_state(
            adapter, repo, mirror_url, branch=branch, primary_sha=primary_sha
        )
        return ReconcileRecord(repo=repo, missing=missing, mirror=mirror)

    @staticmethod
    async def measure_drift(
        primary: ForgeAdapter,
        primary_repo: str,
        mirror: ForgeAdapter,
        mirror_repo: str,
    ) -> DriftReport:
        """Compare every head and tag of both forges by name and head SHA.

        Read-only. Each adapter walks ALL pages of its branch and tag lists, so
        a repository with more refs than one page holds is measured completely.
        Refs are keyed ``refs/heads/<name>`` and ``refs/tags/<name>``; tag SHAs
        are the dereferenced commits.
        """
        want: dict[str, str] = {}
        have: dict[str, str] = {}
        for adapter, repo, refs in (
            (primary, primary_repo, want),
            (mirror, mirror_repo, have),
        ):
            for name, sha in (await adapter.list_branches(repo)).items():
                refs[f"refs/heads/{name}"] = sha
            for name, sha in (await adapter.list_tags(repo)).items():
                refs[f"refs/tags/{name}"] = sha
        return DriftReport(
            repo=primary_repo,
            missing=sorted(r for r in want if r not in have),
            differing=sorted(r for r in want if r in have and have[r] != want[r]),
            extra=sorted(r for r in have if r not in want),
        )

    @staticmethod
    async def reconcile_mirror(
        primary: ForgeAdapter,
        primary_repo: str,
        mirror: ForgeAdapter,
        mirror_repo: str,
        canonical_url: str,
        destinations: Sequence[Destination],
        *,
        runner: Optional[Callable[[list[str], str], Awaitable[tuple[int, str]]]] = None,
        audit: Optional[list[str]] = None,
        workdir: Optional[str] = None,
        measure_destinations: Optional[Sequence[Destination]] = None,
        candidate_globs: Optional[Sequence[str]] = None,
        credentials: Optional[dict[str, str]] = None,
    ) -> DriftReport:
        """One reconcile cycle: measure drift, state-sync when behind, re-measure.

        ``destinations`` is the ONE list that is both measured and synced, passed
        once (OE-035). ``measure_destinations`` exists only so a caller that holds
        a second list can say so: a list that differs from ``destinations`` is
        refused with :class:`MirrorListMismatchError` before anything is read or
        written. So is a ``mirror_repo`` that is not the ``repo`` of a
        ``role == "mirror"`` entry of ``destinations``: the mirror that is
        measured is always one of the destinations that are synced.

        When the mirror is behind, :meth:`MirrorHandler.sync_state` runs once in
        this same cycle. Returns the drift measured AFTER the sync (or the
        initial, clean report when nothing was behind).
        """
        if measure_destinations is not None and list(measure_destinations) != list(
            destinations
        ):
            raise MirrorListMismatchError(
                "reconcile_mirror refused: the destinations named for measuring "
                "differ from the destinations named for syncing; pass one list"
            )
        if not any(
            d.role == "mirror" and d.repo == mirror_repo for d in destinations
        ):
            raise MirrorListMismatchError(
                f"reconcile_mirror refused: the measured mirror '{mirror_repo}' is not "
                "a role=mirror destination of the list that would be synced"
            )
        report = await ReconcileHandler.measure_drift(
            primary, primary_repo, mirror, mirror_repo
        )
        if not report.behind:
            return report
        logger.info(f"Mirror of {primary_repo} is behind ({len(report.missing)} missing, "
                    f"{len(report.differing)} differing); state-syncing")
        sync_lines = await MirrorHandler.sync_state(
            canonical_url,
            destinations,
            runner=runner,
            audit=audit,
            workdir=workdir,
            candidate_globs=candidate_globs,
            credentials=credentials,
        )
        final = await ReconcileHandler.measure_drift(
            primary, primary_repo, mirror, mirror_repo
        )
        ahead_refs: set[str] = set()
        for line in sync_lines:
            fields = dict(p.split("=", 1) for p in line.split() if "=" in p)
            if line.startswith("mirror-ahead-kept"):
                ahead_refs.add(fields.get("ref", ""))
                final.ahead.append(f"{fields.get('dest', '')} {fields.get('ref', '')}")
            elif line.startswith("mirror-state-aborted") or line.startswith(
                "mirror-state-failed"
            ):
                final.failed.append(line)
            elif line.startswith("mirror-state-push") and fields.get("exit") != "0":
                final.failed.append(line)
        # An ahead head differs by SHA but is not behind: report it as ahead only.
        final.differing = [r for r in final.differing if r not in ahead_refs]
        return final
