"""CORE-002: ReleaseHandler — Create releases from tag pushes or labeled merges."""

import fnmatch
import hashlib
import logging
import re
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

import httpx

from ops_engine.adapters.base import ForgeAdapter
from ops_engine.adapters.factory import Credential, MissingCredentialError, adapters_for
from ops_engine.config_loader import (
    AssetManifest,
    Destination,
    OpsEngineConfig,
    ReleaseConfig,
    load_ops_yaml,
)
from ops_engine.modules.asset_manifest import (
    HttpxChannelReader,
    deadline_passed,
    evaluate_channels,
    parse_timestamp,
)
from ops_engine.modules.asset_pull import (
    FreeSpaceUnavailable,
    HttpxAssetDownloader,
    HttpxFreeSpaceReader,
)
from ops_engine.modules.mirror import resolve_destinations
from ops_engine.modules.notification import NotificationHandler
from ops_engine.modules.release_gates import (
    MissingChangelogEntryError,
    ReleaseNotesAudienceError,
    ReleaseTitleError,
    check_release_notes_audience,
    check_release_title,
    extract_changelog_section,
)
from ops_engine.modules.tag_identity import Runner, push_canonical_tag

logger = logging.getLogger(__name__)

# Generic default. It names the repo and the tag, never a product, organisation,
# or host — the product prefix is layover data and reaches the name only through
# a configured ``name_template``.
DEFAULT_NAME_TEMPLATE = "{repo_name} {tag_name}"

# P36-017 criterion 5: RC tag guard. A tag matching vX.Y.Z-rc.N (the form
# _TAG_RE in release_gates.py already accepts) is not created, written or
# mirrored on any public destination; the destination is skipped with one
# named log line and the run summary lists the reason.
_RC_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+-rc\.?\d+$")


class _TemplateDict(dict[str, str]):
    """Mapping that leaves unknown placeholders visible instead of dropping them."""

    def __missing__(self, key: str) -> str:
        return f"{{{key}}}"


def _canonical_slug(repo: str) -> str:
    """Return the repo slug with the org segment lowercased.

    GitHub ``full_name`` carries display case (``LangeVC/ops-engine``) while
    Forgejo always yields the lowercased ``lower_name`` (``langevc/ops-engine``).
    A release name rendered from the slug must not change with the forge that
    delivered the event, so the org segment is normalised to lowercase here —
    the same canonical form the org key already holds (``lower_name``).
    """
    if "/" in repo:
        org, name = repo.split("/", 1)
        return f"{org.lower()}/{name}"
    return repo


def render_release_name(template: str, repo: str, tag_name: str) -> str:
    """Render a release name from a template string.

    Supported placeholders:
      ``{repo}``        full repo slug, forge-independent (``org/repo``,
                        org lowercased to the canonical key)
      ``{repo_name}``   repo short name (``repo``)
      ``{tag_name}``    tag name (``v1.2.3``)

    A single configured ``name_template`` therefore renders the identical name
    whether the event came from Forgejo or from GitHub: the org segment is
    normalised to the canonical lowercase key, and the product prefix (e.g.
    ``"fusionAIze Grid"``) is layover data carried verbatim by the template.

    Unknown placeholders stay as ``{key}`` so a mistyped placeholder is visible
    in the rendered name rather than silently swallowed.
    """
    values = {
        "repo": _canonical_slug(repo),
        "repo_name": repo.split("/")[-1],
        "tag_name": tag_name,
    }
    return template.format_map(_TemplateDict(values))


def compose_release_body(
    repo: str,
    tag_name: str,
    notes: str,
    *,
    name_template: str = DEFAULT_NAME_TEMPLATE,
    install_block: str = "",
    assets_line: str = "",
    changelog_path: str = "CHANGELOG.md",
    changelog_url: str = "",
) -> str:
    """Compose the release body from its parts (P36-017), in a fixed order.

    The five parts, in order: the product heading rendered from
    ``name_template``, the CHANGELOG ``notes``, the optional ``### Install``
    block, the optional assets line, and the CHANGELOG link. The install block
    and assets line are business data (a per-repository declaration), never
    engine defaults: an empty value contributes nothing, not an empty heading.

    The composer lives in the engine so that every caller — the webhook path,
    the shipped workflow and the attach CLI — gets the same body without
    restating it, and so that :meth:`ReleaseHandler.publish_release` can run the
    audience gate on the FINAL body on every destination (REA-018, REA-012 D1).

    ``changelog_url`` is supplied by the caller: the engine holds no canonical
    host. When it is empty the CHANGELOG link is omitted rather than invented —
    a body without a link is still the composed body and still carries the
    declared install block.
    """
    body = f"## {render_release_name(name_template, repo, tag_name)}\n\n{notes}\n"
    if install_block:
        body += f"### Install\n{install_block}\n\n"
    if assets_line:
        body += f"{assets_line}\n\n"
    if changelog_url:
        body += (
            f"See [{changelog_path}]({changelog_url})"
            f" for all changes.\n"
        )
    return body


@dataclass
class PublicationReport:
    """Queryable record of one release published outward to its destinations.

    A release is one build published to every destination resolved from config
    (REL-010). A destination that fails mid-publication is recorded in
    ``failed`` and the remaining destinations still run, so a partial
    publication is a state an operator can read — the mirror is behind — rather
    than a silent success. Serializes to a plain dict via :meth:`to_dict` so a
    cockpit can query it without parsing log lines.
    """

    repo: str = ""
    tag_name: str = ""
    published: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    # Destinations whose existing release was converged to the intended state
    # (D1): title, body or missing files written. An object authored by
    # another account is converged the same way. Not failures: they are not in
    # ``failed``.
    supplemented: list[str] = field(default_factory=list)
    # label -> what an operator needs to read: the HTTP status and the
    # destination's existing release id (409/422), or what differs on an
    # existing release (incomplete). Both labels are also in ``failed``.
    failure_details: dict[str, str] = field(default_factory=dict)
    # Destinations whose existing release for the tag already is the intended
    # state, so nothing was written: recorded as up to date, never edited and
    # never duplicated. A release from ANOTHER publisher is converged like any
    # other (D1, superseding P36-003); only a complete one lands here.
    # Not failures: they are not in ``failed``.
    up_to_date: list[str] = field(default_factory=list)
    # destination label -> who made the release found for the tag there:
    # ``engine`` (the account named by ``publisher_login``) or ``other``.
    publishers: dict[str, str] = field(default_factory=dict)
    # P36-017 criterion 5: destinations skipped because the tag is an RC
    # tag that must not reach a public destination.
    rc_skipped: list[str] = field(default_factory=list)
    # P36-018 criterion 1: body state per destination (written, supplemented,
    # already_equal, or failed with the named difference).
    body_states: dict[str, str] = field(default_factory=dict)
    # REA-014: destination label -> the declared release-object files found on
    # read-back, each as ``"<name> sha256:<hex>"`` of the build's own bytes.
    # Empty when the repo declares no release-object asset.
    verified: dict[str, list[str]] = field(default_factory=dict)
    # REA-016: destination label -> the manifest pieces still on their way,
    # each as ``"<name> producer=<forge> since=<iso>"``. A pending piece is
    # not a failure: it is a github-produced asset inside the deadline.
    pending: dict[str, list[str]] = field(default_factory=dict)
    # REA-017: destination label -> the github-produced files pulled into it,
    # each as ``"<name> sha256:<hex>"`` of the GitHub digest and the bytes
    # attached. Empty when the switch is off (D4's default) or nothing was
    # pulled. Kept out of :meth:`to_dict`, which stays as it was.
    pulled: dict[str, list[str]] = field(default_factory=dict)
    # REA-017: destination label -> the host's free-space reading, as
    # ``"free_bytes=<n>"``. Absent when no reading could be made; that is
    # evidence, never a failure.
    free_space: dict[str, str] = field(default_factory=dict)

    @property
    def publisher(self) -> dict[str, str]:
        """Who made the release found for this tag, per destination.

        Returns the ``publishers`` dict mapping destination labels to
        ``engine`` or ``other``. An empty dict means no attribution was
        possible (no publisher_login supplied, or no release existed).
        """
        return dict(self.publishers)

    @property
    def partial(self) -> bool:
        """True when at least one destination failed to publish."""
        return bool(self.failed)

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.repo,
            "tag_name": self.tag_name,
            "published_destinations": list(self.published),
            "failed_destinations": list(self.failed),
            "up_to_date_destinations": list(self.up_to_date),
            "publishers": dict(self.publishers),
            "partial": self.partial,
            "rc_skipped_destinations": list(self.rc_skipped),
            "body_states": dict(self.body_states),
        }


class ArtifactDirError(ValueError):
    """``release.artifact_dir`` is absolute or leaves the artifact root.

    Raised before any write, so nothing is attached and no tag is pushed.
    """


class MissingReleaseContextError(RuntimeError):
    """A tag push reached the release path with no way to publish it.

    The webhook path no longer creates a bare release on the event's own forge.
    Without a :class:`ReleaseContext` there are no gates' inputs, no identity
    and no destinations, so the push is refused before any release object
    exists.
    """


class MissingOpsYamlError(RuntimeError):
    """The tag carries no readable ``.ops.yaml``: no destinations can be named."""


class MissingReleaseDestinationsError(RuntimeError):
    """``.ops.yaml`` at the tag declares no destination with the release role."""


@dataclass
class TagIdentitySpec:
    """Inputs of the OE-008 tag identity step (:func:`push_canonical_tag`).

    ``canonical_token`` reaches git through the environment, never argv or a
    URL; ``mirror_remote`` is used token-free; ``mirror_token``, when given,
    is passed through the environment, never argv or URL (P36-002). ``runner``
    is the git runner injection point (real git when ``None``).
    """

    repo_dir: str
    canonical_url: str
    canonical_token: str
    mirror_remote: str
    runner: Optional[Runner] = None
    mirror_token: str = ""


@dataclass
class ReleaseContext:
    """Everything a tag-push release needs besides the event itself.

    ``ops_config`` is the Layer-2 config the destinations resolve from; the
    Layer-3 ``.ops.yaml`` is read from the pushed tag and merged over it.
    ``ticket_prefixes`` is the organisation's tracker vocabulary for the
    audience gate (empty: the gate refuses nothing). ``adapters`` is the test
    injection point of :meth:`ReleaseHandler.publish_release`.
    """

    ops_config: OpsEngineConfig
    artifact_dir: str | Path
    identity: TagIdentitySpec
    token: str = ""
    webhook_secret: str = ""
    base_url: str = ""
    name_template: Optional[str] = None
    ticket_prefixes: Iterable[str] = ()
    prerelease: bool = False
    adapters: Optional[list[ForgeAdapter]] = None
    credentials: Optional[dict[str, Credential]] = None
    audit: Optional[list[str]] = None
    publisher_login: str | dict[str, str] = ""
    # REA-016: read-only channel probe, the same injection point as
    # ``publish_release``'s. Omitted, the shipped HttpxChannelReader runs.
    channel_reader: object = None
    # P36-017: per-repository release body parts. The install block and assets
    # line come from a per-repository declaration (business data, for example a
    # key in the repository's .ops.yaml), never from engine defaults.
    release_body_install_block: str = ""
    release_body_assets_line: str = ""


def _resolve_artifact_dir(root: str | Path, configured: Optional[str]) -> Path:
    """Resolve ``release.artifact_dir`` under the artifact ``root``, or refuse.

    ``configured`` comes from the layover's own :class:`ReleaseConfig`; ``None``
    means the root itself. The result must stay inside ``root`` once symlinks
    and ``..`` are resolved. A directory that does not exist is fine: it
    attaches nothing.
    """
    if not configured:
        return Path(root)
    if Path(configured).is_absolute() or ".." in Path(configured).parts:
        raise ArtifactDirError(
            f"ArtifactDirError: release.artifact_dir {configured!r} must be a "
            "relative path inside the artifact root; nothing attached."
        )
    resolved_root = Path(root).resolve()
    candidate = (resolved_root / configured).resolve()
    if candidate != resolved_root and resolved_root not in candidate.parents:
        raise ArtifactDirError(
            f"ArtifactDirError: release.artifact_dir {configured!r} resolves "
            "outside the artifact root; nothing attached."
        )
    return candidate


def _destination_label(destination: Destination) -> str:
    """Name a destination for a report: forge and target, joined.

    Two destinations may carry the same ``repo`` string on different forges, so
    the forge is part of the label; ``github:org/repo`` and ``forgejo:org/repo``
    name two distinct targets.
    """
    return f"{destination.forge}:{destination.repo}"


class ReleaseHandler:
    """Creates releases when tags are pushed or labeled PRs are merged.

    Relation to the release gate: the gate (``.forgejo/workflows/release-gate.yml``
    calling ``scripts/version-sync.py check-tag``) runs in CI at push time, before
    any release object exists, and it runs first. It compares the pushed tag against
    the repository's declared source of truth and turns the run red on any mismatch,
    so a tag whose version lags its content is refused at the gate. This handler is
    the runtime engine that later turns an accepted tag into a release object; it
    does not re-run the gate itself.

    If the gate is absent (no release-gate workflow wired, or the workflow removed),
    nothing in this handler substitutes for it: a mismatched tag would pass through
    and a release object would be created for a version that does not match the
    source of truth. The gate is the only place that refuse happens.
    """

    @staticmethod
    async def process_event(
        adapter: ForgeAdapter,
        event: dict[str, Any],
        config: ReleaseConfig,
        context: Optional[ReleaseContext] = None,
    ) -> None:
        if not config.enabled:
            return

        event_type = event.get("event_type")
        action = event.get("action")
        repo = event.get("repo")
        raw = event.get("raw", {})

        if not repo:
            return

        # Trigger 1: Tag push
        if event_type in ("push", "create") and config.trigger in ("tag_push", "both"):
            tag_name = _extract_tag_name(event_type, raw)
            if tag_name and fnmatch.fnmatch(tag_name, config.tag_pattern):
                if context is None:
                    raise MissingReleaseContextError(
                        f"MissingReleaseContextError: tag {tag_name} pushed on "
                        f"{repo} but no ReleaseContext was supplied; refusing "
                        "before any release object exists."
                    )
                await _release_tag(adapter, repo, tag_name, config, context)
                return

        # Trigger 2: PR merged with label
        if (
            event_type == "pull_request"
            and action == "closed"
            and raw.get("pull_request", {}).get("merged")
            and config.trigger in ("merge_label", "both")
        ):
            if config.create_tag_on_merge:
                # Try to detect version bump and auto-tag
                logger.info(f"PR merged on {repo}, create_tag_on_merge is enabled (not yet implemented)")

    @staticmethod
    async def publish_release(
        config: OpsEngineConfig,
        repo: str,
        tag_name: str,
        release_notes: str,
        artifact_dir: str | Path,
        *,
        token: str = "",
        webhook_secret: str = "",
        base_url: str = "",
        draft: bool = False,
        prerelease: bool = False,
        name_template: str | None = None,
        adapters: list[ForgeAdapter] | None = None,
        repo_dir: str | Path | None = None,
        roles: Iterable[str] | None = None,
        skip_existing: bool = False,
        audit: Optional[list[str]] = None,
        credentials: dict[str, Credential] | None = None,
        publisher_login: str | dict[str, str] = "",
        release_body: str | None = None,
        ticket_prefixes: Iterable[str] | None = None,
        channel_reader: object = None,
        asset_downloader: object = None,
        free_space_reader: object = None,
        changelog_url: str = "",
        selected_only: bool = False,
        files_attached_later: bool = False,
    ) -> "PublicationReport":
        """Publish a built release to every destination resolved from config.

        The whole job (ADP-003): one build, published outward, nothing
        re-downloaded (REL-010). The destinations come from the config layer via
        :func:`resolve_destinations`; each is turned into an adapter via
        :func:`adapters_for` (ADP-002); for each, the release is created and
        every artifact in ``artifact_dir`` is attached (ADP-001).

        ``artifact_dir`` is the local directory of built artifacts; its files are
        read from disk and attached verbatim. Nothing is downloaded.

        A destination that fails mid-publication is recorded in the returned
        :class:`PublicationReport` under ``failed`` and the remaining
        destinations still run, so a partial publication is a reported state an
        operator can see — the mirror is behind — rather than an exception that
        vanishes or a silent success.

        ``adapters`` is an optional injection point for tests: when omitted, the
        adapters are constructed from the resolved destinations; when supplied,
        they are used in destination order. It never changes the destination
        resolution, which always runs.

        ``repo_dir`` is a directory holding the Layer-3 ``.ops.yaml`` to merge
        over the Layer-2 config (the webhook path writes the file it read at
        the tag there). ``roles`` keeps only destinations whose role is listed;
        ``None`` keeps all.

        ``skip_existing`` adds a pre-flight check that makes publication
        idempotent per destination: when the destination already holds a release
        for ``tag_name`` it is recorded in ``skipped`` and nothing is created or
        uploaded there, so a redelivered event is a no-op for it. The check runs
        on the destination's own adapter (each destination answers for itself).

        A duplicate answer to the create call is continued from whether or not
        ``skip_existing`` was given (REA-011): 409 on Forgejo, 422 on GitHub,
        which mean the destination already holds a release for the tag in some
        state — a draft, or a row the token's list does not show. The existing
        release is resolved by tag for any state and judged like one the
        pre-flight check found; the audit line of that judgement names the
        duplicate answer (``http=<status> existing_release_id=<id>``), so this
        is never a failure.

        ``audit`` follows the ``MirrorHandler.push_event`` convention: when a
        list is given, one line per destination is appended to it
        (``release-publish tag=... dest=... result=published|failed|skipped|incomplete``).
        A destination skipped because its release already exists is not a
        failure, unless that release is incomplete (its title is not the gated
        title, or it lacks assets of this build): it is then recorded in
        ``failed`` and ``incomplete`` names what differs. A 422 that is not a
        duplicate answer (GitHub's generic validation failure, a code other
        than ``already_exists``) is a failure and carries ``http=<status>
        existing_release_id=<id>``, in the audit line and in the notification.

        An existing release is converged to the intended state (REA-012,
        decision D1, which supersedes C1's "existing object only recorded"):
        for the declared tag the title is set per the name template and the
        body to the CHANGELOG body, and the object is never deleted or
        re-created. An object with another title is PATCHed to the template
        title; an empty body is filled with the CHANGELOG body; the audit line
        names the old and the new title and lists the files attached. When the
        title is equal ignoring case and whitespace, the notes of this build
        (equal after stripping) are in place and only files are missing, it is
        supplemented: the title is corrected and exactly the missing files are
        uploaded. It is then listed in ``supplemented`` and the audit line
        reads ``result=supplemented``. Files already attached are untouched;
        nothing is re-created or deleted. When any destination failed, one
        warning line is logged for the whole call (the engine has no event
        log, D20).

        The body is composed by the ENGINE (REA-018): the product heading, the
        ``release_notes``, the ``### Install`` block and assets line declared by
        the repository (``release_body_install_block`` /
        ``release_body_assets_line``, read through the same Layer 2 + Layer-3
        merge the destinations come from) and, when ``changelog_url`` is
        given, the CHANGELOG link. A caller that passes no ``release_body``
        therefore still publishes the declared install block — the author does
        not repeat it in the CHANGELOG.

        ``release_body`` is an optional override: when given, it is written
        verbatim instead of the composed body (a caller that has already
        composed a body and wants exactly that one). ``release_notes`` remains
        the CHANGELOG section, and the supplement rule compares against
        whichever body this call writes.

        With ``ticket_prefixes`` given, the external-audience gate runs on that
        final body per destination before any write: a body that names the
        author's tracker writes nothing on that destination and fails it by
        name, while a destination with a clean body still publishes.
        ``process_event`` keeps raising the refusal from its own gate before
        any destination is considered; this path records it. When
        ``ticket_prefixes`` is omitted, the repository's declared
        ``tracker_prefixes`` (Layer 2 + Layer 3) are used — an empty
        declaration refuses nothing.

        ``publisher_login`` is the login the engine publishes as (P36-003). A
        repository can have two publishers — the engine and a repository-local
        workflow — so the release object's own ``author.login`` is read and
        the report's ``publisher`` says ``engine`` or ``other``. Attribution
        does NOT exempt an object from judgement: decision D1 supersedes
        P36-003's "recorded only", so a release authored by another account is
        converged to the intended state (title per the template, the CHANGELOG
        body, the missing files) exactly like one without an author; it is
        edited in place, never deleted or duplicated. A foreign release that
        already IS the intended state writes nothing and is recorded in
        ``up_to_date``. Without the parameter the engine cannot
        attribute a release and every release found is judged as before. An
        undeterminable author degrades to ``other``, never to a false
        ``engine``.

        A ``dict[str, str]`` maps credential-variable names to logins (one
        login per destination, P36-003 design C1). Any dict (including an
        empty one) means per-destination mode: a destination whose
        credential_variable is absent or maps to an empty string means the
        derivation failed for that destination and it is failed by name;
        nothing is supplemented, edited or duplicated (fail closed).

        ``credentials`` is a per-destination credential mapping (ADP-011):
        each destination's forge value maps to its own :class:`Credential`,
        so a Forgejo destination never receives the GitHub token and vice
        versa (P36-002). Omitted or ``None`` falls back to the legacy shared
        ``token``/``webhook_secret`` pair.

        ``channel_reader`` is an optional injection point for tests: an object
        with ``async present_at(channel, name, version)``. Omitted, the shipped
        read-only :class:`HttpxChannelReader` probes PyPI, ghcr and the
        Homebrew tap with ``GET`` only.

        ``asset_downloader`` and ``free_space_reader`` are the REA-017
        injection points, the same shape: an object with ``async
        download(adapter, repo, asset) -> bytes`` and one with ``async
        free_bytes(destination) -> int | None``. Omitted, the shipped
        read-only :class:`HttpxAssetDownloader` reads the GitHub asset with the
        adapter's own credential and :class:`HttpxFreeSpaceReader` answers
        ``None`` unless a source is declared. The pull runs only when the
        repository declares ``release.forgejo_assets: pull`` (D4: off by
        default) and the GitHub release already carries the declared piece.

        ``selected_only`` says the caller narrowed the run to a subset of the
        destinations (``release_attach --destination``). A manifest piece the
        manifest assigns only to a destination outside the run is then neither
        demanded nor read back here (RA-005): the selected destination is asked
        only for the pieces the manifest assigns to it. With the default
        ``False`` every destination is judged exactly as the full run always
        did, so the same fixture keeps its previous verdicts.

        ``files_attached_later`` says the caller is not the builder: the
        tag-push path creates the release object while the repository's own
        release workflow still builds the files and attaches them (D2). A
        declared or manifest file that is absent and not part of this run's
        ``artifact_dir`` is then ``pending`` until the deadline
        (``release.manifest.deadline_minutes``, 60 by default) and failed
        after it. The default ``False`` requires it at once, which is what
        ``ops-engine-release-attach`` needs.

        Raises:
            ValueError: a supplied ``adapters`` list does not match the resolved
                destination count.
        """
        destinations = _resolve_publish_destinations(config, repo, repo_dir, roles)

        release_name = render_release_name(
            name_template or DEFAULT_NAME_TEMPLATE, repo, tag_name
        )
        artifacts = _collect_artifacts(artifact_dir)
        # REA-014: the release-object files this repo declares, resolved from
        # the same Layer 2 + ``.ops.yaml`` merge the destinations come from.
        # Empty: nothing to verify, and the destination keeps its historic
        # single audit line.
        declared = _declared_release_asset_names(config, repo, repo_dir, tag_name)
        # REA-016: the manifest's pieces per destination label. None means the
        # repo declares no manifest, so every asset is forgejo-produced and
        # required at once (the REA-014 behaviour, unchanged).
        manifest = _resolved_manifest(config, repo, repo_dir)
        requirements = (
            _manifest_requirements(manifest, repo, tag_name)
            if manifest is not None else {}
        )
        # REA-018: the body is composed HERE, in the engine, from the parts the
        # repository declares (Layer 2 merged with its ``.ops.yaml``). A caller
        # that passes raw notes and no body therefore still publishes the
        # declared install block on every destination — the author does not
        # repeat it in the CHANGELOG. A caller that supplies ``release_body``
        # overrides the composition verbatim. With nothing declared (and no
        # ``changelog_url``) the historical path stands: the body is the raw
        # notes and the supplement check keys on them.
        install_block, assets_line, changelog_path = _declared_release_body_parts(
            config, repo, repo_dir
        )
        if release_body is not None:
            effective_body: str | None = release_body
        elif install_block or assets_line or changelog_url:
            effective_body = compose_release_body(
                repo,
                tag_name,
                release_notes,
                name_template=name_template or DEFAULT_NAME_TEMPLATE,
                install_block=install_block,
                assets_line=assets_line,
                changelog_path=changelog_path,
                changelog_url=changelog_url,
            )
        else:
            effective_body = None
        # RA-004: a run that supplies no notes source has nothing to compare an
        # existing release's body against. ``release_notes`` empty and no body
        # composed (nothing declared and no ``changelog_url``) means exactly
        # that: the body is left untouched and only the title and the files are
        # judged. With a notes source — non-empty notes, or a composed/passed
        # body — the comparison and the refusal stand (D3).
        compare_body = bool(release_notes.strip()) or effective_body is not None
        # The gate vocabulary: an explicit argument wins; omitted, the
        # repository's own declaration (Layer 2 + Layer 3) is used, and an
        # empty declaration refuses nothing.
        gate_prefixes = (
            list(ticket_prefixes)
            if ticket_prefixes is not None
            else _declared_tracker_prefixes(config, repo, repo_dir)
        )
        # REA-017 (D4): the pull of GitHub-built assets is armed per repository
        # and off unless declared. The pieces it may pull are the manifest's
        # github-produced entries; with no manifest there is nothing the
        # engine knows how to fetch.
        pull_armed = _declared_forgejo_assets(config, repo, repo_dir) == "pull"
        pull_pieces: dict[str, str] = {}
        if pull_armed and manifest is not None:
            for entry in manifest.assets:
                if entry.producer == "github":
                    pull_pieces[_render_asset_name(entry.name, tag_name)] = (
                        entry.producer
                    )
        downloader = (
            asset_downloader
            if asset_downloader is not None
            else HttpxAssetDownloader()
        )
        free_reader = (
            free_space_reader
            if free_space_reader is not None
            else HttpxFreeSpaceReader(
                source_url=_declared_free_space_url(config, repo, repo_dir)
            )
        )
        now = datetime.now(timezone.utc)
        # The files this run expects from somebody else. A file it built itself
        # is its own to deliver and is never waited for.
        awaited: frozenset[str] = frozenset()
        if files_attached_later:
            expected = set(declared)
            for pieces in requirements.values():
                expected.update(piece_name for piece_name, _ in pieces)
            awaited = frozenset(expected - {built for built, _ in artifacts})
        deadline_minutes = _deadline_minutes(manifest)

        report = PublicationReport(repo=repo, tag_name=tag_name)
        # Destinations this run read back, and the release clock the pending
        # deadline runs from: the first release object's own created_at.
        seen: set[str] = set()
        observed_since: list[Optional[datetime]] = [None]
        # The clock the pending deadline runs from is the release object's own
        # created_at. A manifest destination this run does not visit (a
        # github-built piece on a github destination another workflow owns)
        # has no object to read here: without a clock its pieces stay pending,
        # never red and never on another destination's clock.

        async def _verify(adapter: ForgeAdapter, destination: Destination,
                          label: str) -> bool:
            """Check a destination after publication; True if it audited itself.

            Without a manifest this is the REA-014 read-back: every declared
            file must be attached, and a failure is ``verify-failed``. With a
            manifest each piece carries a producer: a github-produced piece
            still on its way is pending inside the deadline and red after it,
            while a forgejo-produced piece is required at once (D4/D5).
            """
            # A destination the judgement just failed (an incomplete object) is
            # not verified — its outcome already names the difference, and a
            # second line saying the set looked right would contradict it.
            if label in report.failed:
                return True
            # No manifest: the REA-014 read-back, unchanged. With nothing
            # declared either there is nothing to check and the destination
            # keeps its historic single ``published`` line.
            if manifest is None:
                if not declared:
                    return False
                await _verify_destination_assets(
                    adapter, destination, report, audit, tag_name, label,
                    declared, artifacts, awaited=awaited,
                    deadline_minutes=deadline_minutes, now=now,
                )
                return True
            # A manifest that names no piece for this destination leaves it
            # alone (D4: a GitHub-built binary stays on GitHub). A declared
            # REA-010 file is still a build file and is still read back.
            pieces = requirements.get(label, ())
            if not pieces and not declared:
                # Nothing is required on this destination, but its release
                # object is the run's release and therefore carries the clock
                # the pending deadline runs from. Read it (read-only) and keep
                # the destination's historic single ``published`` line.
                if observed_since[0] is None:
                    observed_since[0] = await _destination_clock(
                        adapter, destination, tag_name
                    )
                return False
            try:
                found = await adapter.find_release(destination.repo, tag_name)
                if not isinstance(found, dict) or found.get("id") is None:
                    _fail_verification(
                        report, audit, tag_name, label,
                        [f"release for {tag_name} not found after publication"],
                    )
                    return True
                assets = await adapter.list_release_assets(
                    destination.repo, found["id"]
                )
            except Exception as exc:  # noqa: BLE001 (record — the report, not abort)
                _fail_verification(
                    report, audit, tag_name, label, [f"read-back failed: {exc}"]
                )
                return True
            # The pending deadline runs from the release object's own creation
            # time; a destination that does not report one starts the clock at
            # this run, which can only make a piece pending for longer, never
            # red sooner.
            since = parse_timestamp(found.get("created_at")) or now
            if observed_since[0] is None:
                observed_since[0] = since
            seen.add(label)
            _judge_manifest_pieces(
                report, audit, tag_name, label, manifest, pieces, declared,
                assets, artifacts, since, now, selected_only=selected_only,
                awaited=awaited, published_since=_release_clock(found) or now,
            )
            return True

        async def _pull_after_write(
            adapter: ForgeAdapter,
            destination: Destination,
            label: str,
        ) -> None:
            """Pull the github-produced pieces into ``label`` (REA-017).

            Runs on every path that leaves the Forgejo release in place —
            created now, already present, or found through a duplicate answer
            — because a piece that was still on its way at the first run is
            pulled by a later one. Off by default (D4) and only for the
            forgejo destination; a destination the judgement just failed is
            left exactly as that judgement recorded it.
            """
            if not (pull_armed and destination.forge == "forgejo"):
                return
            if label in report.failed:
                return
            if pull_pieces:
                await _pull_github_assets(
                    adapter, destination, report, audit, tag_name,
                    label, pull_pieces, paired, downloader,
                )
            await _record_free_space(
                free_reader, destination, label, report, audit, tag_name
            )

        if adapters is not None:
            if len(adapters) != len(destinations):
                raise ValueError(
                    f"publish_release resolved {len(destinations)} destinations but "
                    f"received {len(adapters)} adapters"
                )
            paired: list[tuple[Destination, ForgeAdapter]] = list(
                zip(destinations, adapters)
            )
        elif credentials is not None:
            # P36-002 criterion 3: build per-destination; a missing credential
            # fails only that destination and leaves others running.
            paired = []
            for destination in destinations:
                try:
                    paired.append(
                        (
                            destination,
                            adapters_for(
                                [destination],
                                base_url=base_url,
                                credentials=credentials,
                            )[0],
                        )
                    )
                except MissingCredentialError as exc:
                    label = _destination_label(destination)
                    report.failed.append(label)
                    report.failure_details[label] = str(exc)
                    report.body_states[label] = f"failed: {exc}"
                    logger.error(
                        f"partial publication: {label} "
                        f"failed: {exc}"
                    )
        else:
            paired = list(
                zip(
                    destinations,
                    adapters_for(
                        destinations,
                        token=token,
                        webhook_secret=webhook_secret,
                        base_url=base_url,
                    ),
                )
            )

        # P36-017 criterion 5: RC tag guard. A tag matching vX.Y.Z-rc.N
        # is not created, written or mirrored on any public destination.
        # The destination is skipped with one named log line and the run
        # summary lists the reason.
        _is_rc = _RC_TAG_RE.match(tag_name)

        for destination, adapter in paired:
            label = _destination_label(destination)
            # A release destination without explicit visibility is public
            # (the RC guard must not let an undeclared visibility bypass it).
            _is_public = (
                destination.visibility == "public"
                or (destination.visibility == "" and destination.role == "release")
            )
            if _is_rc and _is_public:
                reason = (
                    f"RC tag {tag_name} skipped on public destination "
                    f"{label} (LVC-305 pending)"
                )
                logger.info(reason)
                report.rc_skipped.append(label)
                report.body_states[label] = "rc_skipped"
                _audit_destination(audit, tag_name, label, "rc-skipped", reason)
                continue
            per_dest_login = _resolve_publisher_login(publisher_login, destination)
            if per_dest_login is None:
                # Per-destination mode and the login is unavailable: fail
                # this destination by name, fail closed (P36-003 design C1).
                logger.error(
                    f"partial publication: {label} failed: no publisher_login "
                    f"for credential_variable {destination.credential_variable!r}"
                )
                report.failed.append(label)
                report.body_states[label] = "failed: publisher_login unavailable"
                report.failure_details[label] = (
                    f"publisher_login unavailable for credential_variable "
                    f"{destination.credential_variable!r}"
                )
                _audit_destination(audit, tag_name, label, "failed",
                                  f"publisher_login unavailable for "
                                  f"credential_variable {destination.credential_variable!r}")
                continue
            # REA-012 (D1): the external-audience gate runs on the FINAL body
            # before any write on this destination, and only this destination
            # is refused when the body names the author's tracker. REA-018
            # moved composition into this function, so the body judged here is
            # the one this call writes, on every destination — a body a caller
            # passed (§ override) or one composed from the repository's
            # declaration — and it is judged per destination because one
            # refused body must not stop another destination whose body is
            # clean.
            if effective_body is not None and gate_prefixes:
                try:
                    check_release_notes_audience(effective_body, gate_prefixes)
                except ReleaseNotesAudienceError as exc:
                    logger.error(f"partial publication: {label} failed: {exc}")
                    report.failed.append(label)
                    report.body_states[label] = f"failed: {exc}"
                    report.failure_details[label] = str(exc)
                    _audit_destination(audit, tag_name, label, "failed", str(exc))
                    continue
            try:
                if skip_existing and await adapter.release_exists(
                    destination.repo, tag_name
                ):
                    await _judge_existing_release(
                        adapter, destination, report, audit, tag_name, label,
                        release_name, release_notes, artifacts, per_dest_login,
                        release_body=effective_body,
                        compare_body=compare_body,
                    )
                    await _pull_after_write(adapter, destination, label)
                    await _verify(adapter, destination, label)
                    continue
                duplicate_detail = await _publish_to_destination(
                    adapter,
                    destination,
                    tag_name=tag_name,
                    release_name=release_name,
                    release_notes=release_notes,
                    artifacts=artifacts,
                    draft=draft,
                    prerelease=prerelease,
                    body_override=effective_body,
                )
                if duplicate_detail is not None:
                    # The create call answered a duplicate: the destination
                    # already holds the release, whether or not the pre-flight
                    # lookup could see it (a draft, or no write access to the
                    # list), or, on Forgejo, the create answered 201 but the
                    # read-back shows another writer's title or notes on the
                    # same release. Continue with that object, the same judgement as
                    # for a release the lookup showed (REA-011, OE-042a).
                    await _judge_existing_release(
                        adapter, destination, report, audit, tag_name, label,
                        release_name, release_notes, artifacts, per_dest_login,
                        release_body=effective_body,
                        duplicate_detail=duplicate_detail,
                        compare_body=compare_body,
                    )
                    await _pull_after_write(adapter, destination, label)
                    await _verify(adapter, destination, label)
                    continue
            except Exception as exc:  # noqa: BLE001 (record — the report, not abort)
                logger.error(f"partial publication: {label} failed: {exc}")
                report.failed.append(label)
                report.body_states.setdefault(label, f"failed: {exc}")
                detail = await _conflict_detail(adapter, destination, tag_name, exc)
                # The report's ``failure`` is never empty for a failed
                # destination: a 409/422 names the existing release, any
                # other HTTP error names its status, path, release id and
                # attempt (OE-104). The audit line keeps the conflict detail.
                failure = detail or upload_failure_detail(exc) or (
                    f"{type(exc).__name__}: {exc}"
                )
                report.failure_details[label] = failure
                _audit_destination(audit, tag_name, label, "failed", detail)
            else:
                report.published.append(label)
                report.body_states[label] = "written"
                if per_dest_login:
                    # The release this call created is the engine's own.
                    report.publishers[label] = "engine"
                # REA-017: with the switch on, pull the github-produced
                # pieces into this Forgejo release, after the GitHub release
                # already holds them and only when their digest matches.
                await _pull_after_write(adapter, destination, label)
                # REA-014: check the published set on read-back before the
                # destination counts as published. With nothing declared this
                # skips and the line stays ``result=published``.
                audited = await _verify(adapter, destination, label)
                if not audited:
                    _audit_destination(audit, tag_name, label, "published")

        # REA-016: a manifest destination this run did not visit (D4: the
        # github-built piece on a github destination another workflow owns) is
        # still named. This run holds no evidence about it — it never read
        # that destination — so the piece is pending, never red and never
        # published.
        if manifest is not None and requirements:
            for label, pieces in requirements.items():
                if (
                    label in seen
                    or label in report.failed
                    or label in report.rc_skipped
                ):
                    continue
                # This run read nothing on this destination, so there is no
                # evidence that any piece is absent — only that it is not part
                # of this run. Every piece is pending; an unread destination
                # is never red, and never takes another destination's clock:
                # the clock it would borrow was read elsewhere and says
                # nothing about this destination, so the run's own time stands.
                pending = [
                    f"{name} producer={producer} since={now.isoformat()}"
                    for name, producer in pieces
                ]
                _record_pending(report, audit, tag_name, label, pending)

        # REA-016: the manifest's channels are judged read-only — a present
        # channel is satisfied, an absent one follows its producer, and an
        # unprobeable one (winget, or any read error) is manual, never a
        # failure. A channel has no release object of its own, so it runs on
        # the run's clock when no release clock was observed.
        if manifest is not None and manifest.channels:
            await _judge_channels(
                report, audit, tag_name, manifest, now, observed_since[0],
                channel_reader,
            )

        if report.partial:
            logger.warning(
                f"release-partial tag={tag_name} repo={repo} "
                f"published={report.published} failed={report.failed}"
            )
        return report


def _audit_destination(
    audit: Optional[list[str]],
    tag_name: str,
    label: str,
    result: str,
    detail: str = "",
) -> None:
    if audit is not None:
        line = f"release-publish tag={tag_name} dest={label} result={result}"
        audit.append(f"{line} {detail}" if detail else line)


def _supersede_audit(
    audit: Optional[list[str]], tag_name: str, label: str
) -> None:
    """Drop earlier audit lines for the same destination of the same tag.

    A destination gets one outcome: when verification fails a destination
    whose judgement already appended a line, that line described a superseded
    state and must not stay beside ``result=verify-failed``.
    """
    if audit is None:
        return
    prefix = f"release-publish tag={tag_name} dest={label} "
    audit[:] = [line for line in audit if not line.startswith(prefix)]


def _with_duplicate(duplicate_detail: str, detail: str) -> str:
    """Put the duplicate answer first: ``http=<status>
    existing_release_id=<id>``, then what the existing release holds.

    ``duplicate_detail`` is empty on the pre-flight path, where the line keeps
    exactly the detail it had before (REA-011).
    """
    return f"{duplicate_detail}; {detail}" if duplicate_detail else detail


async def _conflict_detail(
    adapter: ForgeAdapter,
    destination: Destination,
    tag_name: str,
    exc: Exception,
    *,
    confirmed: bool = False,
) -> str:
    """Name the HTTP status and the destination's existing release id.

    Only for a destination that answered 409 or 422 (or, ``confirmed`` by the
    adapter after a lookup showed the release, a Forgejo tag-race 5xx): ``http=<status>
    existing_release_id=<id>``. The id comes from a lookup that must not hide
    the original failure, so a lookup error or a missing release gives
    ``existing_release_id=unknown``. Any other failure has no detail.
    """
    if not isinstance(exc, httpx.HTTPStatusError):
        return ""
    status = exc.response.status_code
    if status not in (409, 422) and not confirmed:
        return ""
    release_id: object = "unknown"
    try:
        found = await adapter.find_release(destination.repo, tag_name)
        if isinstance(found, dict) and found.get("id") is not None:
            release_id = found["id"]
    except Exception as lookup_exc:  # noqa: BLE001 (the original error stays the story)
        logger.warning(f"could not look up the existing release of {destination.repo}: {lookup_exc}")
    return f"http={status} existing_release_id={release_id}"


async def _existing_release_problems(
    adapter: ForgeAdapter,
    destination: Destination,
    tag_name: str,
    release_name: str,
    artifacts: list[tuple[str, bytes]],
    release_notes: Optional[str] = None,
) -> list[str]:
    """What differs between the destination's release and this build.

    Compares the title with the gated ``release_name`` and the assets with the
    artifacts of this build: a missing name, and a name attached with another
    digest (or, where the forge exposes no digest, another size). An adapter
    that shows no release details (``find_release`` not a dict) gives no
    problems. Empty list: the existing release is the one this build would
    have made.

    When ``release_notes`` is given, a release whose notes differ (text after
    stripping) is reported as ``notes differ`` so the failure names it.
    """
    found = await adapter.find_release(destination.repo, tag_name)
    if not isinstance(found, dict):
        return []
    problems: list[str] = []
    # Both forges always carry ``body`` (null on GitHub for an empty one); an
    # object without the key is a detail-less stand-in and is not judged.
    if (
        release_notes is not None
        and "body" in found
        and (found["body"] or "").strip() != release_notes.strip()
    ):
        problems.append("notes differ from the notes of this build")
    title = found.get("name")
    if title != release_name:
        problems.append(f"title is {title!r}, expected {release_name!r}")
    missing, conflicts = _plan_attachments(found.get("assets"), artifacts)
    if missing:
        problems.append(f"missing assets: {', '.join(n for n, _ in missing)}")
    problems.extend(conflicts)
    if problems:
        problems.insert(0, f"existing_release_id={found.get('id', 'unknown')}")
    return problems


def _asset_sha256(data: bytes) -> str:
    """The build's own SHA-256, ``sha256:<hex>``, as GitHub reports a digest.

    Free: the bytes are on disk (REL-010), so no asset is ever downloaded to
    compute it.
    """
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _asset_difference(existing: dict, data: bytes) -> Optional[str]:
    """Why an attached asset is not the build's file, or None when it cannot
    be proven different.

    The forge's ``digest`` is compared where it is exposed (GitHub:
    ``sha256:<hex>``); a null or absent digest falls back to ``size``
    (Forgejo reports ``digest: null`` but ``size`` — measured 2026-07-28). An
    asset that carries neither cannot be proven different and stays a no-op;
    nothing is downloaded to try (REL-010).
    """
    digest = existing.get("digest")
    if isinstance(digest, str) and digest:
        expected = _asset_sha256(data)
        if digest.lower() != expected.lower():
            return f"digest is {digest}, expected {expected}"
        return None
    size = existing.get("size")
    if isinstance(size, int) and size != len(data):
        return f"size is {size}, expected {len(data)}"
    return None


def _plan_attachments(
    assets: Iterable[object], artifacts: list[tuple[str, bytes]]
) -> tuple[list[tuple[str, bytes]], list[str]]:
    """Split the build's files into what to upload and what conflicts.

    A name attached with the same digest (or the same size where the forge
    exposes no digest) is a no-op; the same name with another digest is a
    conflict and is never overwritten. Only names absent from the release are
    uploaded. Returns ``(missing, conflicts)``; both in artifact order.
    """
    attached = {
        a.get("name"): a
        for a in (assets or ())
        if isinstance(a, dict) and a.get("name") is not None
    }
    missing: list[tuple[str, bytes]] = []
    conflicts: list[str] = []
    for name, data in artifacts:
        existing = attached.get(name)
        if existing is None:
            missing.append((name, data))
            continue
        difference = _asset_difference(existing, data)
        if difference is not None:
            conflicts.append(f"asset {name} differs ({difference})")
    return missing, conflicts


class AssetUploadConflict(Exception):
    """A duplicate upload answer whose stored file is not this build's file.

    Carries the reason, naming the file. The destination fails with it; a
    stored file is never overwritten or deleted.

    ``release_id`` is the release the conflicting file was looked for on: after
    a 404 retry that is the current id, not the one the caller planned with.
    """

    release_id: object = None


def _moved_note(planned: object, landed: object) -> Optional[str]:
    """Name the release the files landed on when a 404 retry moved them.

    The decision to write was made about ``planned``; the retry resolved the
    tag again and wrote into ``landed``, whose title, notes and state were not
    judged. The report says so instead of naming only the planned release.
    """
    if landed == planned:
        return None
    return (
        f"files landed on release_id={landed} after a 404 retry "
        "(that release's title and notes were not judged)"
    )


def _conflict_id(exc: AssetUploadConflict, planned: object) -> object:
    """The release id a conflict was judged on: the retried one, else planned."""
    return planned if exc.release_id is None else exc.release_id


def _log_upload_attempt(
    destination: str,
    release_id: object,
    attempt: int,
    status: object,
    started: float,
) -> None:
    """One structured line per destination and upload attempt (OE-104).

    ``status`` is the HTTP status of the answer, or ``ok`` for a stored file,
    or the exception class for an error with no HTTP answer. The line is
    readable from the engine log alone, without the forge's own UI.
    """
    logger.info(
        "attach-attempt destination=%s release_id=%s attempt=%d status=%s "
        "duration_ms=%d",
        destination or "-",
        release_id,
        attempt,
        status,
        int((time.monotonic() - started) * 1000),
    )


def upload_failure_detail(exc: BaseException) -> str:
    """The report's ``failure`` text for an upload that ended in an HTTP error.

    ``http=<status> path=<url path without query> release_id=<id>
    attempt=<n>``; empty for an error that carries no HTTP answer. The release
    id and the attempt number are the ones :func:`_upload_asset_converging`
    recorded on the exception when its last attempt failed.
    """
    if not isinstance(exc, httpx.HTTPStatusError):
        return ""
    parts = [f"http={exc.response.status_code}"]
    try:
        parts.append(f"path={exc.request.url.path}")
    except RuntimeError:  # an error built without a request
        pass
    info = getattr(exc, "ops_engine_upload", None) or {}
    if info.get("release_id") is not None:
        parts.append(f"release_id={info['release_id']}")
    if info.get("attempt") is not None:
        parts.append(f"attempt={info['attempt']}")
    # A create the Forgejo adapter sent once more after an unexplained 500
    # (no release visible) and that failed again: the retry is named, and a
    # second server error is the wedged tag row measured on 2026-12-13.
    create = getattr(exc, "ops_engine_create", None) or {}
    if create.get("attempt") is not None:
        parts.append(
            f"create_attempt={create['attempt']} "
            f"after_http={create.get('first_status')}"
        )
        if exc.response.status_code >= 500:
            parts.append("no release visible (tag row probably wedged)")
    return " ".join(parts)


async def _upload_asset_converging(
    adapter: ForgeAdapter,
    repo: str,
    release_id: object,
    asset_name: str,
    data: bytes,
    *,
    destination: Optional[Destination] = None,
    tag_name: Optional[str] = None,
) -> object:
    """Upload one release asset, converging a concurrent attacher's work.

    Returns the id of the release the file ended up on: ``release_id``, or the
    current id after a 404 retry, so a caller uploading several files carries
    it on instead of paying one 404 per file.

    A duplicate answer to the upload (409/422) means another attacher stored
    the name between the listing and the upload (measured 2026-12-03: a
    harness attach and the real release run of one tag raced, and the loser's
    ``assets?name=...`` answered 422 from uploads.github.com). The release is
    re-listed instead: the same name with the same digest — or the same size
    where the forge exposes no digest (Forgejo) — is converged, nothing else
    is written and the file is present once. A different digest/size, or a
    name the re-listing does not show, raises :class:`AssetUploadConflict`
    naming the file.

    A 404 from the upload (measured 2026-11-30 on v2.5.2 and 2026-12-13 on
    v2.5.7: two runs of one tag started in the same second, the loser's
    ``uploads.github.com`` answer was 404) is retried once, and only when the
    tag is known: the release is read again by tag, its current id is
    resolved, the assets of that release are listed (a file a concurrent run
    stored is converged, not uploaded twice) and the missing file is uploaded
    to that id. A second failure propagates, so a genuine failure stays a
    failure; the release is never deleted or recreated. Any other error
    propagates at once.

    Known limit: the retry writes into whatever release the tag resolves to
    now. On the create path and on every supplement path the decision to write
    was made about the release seen earlier; the title, notes and state of the
    resolved release are not compared. Callers report the id the files landed
    on (:func:`_moved_note`, ``AssetUploadConflict.release_id``) instead of
    hiding the move. The 404 behaviour is measured on GitHub only; Forgejo's
    is not.

    Before the first attempt the release's files are listed again
    (:func:`_already_stored`): a name already stored with this build's bytes
    is not uploaded twice, one with other bytes is a conflict. That narrows
    the duplicate-upload window on Forgejo; it cannot close it.

    Every upload attempt logs one ``attach-attempt`` line. Every asset upload
    in this module goes through here; a stored file is never overwritten or
    deleted.
    """
    label = _destination_label(destination) if destination is not None else repo
    if await _already_stored(adapter, repo, release_id, asset_name, data, label):
        return release_id
    attempt = 1
    while True:
        started = time.monotonic()
        try:
            await adapter.upload_release_asset(
                repo_full_name=repo,
                release_id=release_id,
                asset_name=asset_name,
                data=data,
            )
            _log_upload_attempt(label, release_id, attempt, "ok", started)
            return release_id
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            _log_upload_attempt(label, release_id, attempt, status, started)
            exc.ops_engine_upload = {"release_id": release_id, "attempt": attempt}
            if status in (409, 422):
                break
            if status != 404 or not tag_name or attempt > 1:
                raise
            # The one retry: the release as it is now, by tag. A failing
            # lookup must not replace the 404 the report is about: the first
            # error propagates, the lookup error is its context.
            try:
                found = await adapter.find_release(repo, tag_name)
                if not isinstance(found, dict) or found.get("id") is None:
                    raise exc
                current_id = found["id"]
                assets = await adapter.list_release_assets(repo, current_id)
            except Exception as lookup_error:  # noqa: BLE001
                if lookup_error is exc:
                    raise
                raise exc from lookup_error
            release_id = current_id
            if any(
                isinstance(asset, dict) and asset.get("name") == asset_name
                for asset in assets or ()
            ):
                break
            attempt += 1
    try:
        await _converge_stored_asset(adapter, repo, release_id, asset_name, data)
    except AssetUploadConflict as conflict:
        conflict.release_id = release_id
        raise
    return release_id


async def _already_stored(
    adapter: ForgeAdapter,
    repo: str,
    release_id: object,
    asset_name: str,
    data: bytes,
    label: str,
) -> bool:
    """List the release's files right before an upload; True skips it.

    Forgejo accepts the same asset name twice (measured 2026-12-13 on
    Forgejo 17.0.2: two writers attaching to one release stored the file
    twice in 50 of 50 runs with a 3 s pause after the push). Whatever the
    caller planned from an earlier listing, the name is looked up again
    here: present with this build's digest (or size, where the forge
    exposes no digest) is converged and not uploaded; present with other
    bytes raises :class:`AssetUploadConflict` naming the file, so nothing
    is written next to it.

    This NARROWS the window, it cannot close it: two writers that list
    before either uploads still both upload, because Forgejo has no unique
    asset name. The complete fix is one uploader per destination, which is
    a separate decision. A listing that fails or is not implemented by the
    adapter leaves the upload exactly as before (including its 404 retry).
    """
    try:
        assets = await adapter.list_release_assets(repo, release_id)
    except NotImplementedError:
        return False
    except Exception as exc:  # noqa: BLE001 (a read never adds a failure)
        logger.warning(
            f"could not list the assets of release {release_id} on {label} "
            f"before uploading {asset_name}: {exc}"
        )
        return False
    stored = next(
        (
            asset
            for asset in assets or ()
            if isinstance(asset, dict) and asset.get("name") == asset_name
        ),
        None,
    )
    if stored is None:
        return False
    difference = _asset_difference(stored, data)
    if difference is not None:
        conflict = AssetUploadConflict(f"asset {asset_name} differs ({difference})")
        conflict.release_id = release_id
        raise conflict
    logger.info(
        "attach-skip destination=%s release_id=%s asset=%s reason=already-stored",
        label or "-",
        release_id,
        asset_name,
    )
    return True


async def _converge_stored_asset(
    adapter: ForgeAdapter,
    repo: str,
    release_id: object,
    asset_name: str,
    data: bytes,
) -> None:
    """Judge the file the release already holds under ``asset_name``.

    Raises :class:`AssetUploadConflict` when it is absent or is not this
    build's file; returns when it is the same file.
    """
    assets = await adapter.list_release_assets(repo, release_id)
    stored = next(
        (
            asset
            for asset in assets or ()
            if isinstance(asset, dict) and asset.get("name") == asset_name
        ),
        None,
    )
    if stored is None:
        raise AssetUploadConflict(
            f"asset {asset_name} is not present after a duplicate upload answer"
        )
    difference = _asset_difference(stored, data)
    if difference is not None:
        raise AssetUploadConflict(f"asset {asset_name} differs ({difference})")


@dataclass
class _Supplement:
    """What to change on an existing release: its id, the title it carries
    now (None when it already equals the gated title) and the missing files."""

    release_id: object
    old_title: Optional[str]
    missing: list[tuple[str, bytes]]


def _title_key(title: str) -> str:
    """Lower-cased title with every space, hyphen and underscore removed.

    DEVIATION from the criterion wording ("case and whitespace"), by owner
    decision: the real bot title differs from the gated one in a hyphen
    (``ops-engine v3.5.1`` against ``Ops Engine v3.5.1``), so hyphens and
    underscores are ignored as well, and all of them are removed, not
    collapsed. Any other difference keeps the titles apart.
    """
    return re.sub(r"[\s_-]+", "", title).casefold()


def _same_title(a: object, b: str) -> bool:
    """Titles equal ignoring case and whitespace (see :func:`_title_key`)."""
    return isinstance(a, str) and _title_key(a) == _title_key(b)


def _release_author(release: dict) -> str:
    """The login of the account that created ``release``, or ``""``.

    Both forges carry the creating account on the release object itself
    (Forgejo/Gitea ``Release.author``, GitHub ``author``); a release without
    one gives no proof of who made it.
    """
    author = release.get("author")
    if not isinstance(author, dict):
        return ""
    login = author.get("login")
    return login if isinstance(login, str) else ""


def _publisher_of(release: dict, publisher_login: str) -> str:
    """``engine`` only when the release names the caller's account; else ``other``.

    An author that cannot be read never counts as the engine: the engine must
    not touch a release it cannot prove is its own.
    """
    if publisher_login and _release_author(release) == publisher_login:
        return "engine"
    return "other"


def _resolve_publisher_login(
    publisher_login: str | dict[str, str],
    destination: Destination,
) -> str | None:
    """Return the publisher login for *destination*, or ``None`` when the
    caller explicitly signalled per-destination attribution but this
    destination's login is unavailable (fail closed, P36-003 design C1).

    ``publisher_login`` as a plain ``str`` is used for every destination
    (the pre-P36-003 call shape).  As a ``dict`` it maps credential-variable
    names to logins: an empty dict is per-destination mode in which no login
    was derived, and a missing or empty entry for *destination* is a failed
    derivation for that destination.  Both return ``None``, and the caller
    fails that destination by name — fail closed, never a silent fallback.
    """
    if isinstance(publisher_login, dict):
        cred = destination.credential_variable or ""
        return publisher_login.get(cred) or None
    return publisher_login


async def _judge_existing_release(
    adapter: ForgeAdapter,
    destination: Destination,
    report: "PublicationReport",
    audit: Optional[list[str]],
    tag_name: str,
    label: str,
    release_name: str,
    release_notes: str,
    artifacts: list[tuple[str, bytes]],
    publisher_login: str = "",
    release_body: str | None = None,
    duplicate_detail: str = "",
    compare_body: bool = True,
) -> None:
    """Record what ``destination`` already holds for ``tag_name``.

    ``duplicate_detail`` is set when the release was found through a duplicate
    answer to the create call (REA-011): ``http=<status>
    existing_release_id=<id>``. It is carried into the audit line of that
    judgement — skipped, incomplete or supplemented — so the duplicate answer
    is named next to the destination. The pre-flight path passes nothing.

    With ``publisher_login`` given, the release the destination already holds
    is attributed to ``engine`` or ``other`` in ``report.publishers``. An
    author that is another account does NOT exempt the object from judgement:
    decision D1 (which supersedes C1 / P36-003) converges it like any other —
    title, body and missing assets — and never deletes or re-creates it. Only
    a foreign release that already is complete (nothing to write) is recorded
    in ``up_to_date``; the publisher is named per destination either way.

    With ``release_body`` given (P36-017), an existing release whose body is
    empty gets the body supplemented (patched in), and one whose body does not
    contain the tag's CHANGELOG section is left untouched and fails that
    destination with a named error.

    ``compare_body`` (RA-004) is False exactly when this run supplied no notes
    source: no notes, no body and no CHANGELOG link. The existing body is then
    not compared — it stays exactly as found — while the title and the declared
    files are still judged and the missing ones uploaded. A passed
    ``release_body`` always implies a source and is never suppressed.
    """
    # Attributing the release to a publisher is a report fact, not a write
    # gate: it never exempts the object from convergence (D1 supersedes
    # P36-003). Only a release that NAMES another account is provably
    # someone else's; one without an author is attributed ``other`` but keeps
    # the historical judgement.
    foreign = False
    if publisher_login:
        found = await adapter.find_release(destination.repo, tag_name)
        if isinstance(found, dict) and found:
            publisher = _publisher_of(found, publisher_login)
            report.publishers[label] = publisher
            foreign = publisher == "other" and bool(_release_author(found))
            if foreign:
                logger.info(
                    f"Release {tag_name} on {label} was published by another "
                    "publisher; converging it to the intended state (D1)"
                )
    if not compare_body:
        # RA-004: no notes source. Judge the title and the declared files, and
        # upload the missing ones, but never compare or write the body: it
        # stays byte-identical to whatever the destination already carries (the
        # layover's composed body). An absent release never reaches here; the
        # caller creates it with the body the notes source supplies (none).
        if await _try_supplement_without_body(
            adapter, destination, report, audit, tag_name, label,
            release_name, artifacts, duplicate_detail=duplicate_detail,
        ):
            return
        problems = await _existing_release_problems(
            adapter, destination, tag_name, release_name, artifacts,
            release_notes=None,
        )
        if problems:
            _record_incomplete(
                report, audit, tag_name, label, problems,
                duplicate_detail=duplicate_detail,
            )
            return
        logger.info(f"Release {tag_name} already exists on {label}, skipping")
        report.skipped.append(label)
        report.body_states.setdefault(label, "skipped")
        _audit_destination(audit, tag_name, label, "skipped", duplicate_detail)
        return
    if release_body is not None:
        if await _try_supplement_body(
            adapter, destination, report, audit, tag_name, label,
            release_name, release_body, release_notes, artifacts,
            duplicate_detail=duplicate_detail,
        ):
            return
        # Body already contains the CHANGELOG section.  Use the existing
        # body as the reference for subsequent notes comparisons so that
        # title and asset corrections still run without a false "notes
        # differ" report (the body is the full composed body, not just
        # the raw release_notes).
        found_body = await adapter.find_release(destination.repo, tag_name)
        if isinstance(found_body, dict) and found_body.get("body"):
            release_notes = found_body["body"]
    if await _try_supplement(
        adapter, destination, report, audit, tag_name, label,
        release_name, release_notes, artifacts, duplicate_detail=duplicate_detail,
    ):
        return
    problems = await _existing_release_problems(
        adapter, destination, tag_name, release_name, artifacts,
        release_notes,
    )
    if problems:
        _record_incomplete(
            report, audit, tag_name, label, problems, duplicate_detail=duplicate_detail
        )
        return
    if foreign:
        # Nothing differs from what this build would write, and the object was
        # authored by another account: recorded up to date without a write.
        # Under D1 that is the only outcome left for a foreign release — an
        # incomplete one is converged above, never left behind.
        logger.info(
            f"Release {tag_name} on {label} already holds the intended state"
        )
        report.up_to_date.append(label)
        report.body_states[label] = "up_to_date"
        _audit_destination(
            audit, tag_name, label, "up-to-date",
            _with_duplicate(duplicate_detail, "publisher=other"),
        )
        return
    logger.info(f"Release {tag_name} already exists on {label}, skipping")
    report.skipped.append(label)
    report.body_states.setdefault(label, "skipped")
    _audit_destination(audit, tag_name, label, "skipped", duplicate_detail)


async def _try_supplement_without_body(
    adapter: ForgeAdapter,
    destination: Destination,
    report: "PublicationReport",
    audit: Optional[list[str]],
    tag_name: str,
    label: str,
    release_name: str,
    artifacts: list[tuple[str, bytes]],
    duplicate_detail: str = "",
) -> bool:
    """Converge title and files when this run supplies no notes source (RA-004).

    The destination's body is never read for comparison and never written, so
    an existing layover body stays byte-identical. Only the title and the
    declared files are judged: the missing files are uploaded and a title that
    is not the gated one is corrected. A name attached with another digest is
    a conflict that fails the destination by name and writes nothing.

    Returns True when the destination was handled (converged or failed); False
    leaves the judgement to the caller (nothing to change, or an adapter that
    cannot write). Nothing is re-created or deleted.
    """
    found = await adapter.find_release(destination.repo, tag_name)
    if not isinstance(found, dict) or found.get("id") is None:
        return False
    title = found.get("name")
    retitle = not (isinstance(title, str) and title == release_name)
    missing, conflicts = _plan_attachments(found.get("assets"), artifacts)
    if conflicts:
        parts = [f"existing_release_id={found['id']}"]
        if retitle:
            parts.append(f"title is {title!r}, expected {release_name!r}")
        detail = "; ".join([*parts, *conflicts])
        logger.error(f"partial publication: {label} failed: {detail}")
        report.failed.append(label)
        report.failure_details[label] = detail
        report.body_states[label] = f"failed: {detail}"
        _audit_destination(
            audit, tag_name, label, "failed",
            _with_duplicate(duplicate_detail, detail),
        )
        return True
    if not retitle and not missing:
        return False
    try:
        if retitle:
            await adapter.update_release_title(
                destination.repo, found["id"], release_name
            )
        upload_id = found["id"]
        for name, data in missing:
            upload_id = await _upload_asset_converging(
                adapter, destination.repo, upload_id, name, data,
                destination=destination, tag_name=tag_name,
            )
    except NotImplementedError:
        return False
    except AssetUploadConflict as exc:
        detail = "; ".join(
            [f"existing_release_id={_conflict_id(exc, found['id'])}", str(exc)]
        )
        logger.error(f"partial publication: {label} failed: {detail}")
        report.failed.append(label)
        report.failure_details[label] = detail
        report.body_states[label] = f"failed: {detail}"
        _audit_destination(
            audit, tag_name, label, "failed",
            _with_duplicate(duplicate_detail, detail),
        )
        return True
    parts = [f"existing_release_id={found['id']}"]
    if retitle:
        parts.append(f"title corrected from {title!r} to {release_name!r}")
    if missing:
        parts.append("uploaded: " + ", ".join(n for n, _ in missing))
    if moved := _moved_note(found["id"], upload_id):
        parts.append(moved)
    detail = "; ".join(parts)
    logger.info(f"Release {tag_name} on {label} converged: {detail}")
    report.supplemented.append(label)
    report.body_states[label] = "supplemented"
    _audit_destination(
        audit, tag_name, label, "supplemented",
        _with_duplicate(duplicate_detail, detail),
    )
    return True


async def _try_supplement_body(
    adapter: ForgeAdapter,
    destination: Destination,
    report: "PublicationReport",
    audit: Optional[list[str]],
    tag_name: str,
    label: str,
    release_name: str,
    release_body: str,
    release_notes: str,
    artifacts: list[tuple[str, bytes]],
    duplicate_detail: str = "",
) -> bool:
    """Judge an existing release with the body-writer rule (P36-017, REA-012).

    Returns True when the destination was handled (converged, failed, or
    retitled); False means the caller should continue with the existing
    supplement/title/asset logic.

    Rule (REA-012 / D1): an existing release with an empty body is converged —
    the title to ``release_name`` per the template when it differs, the body
    to ``release_body`` (the CHANGELOG section under heading and install
    block), and exactly the files of this build that are not attached. An
    object whose body is already exactly ``release_body`` is retitled when its
    title differs and left alone otherwise. When the body does not contain
    the tag's CHANGELOG section, the destination is failed with a named error
    that names the difference and nothing is written there. Nothing is
    re-created or deleted.
    """
    found = await adapter.find_release(destination.repo, tag_name)
    if not isinstance(found, dict) or found.get("id") is None:
        return False
    existing_body = (found.get("body") or "").strip()

    if not existing_body:
        # REA-012 (D1): converge the object — the title per the template and
        # the body to the CHANGELOG section. The two adapter calls stay
        # single-field writes (the adapter API exposes one field per call),
        # and the title is written first so a failure leaves the body as
        # found. Nothing is deleted or re-created.
        title = found.get("name")
        retitle = not (isinstance(title, str) and title == release_name)
        missing, conflicts = _plan_attachments(found.get("assets"), artifacts)
        if conflicts:
            # A name is attached with another digest: never overwritten, so
            # the destination fails by name and writes nothing at all. The
            # title difference, if any, is named beside it.
            parts = [f"existing_release_id={found['id']}"]
            if retitle:
                parts.append(f"title is {title!r}, expected {release_name!r}")
            detail = "; ".join([*parts, *conflicts])
            logger.error(f"partial publication: {label} failed: {detail}")
            report.failed.append(label)
            report.failure_details[label] = detail
            report.body_states[label] = f"failed: {detail}"
            _audit_destination(
                audit, tag_name, label, "failed",
                _with_duplicate(duplicate_detail, detail),
            )
            return True
        try:
            if retitle:
                await adapter.update_release_title(
                    destination.repo, found["id"], release_name
                )
            await adapter.update_release_body(
                destination.repo, found["id"], release_body
            )
            upload_id = found["id"]
            for name, data in missing:
                upload_id = await _upload_asset_converging(
                    adapter, destination.repo, upload_id, name, data,
                    destination=destination, tag_name=tag_name,
                )
        except NotImplementedError:
            return False
        except AssetUploadConflict as exc:
            detail = "; ".join(
            [f"existing_release_id={_conflict_id(exc, found['id'])}", str(exc)]
        )
            logger.error(f"partial publication: {label} failed: {detail}")
            report.failed.append(label)
            report.failure_details[label] = detail
            report.body_states[label] = f"failed: {detail}"
            _audit_destination(
                audit, tag_name, label, "failed",
                _with_duplicate(duplicate_detail, detail),
            )
            return True
        parts = [f"existing_release_id={found['id']}"]
        if retitle:
            parts.append(f"title corrected from {title!r} to {release_name!r}")
        parts.append("body supplemented (was empty)")
        if missing:
            parts.append("uploaded: " + ", ".join(n for n, _ in missing))
        if moved := _moved_note(found["id"], upload_id):
            parts.append(moved)
        detail = "; ".join(parts)
        logger.info(f"Release {tag_name} on {label} converged: {detail}")
        report.supplemented.append(label)
        report.body_states[label] = "supplemented"
        _audit_destination(
            audit, tag_name, label, "supplemented",
            _with_duplicate(duplicate_detail, detail),
        )
        return True

    # P36-017: the tag's CHANGELOG section (the raw notes text) must
    # appear in the existing body. A heading alone that names the tag
    # version is not enough — the body must contain the actual
    # CHANGELOG content.
    if release_notes.strip() not in existing_body:
        detail = (
            f"existing release body does not contain the CHANGELOG section "
            f"for {tag_name}"
        )
        logger.error(f"partial publication: {label} failed: {detail}")
        report.failed.append(label)
        report.failure_details[label] = detail
        report.body_states[label] = f"failed: {detail}"
        _audit_destination(
            audit, tag_name, label, "failed", _with_duplicate(duplicate_detail, detail)
        )
        return True

    # Body already contains the CHANGELOG section: already equal. REA-012
    # (D1): when it is exactly the body this call would write and the title
    # differs, the title is converged to the template and the missing files
    # are attached — the whole object converges, not only an empty one.
    title = found.get("name")
    if existing_body == release_body.strip() and not (
        isinstance(title, str) and title == release_name
    ):
        missing, conflicts = _plan_attachments(found.get("assets"), artifacts)
        if conflicts:
            # Same rule as the empty-body branch: a conflicting name fails the
            # destination by name and nothing is written. The title difference
            # this branch exists for is named beside it.
            detail = "; ".join(
                [
                    f"existing_release_id={found['id']}",
                    f"title is {title!r}, expected {release_name!r}",
                    *conflicts,
                ]
            )
            logger.error(f"partial publication: {label} failed: {detail}")
            report.failed.append(label)
            report.failure_details[label] = detail
            report.body_states[label] = f"failed: {detail}"
            _audit_destination(
                audit, tag_name, label, "failed",
                _with_duplicate(duplicate_detail, detail),
            )
            return True
        try:
            await adapter.update_release_title(
                destination.repo, found["id"], release_name
            )
            upload_id = found["id"]
            for name, data in missing:
                upload_id = await _upload_asset_converging(
                    adapter, destination.repo, upload_id, name, data,
                    destination=destination, tag_name=tag_name,
                )
        except NotImplementedError:
            return False
        except AssetUploadConflict as exc:
            detail = "; ".join(
                [
                    f"existing_release_id={_conflict_id(exc, found['id'])}",
                    f"title is {title!r}, expected {release_name!r}",
                    str(exc),
                ]
            )
            logger.error(f"partial publication: {label} failed: {detail}")
            report.failed.append(label)
            report.failure_details[label] = detail
            report.body_states[label] = f"failed: {detail}"
            _audit_destination(
                audit, tag_name, label, "failed",
                _with_duplicate(duplicate_detail, detail),
            )
            return True
        parts = [
            f"existing_release_id={found['id']}",
            f"title corrected from {title!r} to {release_name!r}",
        ]
        if missing:
            parts.append("uploaded: " + ", ".join(n for n, _ in missing))
        if moved := _moved_note(found["id"], upload_id):
            parts.append(moved)
        detail = "; ".join(parts)
        logger.info(f"Release {tag_name} on {label} converged: {detail}")
        report.supplemented.append(label)
        report.body_states[label] = "supplemented"
        _audit_destination(
            audit, tag_name, label, "supplemented",
            _with_duplicate(duplicate_detail, detail),
        )
        return True

    # The body_states entry is recorded here, but we return False so the
    # caller continues with the existing supplement/title/asset logic
    # (P36-017/P36-003). The body_states entry is kept even if the
    # subsequent supplement path overwrites it.
    report.body_states[label] = "already_equal"
    return False


async def _try_supplement(
    adapter: ForgeAdapter,
    destination: Destination,
    report: "PublicationReport",
    audit: Optional[list[str]],
    tag_name: str,
    label: str,
    release_name: str,
    release_notes: str,
    artifacts: list[tuple[str, bytes]],
    duplicate_detail: str = "",
) -> bool:
    """Supplement the existing release of ``destination`` when the rule applies.

    Shared by the existing-release path and the duplicate-on-create path, so
    both run the same logic. Returns True when the destination was
    supplemented and recorded; False leaves the judgement to the caller.
    """
    supplement = await _plan_supplement(
        adapter, destination, tag_name, release_name, release_notes, artifacts
    )
    if supplement is None:
        return False
    try:
        detail = await _apply_supplement(
            adapter, destination, release_name, artifacts, supplement,
            tag_name=tag_name,
        )
    except AssetUploadConflict as exc:
        detail = (
            f"existing_release_id={_conflict_id(exc, supplement.release_id)}; {exc}"
        )
        logger.error(f"partial publication: {label} failed: {detail}")
        report.failed.append(label)
        report.failure_details[label] = detail
        report.body_states[label] = f"failed: {detail}"
        _audit_destination(
            audit, tag_name, label, "failed",
            _with_duplicate(duplicate_detail, detail),
        )
        return True
    logger.info(f"Release {tag_name} on {label} supplemented: {detail}")
    report.supplemented.append(label)
    report.body_states.setdefault(label, "supplemented")
    _audit_destination(
        audit, tag_name, label, "supplemented", _with_duplicate(duplicate_detail, detail)
    )
    return True


async def _plan_supplement(
    adapter: ForgeAdapter,
    destination: Destination,
    tag_name: str,
    release_name: str,
    release_notes: str,
    artifacts: list[tuple[str, bytes]],
) -> Optional[_Supplement]:
    """Decide whether an existing release is to be supplemented (OE-042a).

    The rule: the release holds exactly the notes of this build (text equal
    after stripping) and a title equal to the gated ``release_name`` ignoring
    case and whitespace (hyphens and underscores are ignored too).
    Then the title is to be corrected and the files of the build that are not
    attached uploaded. Returns None when the rule does not
    apply (a different note or title, no release details, or nothing to
    change), so the caller judges the release as before: a complete one is
    skipped, any other difference fails the destination with the difference
    named. Attached files are never part of the plan.
    """
    found = await adapter.find_release(destination.repo, tag_name)
    if not isinstance(found, dict) or found.get("id") is None:
        return None
    if (found.get("body") or "").strip() != release_notes.strip():
        return None
    title = found.get("name")
    if not _same_title(title, release_name):
        return None
    missing, conflicts = _plan_attachments(found.get("assets"), artifacts)
    if conflicts:
        # A name attached with another digest is never overwritten: leave the
        # judgement to the caller, which fails the destination by name.
        return None
    retitle = title != release_name
    if not retitle and not missing:
        return None
    return _Supplement(found["id"], title if retitle else None, missing)


async def _apply_supplement(
    adapter: ForgeAdapter,
    destination: Destination,
    release_name: str,
    artifacts: list[tuple[str, bytes]],
    plan: _Supplement,
    *,
    tag_name: Optional[str] = None,
) -> str:
    """Carry out a plan: correct the title, then upload the missing files.

    Nothing is created or deleted. An :class:`AssetUploadConflict` propagates,
    so the caller fails the destination by name; any other error propagates
    too and the caller records the destination as failed; a rerun plans only
    what is still missing. The upload goes through
    :func:`_upload_asset_converging`, so a concurrent attacher's duplicate is
    converged instead of failed.
    Returns the audit detail naming the title correction and the files.
    """
    parts = [f"existing_release_id={plan.release_id}"]
    if plan.old_title is not None:
        await adapter.update_release_title(
            destination.repo, plan.release_id, release_name
        )
        parts.append(f"title corrected from {plan.old_title!r} to {release_name!r}")
    upload_id = plan.release_id
    for name, data in plan.missing:
        upload_id = await _upload_asset_converging(
            adapter, destination.repo, upload_id, name, data,
            destination=destination, tag_name=tag_name,
        )
    if plan.missing:
        parts.append("uploaded: " + ", ".join(n for n, _ in plan.missing))
    if moved := _moved_note(plan.release_id, upload_id):
        parts.append(moved)
    return "; ".join(parts)


def _record_incomplete(
    report: "PublicationReport",
    audit: Optional[list[str]],
    tag_name: str,
    label: str,
    problems: list[str],
    duplicate_detail: str = "",
) -> None:
    detail = "; ".join(problems)
    logger.error(f"partial publication: {label} holds an incomplete release: {detail}")
    report.failed.append(label)
    report.failure_details[label] = f"incomplete existing release ({detail})"
    report.body_states[label] = f"incomplete: {detail}"
    _audit_destination(
        audit, tag_name, label, "incomplete", _with_duplicate(duplicate_detail, detail)
    )


async def _notify_partial(
    ops_config: OpsEngineConfig, repo: str, tag_name: str, report: PublicationReport
) -> None:
    """Report a partial publication through the notification channel.

    The channels come from the Layer-2 config only (a repository's ``.ops.yaml``
    at the tag cannot add a channel URL). No channels configured: nothing is
    sent. The event carries no delivery id, so a retry is never deduplicated
    away.
    """
    org, _, name = repo.partition("/")
    notifications = ops_config.get_repo_config(org, name).notifications
    if notifications is None:
        return
    await NotificationHandler.process_event(
        {"event_type": "release", "repo": repo, "action": "partial_failure"},
        notifications,
        {
            "tag_name": tag_name,
            "body": (
                "FAILED: partial publication. "
                f"published={report.published} failed={report.failed}"
                + "".join(
                    f"\n{label}: {detail}"
                    for label, detail in report.failure_details.items()
                )
            ),
        },
    )


async def _publish_to_destination(
    adapter: ForgeAdapter,
    destination: Destination,
    *,
    tag_name: str,
    release_name: str,
    release_notes: str,
    artifacts: list[tuple[str, bytes]],
    draft: bool,
    prerelease: bool,
    body_override: str | None = None,
) -> Optional[str]:
    """Create the release on one destination and attach every artifact to it.

    Returns None when the release was created and its artifacts attached. A
    create call the forge answers as a duplicate (``adapter.release_conflict``:
    409 on Forgejo, 422 on GitHub) means the destination already holds the
    release in some state the by-tag lookup did not show: nothing is attached
    and the duplicate detail (``http=<status> existing_release_id=<id>``) is
    returned, so the caller continues with the existing object. Only the create
    call is read this way; an upload error stays a failure. On Forgejo the
    release is read back after the uploads; a title or notes another writer
    replaced in the meantime return a duplicate detail too
    (:func:`_overwritten_after_create`), so that release is judged, not
    reported written.

    ``body_override``, when given, is used as the release body instead of
    ``release_notes``, so a release created here carries the full body with
    install block and assets line (P36-017).

    The release id comes from ``create_release``'s return value, so the uploads
    target the release object just created — no second lookup and no
    re-download. An exception anywhere in the create-or-attach sequence fails
    the whole destination, which the caller records as a partial publication.
    """
    body = body_override if body_override is not None else release_notes
    try:
        created = await adapter.create_release(
            repo_full_name=destination.repo,
            tag_name=tag_name,
            name=release_name,
            body=body,
            draft=draft,
            prerelease=prerelease,
        )
    except Exception as exc:  # noqa: BLE001 (only a duplicate answer is absorbed)
        # ``is True``: only an adapter's explicit yes absorbs the error.
        if await adapter.release_conflict(exc, destination.repo, tag_name) is True:
            # The duplicate answer names its status; the release id comes from
            # the same lookup ``_conflict_detail`` runs for any 409/422.
            return await _conflict_detail(
                adapter, destination, tag_name, exc, confirmed=True
            )
        raise
    release_id = created["id"]
    for asset_name, data in artifacts:
        release_id = await _upload_asset_converging(
            adapter, destination.repo, release_id, asset_name, data,
            destination=destination, tag_name=tag_name,
        )
    if destination.forge == "forgejo":
        return await _overwritten_after_create(
            adapter, destination, tag_name, created["id"], release_name, body
        )
    return None


def _normalised_text(value: object) -> str:
    """Text compared on read-back: line endings unified, outer space stripped."""
    if not isinstance(value, str):
        return ""
    return value.replace("\r\n", "\n").strip()


async def _overwritten_after_create(
    adapter: ForgeAdapter,
    destination: Destination,
    tag_name: str,
    created_id: object,
    release_name: str,
    body: str,
) -> Optional[str]:
    """Read the release back after a Forgejo create; a duplicate detail if it changed.

    Measured 2026-12-13 on Forgejo 17.0.2 (``body_overwrite_check.log``): two
    writers right after a ``git push`` both got 201 on the SAME release id
    (each create converts the push-created tag row), the last one silently
    replaced title and notes, and both audits said ``published``. After this
    run's uploads the release is read again by tag: when its title or notes
    are no longer the ones this create wrote, another writer changed them, and
    the release is handed to the existing-release judgement (supplement or
    incomplete) like a duplicate answer, instead of being reported written.

    A fresh create reads back its own title and notes and is unchanged; a
    read-back that fails or finds nothing gives no evidence and keeps the
    create's outcome (one extra GET, never an extra failure). The window
    stays open for a writer that overwrites after this read-back: the last
    writer reads its own text back, and the earlier one only sees the
    change if it reads after it.
    """
    try:
        found = await adapter.find_release(destination.repo, tag_name)
    except Exception as exc:  # noqa: BLE001 (no evidence, keep the outcome)
        logger.warning(
            f"could not read back release {created_id} of {destination.repo} "
            f"after create: {exc}"
        )
        return None
    if not isinstance(found, dict) or found.get("id") is None:
        return None
    # A Forgejo release object always carries ``name`` and ``body``; an object
    # without the key is a detail-less stand-in and is not judged (the same
    # convention as :func:`_existing_release_problems`).
    title_changed = "name" in found and (
        _normalised_text(found["name"]) != _normalised_text(release_name)
    )
    body_changed = "body" in found and (
        _normalised_text(found["body"]) != _normalised_text(body)
    )
    if not (title_changed or body_changed):
        return None
    logger.warning(
        f"release {found['id']} of {destination.repo} for {tag_name} no longer "
        "carries the title and notes this create wrote; judging it as an "
        "existing release"
    )
    return f"http=201 existing_release_id={found['id']} changed_by_another_writer"


def _collect_artifacts(artifact_dir: str | Path) -> list[tuple[str, bytes]]:
    """Read the built artifacts from ``artifact_dir``, name and bytes, sorted.

    Only regular files are attached, by their basename, in name order so a
    destination receives the same attachment sequence every run. The bytes come
    from disk — nothing is downloaded.
    """
    root = Path(artifact_dir)
    artifacts: list[tuple[str, bytes]] = []
    if not root.is_dir():
        return artifacts
    for path in sorted(root.iterdir()):
        if path.is_file():
            artifacts.append((path.name, path.read_bytes()))
    return artifacts


def _resolve_publish_destinations(
    config: OpsEngineConfig,
    repo: str,
    repo_dir: str | Path | None,
    roles: Iterable[str] | None,
) -> list[Destination]:
    destinations = resolve_destinations(
        config, repo, repo_dir=str(repo_dir) if repo_dir is not None else None
    )
    if roles is None:
        return destinations
    wanted = set(roles)
    return [d for d in destinations if d.role in wanted]


# REA-014: declaration types whose file is an asset of the release object.
# ``ghcr_image`` and ``capacium_exchange`` are published elsewhere (REA-016
# owns their fan-out), so there is nothing on the release to read back.
_RELEASE_ASSET_TYPES = ("github_release_tarball", "github_release_zip")


def _render_asset_name(name: str, tag_name: str) -> str:
    """Render the ``<version>``/``<tag>`` placeholders of a declaration name.

    ``<version>`` is the tag without its leading ``v`` and ``<tag>`` the tag
    itself, the two forms the fleet writes in ``.ops.yaml``.
    """
    version = tag_name[1:] if tag_name.startswith("v") else tag_name
    return name.replace("<version>", version).replace("<tag>", tag_name)


def _declared_release_asset_names(
    config: OpsEngineConfig,
    repo: str,
    repo_dir: str | Path | None,
    tag_name: str,
) -> list[str]:
    """The release-object files the repo declares, names rendered from the tag.

    Read through the same path the destinations come from: Layer 2 merged with
    the Layer-3 ``.ops.yaml`` in ``repo_dir``. An absent declaration and
    ``assets: none`` both mean "no requirement" and give an empty list, so
    nothing is verified and the run behaves as before. Declarations that are
    not release-object assets are dropped here.
    """
    org, _, name = repo.partition("/")
    layer2 = config.get_repo_config(org, name)
    if repo_dir is not None:
        layer3 = load_ops_yaml(repo_dir)
        if layer3 is not None:
            layer2 = layer2.merge_layer3(layer3)
    release_config = layer2.release
    if release_config is None:
        return []
    declarations = release_config.assets
    if not declarations:
        return []
    names: list[str] = []
    for declaration in declarations:
        if declaration.type not in _RELEASE_ASSET_TYPES or not declaration.name:
            continue
        names.append(_render_asset_name(declaration.name, tag_name))
    return names


def _resolved_manifest(
    config: OpsEngineConfig,
    repo: str,
    repo_dir: str | Path | None,
) -> Optional[AssetManifest]:
    """The repo's ``release.manifest``, Layer 2 merged with its ``.ops.yaml``.

    The same path the destinations and the REA-014 declaration come from, so
    a manifest declared in the repository at the tag is the one judged. None
    means the repo declares no manifest: every asset is forgejo-produced and
    required at once, exactly the REA-014 behaviour (backward compatible).
    """
    org, _, name = repo.partition("/")
    layer2 = config.get_repo_config(org, name)
    if repo_dir is not None:
        layer3 = load_ops_yaml(repo_dir)
        if layer3 is not None:
            layer2 = layer2.merge_layer3(layer3)
    release_config = layer2.release
    if release_config is None:
        return None
    return release_config.manifest


def _declared_release_body_parts(
    config: OpsEngineConfig,
    repo: str,
    repo_dir: str | Path | None,
) -> tuple[str, str, str]:
    """The repo's declared body parts, Layer 2 merged with its ``.ops.yaml``.

    Returns ``(install_block, assets_line, changelog_path)``. The same path
    the destinations and the REA-014 declaration come from, so a declaration
    in the repository at the tag is the one composed into the body. The two
    body parts are business data: empty here means the declaration says
    nothing, and the composed body omits that part (REA-018).
    """
    org, _, name = repo.partition("/")
    layer2 = config.get_repo_config(org, name)
    if repo_dir is not None:
        layer3 = load_ops_yaml(repo_dir)
        if layer3 is not None:
            layer2 = layer2.merge_layer3(layer3)
    release_config = layer2.release
    changelog_path = (
        release_config.changelog_path if release_config is not None else "CHANGELOG.md"
    )
    return (
        layer2.release_body_install_block,
        layer2.release_body_assets_line,
        changelog_path,
    )


def _declared_forgejo_assets(
    config: OpsEngineConfig,
    repo: str,
    repo_dir: str | Path | None,
) -> str:
    """The repo's ``release.forgejo_assets`` switch, Layer 2 + Layer 3.

    ``off`` unless the repository (or its ``.ops.yaml``) declares ``pull``
    (D4: the default is off for every repository, capacium included).
    """
    org, _, name = repo.partition("/")
    layer2 = config.get_repo_config(org, name)
    if repo_dir is not None:
        layer3 = load_ops_yaml(repo_dir)
        if layer3 is not None:
            layer2 = layer2.merge_layer3(layer3)
    release_config = layer2.release
    return release_config.forgejo_assets if release_config is not None else "off"


def _declared_free_space_url(
    config: OpsEngineConfig,
    repo: str,
    repo_dir: str | Path | None,
) -> str:
    """The repo's ``release.forgejo_free_space_url``, Layer 2 + Layer 3.

    Empty unless the repository (or its ``.ops.yaml``) declares an HTTP
    source. The engine never reaches the host by other means.
    """
    org, _, name = repo.partition("/")
    layer2 = config.get_repo_config(org, name)
    if repo_dir is not None:
        layer3 = load_ops_yaml(repo_dir)
        if layer3 is not None:
            layer2 = layer2.merge_layer3(layer3)
    release_config = layer2.release
    if release_config is None:
        return ""
    return release_config.forgejo_free_space_url


def _declared_tracker_prefixes(
    config: OpsEngineConfig,
    repo: str,
    repo_dir: str | Path | None,
) -> list[str]:
    """The repo's declared audience-gate vocabulary, Layer 2 + Layer 3.

    Empty means the repository declares no tracker prefixes, so the gate
    refuses nothing (the same rule as an empty ``ticket_prefixes`` argument).
    """
    org, _, name = repo.partition("/")
    layer2 = config.get_repo_config(org, name)
    if repo_dir is not None:
        layer3 = load_ops_yaml(repo_dir)
        if layer3 is not None:
            layer2 = layer2.merge_layer3(layer3)
    return list(layer2.tracker_prefixes)


async def _destination_clock(
    adapter: ForgeAdapter,
    destination: Destination,
    tag_name: str,
) -> Optional[datetime]:
    """Read ONE destination's own release clock, or None when it cannot be read.

    The pending deadline runs from the release object's own ``created_at``.
    An unread clock is None — the caller must leave the destination pending,
    never substitute another destination's clock and never assume red. Any
    read error answers None: the clock is evidence, not a gate.
    """
    try:
        found = await adapter.find_release(destination.repo, tag_name)
    except Exception:  # noqa: BLE001 (the clock is a courtesy, never a gate)
        return None
    if not isinstance(found, dict):
        return None
    return parse_timestamp(found.get("created_at"))


def _release_clock(release: dict[str, Any]) -> Optional[datetime]:
    """When the release appeared on its forge.

    ``published_at`` first: GitHub's ``created_at`` is the date of the tagged
    commit, which can be much older than the release.
    """
    return parse_timestamp(release.get("published_at")) or parse_timestamp(
        release.get("created_at")
    )


def _deadline_minutes(manifest: Optional[AssetManifest]) -> int:
    """The manifest's deadline, or its default for a repo with no manifest."""
    if manifest is not None:
        return manifest.deadline_minutes
    return AssetManifest().deadline_minutes


async def overdue_release_assets(
    config: OpsEngineConfig,
    repo: str,
    tag_name: str,
    ops_yaml: str,
    paired: Iterable[tuple[Destination, ForgeAdapter]],
) -> list[str]:
    """Declared files still absent from a release after the deadline.

    Read-only. The tag-push path leaves a file another run attaches as pending
    and never looks again; the release reconcile asks here. Returns one
    ``"<label>: <name> missing"`` entry per overdue file.
    """
    with tempfile.TemporaryDirectory() as layer3_dir:
        (Path(layer3_dir) / ".ops.yaml").write_text(ops_yaml, encoding="utf-8")
        declared = _declared_release_asset_names(config, repo, layer3_dir, tag_name)
        manifest = _resolved_manifest(config, repo, layer3_dir)
    requirements = (
        _manifest_requirements(manifest, repo, tag_name)
        if manifest is not None else {}
    )
    deadline_minutes = _deadline_minutes(manifest)
    overdue: list[str] = []
    for destination, adapter in paired:
        label = _destination_label(destination)
        expected = dict.fromkeys(declared)
        expected.update(
            dict.fromkeys(name for name, _ in requirements.get(label, ()))
        )
        if not expected:
            continue
        found = await adapter.find_release(destination.repo, tag_name)
        if not isinstance(found, dict) or found.get("id") is None:
            continue
        since = _release_clock(found)
        if since is None or not deadline_passed(since, deadline_minutes):
            continue
        assets = await adapter.list_release_assets(destination.repo, found["id"])
        attached = {a.get("name") for a in assets or () if isinstance(a, dict)}
        overdue += [
            f"{label}: {name} missing" for name in expected if name not in attached
        ]
    return overdue


def _producer_destination(producer: str, repo: str) -> str:
    """Where a piece with no ``destinations`` is expected: its own forge."""
    return f"{producer}:{repo}"


def _manifest_requirements(
    manifest: AssetManifest,
    repo: str,
    tag_name: str,
) -> dict[str, tuple[tuple[str, str], ...]]:
    """Group the manifest's release-object assets by destination label.

    Each entry is ``(rendered name, producer)``. An asset with no explicit
    ``destinations`` is expected on its producer's own forge (D4), so a
    github-produced binary does not burden the forgejo destination. Channel
    pieces are judged read-only by :mod:`ops_engine.modules.asset_manifest`,
    never here: they are not on a release object.
    """
    requirements: dict[str, list[tuple[str, str]]] = {}
    for entry in manifest.assets:
        name = _render_asset_name(entry.name, tag_name)
        targets = entry.destinations or [_producer_destination(entry.producer, repo)]
        for label in targets:
            requirements.setdefault(label, []).append((name, entry.producer))
    return {label: tuple(pieces) for label, pieces in requirements.items()}


def _judge_manifest_pieces(
    report: "PublicationReport",
    audit: Optional[list[str]],
    tag_name: str,
    label: str,
    manifest: AssetManifest,
    pieces: tuple[tuple[str, str], ...],
    declared: list[str],
    assets: Iterable[object],
    artifacts: list[tuple[str, bytes]],
    since: datetime,
    now: datetime,
    *,
    selected_only: bool = False,
    awaited: frozenset[str] = frozenset(),
    published_since: Optional[datetime] = None,
) -> None:
    """Judge one destination's manifest pieces against the deadline.

    A piece the destination holds is verified like any declared file; a
    forgejo-produced piece is required at once, so a missing one fails the
    destination by name. A github-produced piece missing inside the deadline
    leaves the destination pending (D5), red only once the deadline passed.

    ``selected_only`` is the ``--destination`` narrowing (RA-005): only then is
    a declared file the manifest assigns to another destination skipped. A full
    run judges every destination exactly as before, so the narrowing never
    changes a run that did not ask for it.

    A name in ``awaited`` is attached by another run, whatever its producer:
    absent, it is pending until the deadline counted from ``published_since``.
    """
    attached = {
        asset.get("name"): asset
        for asset in assets or ()
        if isinstance(asset, dict) and asset.get("name") is not None
    }
    requirements = {name: producer for name, producer in pieces}
    # Every name the manifest assigns to some destination, rendered from the
    # tag, considered only for a run narrowed with ``--destination``. A declared
    # file that is one of these but not one of THIS destination's pieces is
    # assigned to another destination, and a destination a narrowed run selects
    # is asked only for what the manifest assigns to it (RA-005). A full run
    # (``selected_only`` false) keeps its historic verdict, and a declared file
    # the manifest does not name at all keeps its REA-014 read-back rule below.
    manifest_names = (
        {_render_asset_name(entry.name, tag_name) for entry in manifest.assets}
        if selected_only
        else set()
    )
    problems: list[str] = []
    pending: list[str] = []
    entries: list[str] = []
    waiting_since = published_since or since
    still_expected = not deadline_passed(
        waiting_since, manifest.deadline_minutes, now
    )
    # The manifest may extend the REA-014 declaration; a declared file that is
    # not a manifest piece is still read back as before.
    for name in declared:
        if name in requirements:
            continue
        if name in manifest_names:
            # A narrowed run selected this destination and the manifest assigns
            # this piece to another one; it is neither demanded nor read back
            # here (RA-005).
            continue
        existing = attached.get(name)
        if existing is None:
            if name in awaited and still_expected:
                pending.append(f"{name} since={waiting_since.isoformat()}")
                continue
            problems.append(f"{name} missing")
            continue
        data = dict(artifacts).get(name)
        if data is None:
            entries.append(name)
            continue
        difference = _asset_difference(existing, data)
        if difference is not None:
            problems.append(f"{name} differs ({difference})")
            continue
        entries.append(f"{name} {_asset_sha256(data)}")
    for name, producer in requirements.items():
        existing = attached.get(name)
        if existing is None:
            if name in awaited and still_expected:
                pending.append(
                    f"{name} producer={producer} "
                    f"since={waiting_since.isoformat()}"
                )
                continue
            if producer == "github" and not deadline_passed(
                since, manifest.deadline_minutes, now
            ):
                pending.append(
                    f"{name} producer={producer} since={since.isoformat()}"
                )
                continue
            problems.append(f"{name} missing producer={producer}")
            continue
        data = dict(artifacts).get(name)
        if data is None:
            entries.append(name)
            continue
        difference = _asset_difference(existing, data)
        if difference is not None:
            problems.append(f"{name} differs ({difference})")
            continue
        entries.append(f"{name} {_asset_sha256(data)}")
    if problems:
        _fail_manifest(report, audit, tag_name, label, problems)
        return
    if entries:
        report.verified[label] = entries
    if pending:
        _record_pending(report, audit, tag_name, label, pending)
        return
    if entries:
        _audit_destination(audit, tag_name, label, "verified", ", ".join(entries))


async def _pull_github_assets(
    adapter: ForgeAdapter,
    destination: Destination,
    report: "PublicationReport",
    audit: Optional[list[str]],
    tag_name: str,
    label: str,
    pieces: dict[str, str],
    paired: list[tuple[Destination, ForgeAdapter]],
    downloader: object,
) -> None:
    """Pull the github-produced pieces into one Forgejo release (REA-017).

    Runs only after the target release exists. It reads the GitHub release
    (the asset list carries the digest), downloads every piece with the GitHub
    adapter's own credential and checks its SHA-256 against that digest BEFORE
    uploading anything. Only when every piece checks out are they attached to
    Forgejo and re-downloaded from it (which reports no digest of its own) to
    check the bytes again. A missing GitHub piece leaves the pull for a later
    run — the manifest's own pending judgement owns it. A digest mismatch
    fails the destination by name and attaches nothing.
    """
    github = next(
        (
            pair
            for pair in paired
            if pair[0].forge == "github"
            and pair[0].repo.casefold() == destination.repo.casefold()
        ),
        None,
    )
    if github is None:
        return
    github_destination, github_adapter = github
    # One repository path, two spellings: the Forgejo destination may carry
    # ``capacium/capacium`` where GitHub carries ``Capacium/capacium``. The
    # pairing ignores case, and every GitHub call then uses the GitHub
    # destination's OWN ``repo`` — the path the GitHub API knows, never the
    # string the Forgejo destination happens to carry.
    github_repo = github_destination.repo
    try:
        found = await adapter.find_release(destination.repo, tag_name)
        if not isinstance(found, dict) or found.get("id") is None:
            return
        target_id = found["id"]
        gh_found = await github_adapter.find_release(github_repo, tag_name)
        if not isinstance(gh_found, dict) or gh_found.get("id") is None:
            return
        gh_assets = await github_adapter.list_release_assets(
            github_repo, gh_found["id"]
        )
        target_assets = await adapter.list_release_assets(
            destination.repo, target_id
        )
    except Exception as exc:  # noqa: BLE001 (record — the report, not abort)
        _fail_pull(report, audit, tag_name, label, f"read failed: {exc}")
        return

    on_github = {
        asset.get("name"): asset
        for asset in gh_assets or ()
        if isinstance(asset, dict) and asset.get("name") is not None
    }
    on_target = {
        asset.get("name")
        for asset in target_assets or ()
        if isinstance(asset, dict) and asset.get("name") is not None
    }
    # Every piece is downloaded and checked against the digest the GitHub API
    # reports before any byte is uploaded, so a mismatch joins the problems
    # list and nothing is attached — not even a piece that did match.
    staged: list[tuple[str, bytes]] = []
    problems: list[str] = []
    for name in pieces:
        if name in on_target:
            # A previous run already attached it: the read-back verifies it,
            # and a pull never re-uploads over itself.
            continue
        source = on_github.get(name)
        if source is None:
            # Not on GitHub yet: the manifest's pending judgement owns it.
            continue
        try:
            data = await downloader.download(github_adapter, github_repo, source)
        except Exception as exc:  # noqa: BLE001 (record — the report, not abort)
            problems.append(f"{name} download failed ({exc})")
            continue
        digest = source.get("digest") or ""
        if digest and _asset_sha256(data) != digest:
            problems.append(
                f"{name} sha256 mismatch on {label} "
                f"(github {digest}, downloaded {_asset_sha256(data)})"
            )
            continue
        staged.append((name, data))
    if problems:
        _fail_pull(report, audit, tag_name, label, "; ".join(problems))
        return

    entries: list[str] = []
    for name, data in staged:
        try:
            await _upload_asset_converging(
                adapter, destination.repo, target_id, name, data,
                destination=destination, tag_name=tag_name,
            )
            uploaded = await adapter.find_release(destination.repo, tag_name)
            re_assets = await adapter.list_release_assets(
                destination.repo, uploaded["id"]
            )
            re_asset = next(
                (
                    asset
                    for asset in re_assets or ()
                    if isinstance(asset, dict) and asset.get("name") == name
                ),
                None,
            )
            if re_asset is None:
                problems.append(f"{name} not present on {label} after upload")
                continue
            re_data = await downloader.download(adapter, destination.repo, re_asset)
        except Exception as exc:  # noqa: BLE001 (record — the report, not abort)
            problems.append(f"{name} upload failed ({exc})")
            continue
        if re_data != data:
            problems.append(
                f"{name} sha256 mismatch after upload on {label} "
                f"(uploaded {_asset_sha256(data)}, read back {_asset_sha256(re_data)})"
            )
            continue
        entries.append(f"{name} {_asset_sha256(data)}")
        _audit_destination(audit, tag_name, label, "pulled", entries[-1])

    if not problems:
        if entries:
            report.pulled.setdefault(label, []).extend(entries)
        return
    _fail_pull(report, audit, tag_name, label, "; ".join(problems))


def _fail_pull(
    report: "PublicationReport",
    audit: Optional[list[str]],
    tag_name: str,
    label: str,
    detail: str,
) -> None:
    """Fail a destination whose pull could not be trusted, naming the file.

    The destination leaves every success bucket it reached, exactly like a
    manifest failure: a release that could not carry the pulled file is not
    published in the report's eyes.
    """
    message = f"pull not satisfied on {label}: {detail}"
    logger.error(f"partial publication: {label} failed: {message}")
    report.failed.append(label)
    report.failure_details[label] = message
    report.body_states.setdefault(label, f"failed: {message}")
    for bucket in (
        report.published,
        report.skipped,
        report.supplemented,
        report.up_to_date,
    ):
        if label in bucket:
            bucket.remove(label)
    report.verified.pop(label, None)
    report.pending.pop(label, None)
    _audit_destination(audit, tag_name, label, "pull-failed", message)


async def _record_free_space(
    reader: object,
    destination: Destination,
    label: str,
    report: "PublicationReport",
    audit: Optional[list[str]] = None,
    tag_name: str = "",
) -> None:
    """Read the Forgejo host's free space and put the reading in the report.

    A reading that cannot be made is named (``unavailable: <reason>``), never
    left silent and never a null: it is evidence, not a gate, so it must not
    change the destination's outcome. The reading is audited too, so a reader
    of the run log sees it beside the destination it describes.
    """
    try:
        value = await reader.free_bytes(destination)
    except FreeSpaceUnavailable as exc:
        reading = f"unavailable: {exc}"
    except Exception as exc:  # noqa: BLE001 (evidence, never a gate)
        reading = f"unavailable: {type(exc).__name__}: {exc}"
    else:
        if not isinstance(value, int):
            reading = "unavailable: reader answered no byte count"
        else:
            reading = f"free_bytes={value}"
    report.free_space[label] = reading
    _audit_destination(audit, tag_name, label, "free-space", reading)


def _fail_manifest(
    report: "PublicationReport",
    audit: Optional[list[str]],
    tag_name: str,
    label: str,
    problems: list[str],
) -> None:
    """Fail a destination whose manifest piece is absent or wrong.

    The detail names the piece, its producer and the destination, so an
    operator reading the report alone knows all three.
    """
    detail = (
        f"manifest not satisfied on {label}: " + "; ".join(problems)
    )
    logger.error(f"partial publication: {label} failed: {detail}")
    report.failed.append(label)
    report.failure_details[label] = detail
    report.body_states.setdefault(label, f"failed: {detail}")
    for bucket in (
        report.published,
        report.skipped,
        report.supplemented,
        report.up_to_date,
    ):
        if label in bucket:
            bucket.remove(label)
    report.verified.pop(label, None)
    report.pending.pop(label, None)
    _audit_destination(audit, tag_name, label, "manifest-failed", detail)


def _record_pending(
    report: "PublicationReport",
    audit: Optional[list[str]],
    tag_name: str,
    label: str,
    pending: list[str],
) -> None:
    """Record a destination whose pieces are still on their way: not a
    failure, but a state an operator can read."""
    report.pending[label] = pending
    _audit_destination(audit, tag_name, label, "pending", "; ".join(pending))


async def _judge_channels(
    report: "PublicationReport",
    audit: Optional[list[str]],
    tag_name: str,
    manifest: AssetManifest,
    now: datetime,
    since: Optional[datetime],
    channel_reader: object,
) -> None:
    """Judge the manifest's channels read-only and fold them into the report.

    A satisfied channel gets its own audit line. A pending or failed channel
    is recorded under its ``<channel>:<name>`` label, so an operator sees the
    channel as the subject and, for a failure, the producer and the channel
    form in the same detail. Manual (unprobeable) channels are audited as
    such and are never a failure — unknown is not a verdict.
    """
    unsatisfied: list[str] = []
    verdict = await evaluate_channels(
        manifest,
        tag_name,
        reader=channel_reader if channel_reader is not None else HttpxChannelReader(),
        since=since,
        now=now,
        unsatisfied=unsatisfied,
    )
    for label in verdict.satisfied:
        _audit_destination(audit, tag_name, label, "channel-satisfied")
    for label in verdict.manual:
        _audit_destination(audit, tag_name, label, "channel-manual")
    for piece in verdict.pending:
        label = f"{piece.channel}:{piece.name}"
        _record_pending(report, audit, tag_name, label, [piece.as_text()])
    for piece in verdict.failed:
        label = f"{piece.channel}:{piece.name}"
        _fail_manifest(report, audit, tag_name, label, [piece.as_text()])
    if unsatisfied:
        # A forgejo-produced channel is red on absence at once.
        for entry in unsatisfied:
            label = entry.split(" ", 1)[0]
            _fail_manifest(report, audit, tag_name, label, [entry])


async def _verify_destination_assets(
    adapter: ForgeAdapter,
    destination: Destination,
    report: "PublicationReport",
    audit: Optional[list[str]],
    tag_name: str,
    label: str,
    declared: list[str],
    artifacts: list[tuple[str, bytes]],
    *,
    awaited: frozenset[str],
    deadline_minutes: int,
    now: datetime,
) -> bool:
    """Read the destination's release back and check every declared file.

    The asset set comes from ``list_release_assets`` on the release found by
    tag (REA-013), never from a download (REL-010): the build's bytes are on
    disk, so a missing name or another digest/size is proven locally. On
    success the destination is recorded in ``report.verified`` as
    ``"<name> sha256:<hex>"`` per file, and the audit line reads
    ``result=verified``. On failure the destination leaves ``published`` /
    ``skipped`` / ``supplemented`` / ``up_to_date`` and is recorded in
    ``failed`` with a detail naming each failing file (and both digests where
    the forge exposes one); the audit line reads ``result=verify-failed``.

    An absent file named in ``awaited`` is attached by another run: inside the
    deadline it is recorded in ``report.pending`` and the line reads
    ``result=pending``.
    """
    try:
        found = await adapter.find_release(destination.repo, tag_name)
        if not isinstance(found, dict) or found.get("id") is None:
            return _fail_verification(
                report, audit, tag_name, label,
                [f"release for {tag_name} not found after publication"],
            )
        assets = await adapter.list_release_assets(destination.repo, found["id"])
    except Exception as exc:  # noqa: BLE001 (record — the report, not abort)
        return _fail_verification(
            report, audit, tag_name, label, [f"read-back failed: {exc}"]
        )
    attached = {
        asset.get("name"): asset
        for asset in assets or ()
        if isinstance(asset, dict) and asset.get("name") is not None
    }
    build = dict(artifacts)
    problems: list[str] = []
    pending: list[str] = []
    entries: list[str] = []
    since = _release_clock(found) or now
    still_expected = not deadline_passed(since, deadline_minutes, now)
    for name in declared:
        existing = attached.get(name)
        if existing is None:
            if name in awaited and still_expected:
                pending.append(f"{name} since={since.isoformat()}")
                continue
            problems.append(f"{name} missing")
            continue
        data = build.get(name)
        if data is None:
            # Attached, but this run's build does not carry it: there is no
            # local truth to compare against, so it cannot be proven bad.
            entries.append(name)
            continue
        difference = _asset_difference(existing, data)
        if difference is not None:
            problems.append(f"{name} differs ({difference})")
            continue
        entries.append(f"{name} {_asset_sha256(data)}")
    if problems:
        return _fail_verification(report, audit, tag_name, label, problems)
    if entries:
        report.verified[label] = entries
    if pending:
        _record_pending(report, audit, tag_name, label, pending)
        return True
    _audit_destination(audit, tag_name, label, "verified", ", ".join(entries))
    return True


def _fail_verification(
    report: "PublicationReport",
    audit: Optional[list[str]],
    tag_name: str,
    label: str,
    problems: list[str],
) -> bool:
    """Record a destination whose asset set failed the read-back."""
    detail = "verification failed: " + "; ".join(problems)
    logger.error(f"partial publication: {label} failed: {detail}")
    report.failed.append(label)
    report.failure_details[label] = detail
    # The state is the verification outcome, not the pre-verification one: a
    # destination that published (``written``) and then failed the read-back
    # must not keep reporting that it was written.
    report.body_states[label] = f"failed: {detail}"
    for bucket in (
        report.published,
        report.skipped,
        report.supplemented,
        report.up_to_date,
    ):
        if label in bucket:
            bucket.remove(label)
    report.verified.pop(label, None)
    # One line per destination: the judgement's earlier line (``skipped``,
    # ``incomplete``, ``supplemented``) described a state this failure
    # supersedes, so it is removed rather than left beside the failure.
    _supersede_audit(audit, tag_name, label)
    _audit_destination(audit, tag_name, label, "verify-failed", detail)
    return False


async def _release_tag(
    adapter: ForgeAdapter,
    repo: str,
    tag_name: str,
    config: ReleaseConfig,
    context: ReleaseContext,
) -> None:
    """Release a pushed tag: all gates, then the tag identity, then publication.

    Everything read here is read AT the tag. The first three steps only read and
    refuse; the identity step is the first to write (a tag on the mirror) and the
    publication the second, so any refusal in the gates or in the destination
    resolution happens before a tag is pushed or a release object exists.
    """
    # Artifact directory from the layover's own config (D18); refused before
    # any read or write if it leaves the artifact root.
    artifact_dir = _resolve_artifact_dir(
        context.artifact_dir, getattr(config, "artifact_dir", None)
    )

    try:
        changelog = await adapter.get_file_content(
            repo, config.changelog_path, ref=tag_name
        )
    except Exception as exc:  # noqa: BLE001 (a named refusal, not a fallback)
        raise MissingChangelogEntryError(
            f"MissingChangelogEntryError: could not read {config.changelog_path} "
            f"of {repo} at {tag_name}: {exc}. No notes, so no release."
        ) from exc

    # Destinations from .ops.yaml at the tag; read-only, still before any write.
    try:
        ops_yaml = await adapter.get_file_content(repo, ".ops.yaml", ref=tag_name)
    except Exception as exc:  # noqa: BLE001
        raise MissingOpsYamlError(
            f"MissingOpsYamlError: no readable .ops.yaml of {repo} at {tag_name}: "
            f"{exc}. Refusing rather than publishing to fewer destinations."
        ) from exc

    with tempfile.TemporaryDirectory() as layer3_dir:
        (Path(layer3_dir) / ".ops.yaml").write_text(ops_yaml, encoding="utf-8")
        if not _resolve_publish_destinations(
            context.ops_config, repo, layer3_dir, ("release",)
        ):
            raise MissingReleaseDestinationsError(
                f"MissingReleaseDestinationsError: .ops.yaml of {repo} at "
                f"{tag_name} declares no destination with role 'release'."
            )

        # P36-017: read the per-repository declaration for the body parts
        # (install block and assets line) from the .ops.yaml at the tag.
        # These are business data, never engine defaults.
        layer3_config = load_ops_yaml(layer3_dir)
        install_block = (
            layer3_config.release_body_install_block
            if layer3_config is not None
            else ""
        )
        assets_line = (
            layer3_config.release_body_assets_line
            if layer3_config is not None
            else ""
        )

        # P36-021: the title form. The repository's own release block (Layer 3)
        # wins, then the layover's release block (Layer 2), then the derived
        # default. The template is resolved AFTER the .ops.yaml read so the
        # repository declaration is what the gate sees, and the gate still runs
        # before the CHANGELOG section is extracted (OE-007).
        layer3_release = layer3_config.release if layer3_config is not None else None
        name_template = (
            context.name_template
            or (layer3_release.name_template if layer3_release is not None else None)
            or getattr(config, "name_template", None)
            or DEFAULT_NAME_TEMPLATE
        )
        title_form = render_release_name(name_template, repo, "{tag_name}")
        try:
            check_release_title(tag_name, name_template=title_form)
        except ReleaseTitleError as exc:
            # Criterion 2: the refusal names the repository whose release block
            # declared the template. Only this repository fails; the others of
            # the same run keep their own loaded block and keep running.
            raise ReleaseTitleError(f"{repo}: {exc}") from exc

        notes = extract_changelog_section(changelog, tag_name)

        identity = context.identity

        # Compose the full release body (P36-017) with the engine's composer,
        # from the per-repository declaration at the tag — never from engine
        # defaults. The same composer runs inside ``publish_release``, so the
        # body judged here is the body published there.
        canonical_url = identity.canonical_url.removesuffix(".git")
        changelog_url = (
            f"{canonical_url}/src/tag/{tag_name}/{config.changelog_path}"
        )
        body = compose_release_body(
            repo,
            tag_name,
            notes,
            name_template=name_template,
            install_block=install_block,
            assets_line=assets_line,
            changelog_path=config.changelog_path,
            changelog_url=changelog_url,
        )

        # The external-audience gate runs on the FINAL body before any
        # destination write (P36-017 criterion 3). A tracker reference
        # introduced only by the install block is refused here.
        check_release_notes_audience(body, context.ticket_prefixes)

        # Identity (OE-008), after every gate.
        await push_canonical_tag(
            identity.repo_dir,
            tag_name,
            identity.canonical_url,
            identity.canonical_token,
            identity.mirror_remote,
            identity.runner,
            mirror_token=identity.mirror_token,
        )

        logger.info(f"Publishing release {tag_name} of {repo}")
        report = await ReleaseHandler.publish_release(
            context.ops_config,
            repo,
            tag_name,
            notes,
            artifact_dir,
            token=context.token,
            webhook_secret=context.webhook_secret,
            base_url=context.base_url,
            draft=config.draft,
            prerelease=context.prerelease,
            name_template=name_template,
            adapters=context.adapters,
            credentials=context.credentials,
            repo_dir=layer3_dir,
            roles=("release",),
            skip_existing=True,
            audit=context.audit,
            publisher_login=context.publisher_login,
            release_body=body,
            channel_reader=context.channel_reader,
            files_attached_later=True,
        )
    if report.partial:
        await _notify_partial(context.ops_config, repo, tag_name, report)


def _extract_tag_name(event_type: str, raw: dict[str, Any]) -> str | None:
    """Extract tag name from push or create events."""
    if event_type == "create" and raw.get("ref_type") == "tag":
        return raw.get("ref")

    if event_type == "push":
        ref = raw.get("ref", "")
        if ref.startswith("refs/tags/"):
            return ref.removeprefix("refs/tags/")

    return None
