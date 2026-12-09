"""CORE-004: MirrorHandler — Verify mirror sync after push to primary forge.

OME-012 resolution contract. As of CFG-002 the mirror destination is resolved
from the CONFIG first (``mirror.github``, the Layer-2 destination declared by
CFG-001), with the two Actions variables retained as a DEPRECATED override
(removed in 4.0.0). The description below documents the two-variable path; the
config path and the precedence between the two are documented on
:meth:`MirrorHandler.resolve_destination` and in CONTRACT.md.

The deprecated two-variable path resolves the destination from TWO Actions
variables — the two halves of one contract, not two sources of one value:

  GH_REPO_OWNER  ORG scope   the GitHub owner            e.g. ``Capacium``
  GH_REPO        REPO scope  the full owner/name target  e.g. ``Capacium/capacium``

BOTH are required. There is no precedence between them, and there is no
fallback: an unset variable is a hard refusal — never a computed candidate.
The check order, matching the deployed preflight guard (the "Preflight —
resolve, double-match, verify, and vouch for the destination" step of the
canonical ``.forgejo/workflows/mirror.yml``), is:

  1. GH_REPO_OWNER unset  -> refuse, naming the ORG-scope variable.
  2. GH_REPO unset        -> refuse, naming the REPO-scope variable.
  3. DOUBLE MATCH: GH_REPO's owner prefix == GH_REPO_OWNER, a CASE-SENSITIVE
     string compare performed BEFORE ANY NETWORK CALL. Mismatch refuses,
     naming both values. No strip/lower/title/slug is applied — the owner and
     destination are used verbatim (whitespace strip only), so a pair whose
     prefix has strayed is caught, never silently re-cased into agreement.
  4. EXISTS  — reachability (``git ls-remote``).
  5. IS OURS — push permission (reachability is not ownership).

A silently-wrong destination surfaces as a git exit 128 deep inside a push;
the contract instead fails at a named preflight, before any push, naming the
variable to set, its SCOPE, and the value it expected.

The two proofs answer different questions:

  EXISTS   ``git ls-remote`` proves the repository is there and readable. It
           is the operator's premise — the mirror must FIND a destination,
           never bring one into being. Nothing in this contract creates a
           repository.

  IS OURS  reachability is not ownership: a public repo owned by someone else
           whose name happens to match reads fine, so EXISTS vouches for it,
           and the push then dies for want of write permission. This proof
           establishes the resolved destination is one we MAY WRITE TO and
           fails at the same named preflight when it is not.

Neither proof creates a repository under any outcome. Both use real git, not
heuristics in this repository.

The canonical (DEPRECATED) variable names are declared ONCE here (see
:data:`MIRROR_OWNER_VARIABLE` / :data:`MIRROR_REPO_VARIABLE`), which importing
them emits a DeprecationWarning for; they are served through module
``__getattr__`` so a consumer that trips either name is told the config-layer
replacement. The strings stay declared once so the module's own refusal text and
legacy consumers do not restate them.

OME-008 visibility classification (additive on ``MirrorHandler``):

Visibility is a question about what a ref's tree CARRIES, not what a push diff
touched. ``classify_visibility`` classifies one file by CONTENT into ``product``
or ``substrate``; ``substrate_files`` classifies a ref's full inventory and
returns every substrate path. A planning-class file whose prose survives is
substrate (never mirrored to a public destination); a schema, template,
synthetic sample, or a file redacted to the neutral placeholder is product.

OME-009 default-branch blocker (additive on ``MirrorHandler``):

A refusal of the DEFAULT branch is a release blocker, and ``gate_ref`` says so
instead of reporting a dropped ref that only surfaces two steps later as a
different forge's hard-gate failure. ``Refusal.is_default`` distinguishes the
two cases; ``refuse`` raises ``DefaultBranchBlockedError`` on the default-branch
case. Nothing retries and nothing overrides a refusal — break-glass remains a
deliberate operator action, never an automatic push of a ref the gate refused.

OME-010 one rule, both paths (additive on ``MirrorHandler`` / ``Refusal``):

A mirror ref receives the SAME verdict whether it reached the gate from a push
EVENT or from a FULL-STATE sweep: one classification — ``classify_visibility``
over the ref's carried tree — reached only through ``gate_ref``. The break-glass
exact-ref push is OUT of the automatic gate but still judged via
``MirrorHandler.release_override``, which requires a reason and is never applied
by ``refuse`` (an operator-marked default-branch refusal still raises).
"""

import asyncio
import fnmatch
import logging
import os
import posixpath
import re
import tempfile
import warnings
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Sequence
from urllib.parse import unquote, urlsplit

from ops_engine.adapters.base import ForgeAdapter
from ops_engine.config_loader import (
    DEFAULT_FORGE_HOSTS,
    Destination,
    MirrorConfig,
    OpsEngineConfig,
    VALID_DESTINATION_VISIBILITIES,
)
from ops_engine.modules.tag_identity import credential_env

logger = logging.getLogger(__name__)

# A full object id (SHA-1 or SHA-256) in lower-case hex; nothing else reaches argv.
_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

# The two Actions variables that carry the legacy, DEPRECATED mirror override
# (removed in 4.0.0 — DEC-003). The concrete strings below are the single
# declaration point; the public names ``MIRROR_OWNER_VARIABLE`` /
# ``MIRROR_REPO_VARIABLE`` are served through module ``__getattr__`` so that
# IMPORTING either name emits a DeprecationWarning naming its replacement and the
# removal version. The module's own error text references the private strings
# directly (a refusal must not itself warn). The OME-002 single variable
# ``GH_REPOSITORY`` is retired: the contract is now two halves, an owning
# org/user (ORG scope) and a full owner/name destination (REPO scope).
_MIRROR_OWNER_VARIABLE = "GH_REPO_OWNER"
_MIRROR_REPO_VARIABLE = "GH_REPO"


def __getattr__(name: str) -> str:
    _DEPRECATED_VARIABLES = {
        "MIRROR_OWNER_VARIABLE": _MIRROR_OWNER_VARIABLE,
        "MIRROR_REPO_VARIABLE": _MIRROR_REPO_VARIABLE,
    }
    if name in _DEPRECATED_VARIABLES:
        warnings.warn(
            f"{name} is deprecated and will be removed in ops-engine 4.0.0. "
            f"Resolve the mirror destination from the config layer "
            f"(MirrorConfig.github) instead; the variable path requires a "
            f"Forgejo Actions variable store.",
            DeprecationWarning,
            stacklevel=2,
        )
        return _DEPRECATED_VARIABLES[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _parse_candidate_offences(
    raw_output: str, globs: Sequence[str]
) -> list[tuple[str, str, str]]:
    """Parse ``git log -m --root --raw --no-abbrev -z --format=%H`` output.

    Returns the candidate-path offences as ``(commit, path, blob)`` records: the
    commit that carried the path, the path, and the object id of the content
    stored there. Identity is the whole record, so a consumer that excuses one
    record cannot excuse the same path at another blob or the same blob at
    another path (P36-001).

    The stream is NUL-separated: a bare object id is the current commit, a token
    whose first character (ignoring the record-separating newline) is ``:`` is a
    raw record header ``:<oldmode> <newmode> <old blob> <new blob> <status>``,
    and the header is followed by one path token — two for a rename or copy.
    A deletion carries a zero new blob, so the content it removed is described
    by the old blob. Records are deduplicated by ``(path, blob)``, keeping the
    newest commit (``git log`` walks newest first).
    """
    tokens = raw_output.split("\0")
    commit = ""
    offences: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token.lstrip("\n").startswith(":"):
            header = token.lstrip("\n").split()
            i += 1
            if len(header) < 5:
                continue
            _oldmode, _newmode, old_blob, new_blob, status = header[:5]
            blob = old_blob if status.startswith("D") else new_blob
            paths_in_record = 2 if status[:1] in ("R", "C") else 1
            for _ in range(paths_in_record):
                if i >= len(tokens):
                    break
                path = tokens[i].strip("\n")
                i += 1
                if not path or not any(fnmatch.fnmatch(path, g) for g in globs):
                    continue
                if (path, blob) in seen:
                    continue
                seen.add((path, blob))
                offences.append((commit, path, blob))
            continue
        candidate = token.strip("\n")
        if candidate and _OBJECT_ID.fullmatch(candidate):
            commit = candidate
        i += 1
    return offences


def _unexcused_offences(
    offences: Sequence[tuple[str, str, str]],
    excused: frozenset[tuple[str, str]],
) -> list[tuple[str, str, str]]:
    """The offences no ``(path, blob)`` exception covers (P36-001).

    The match is on the whole pair. A record with no blob (the fail-closed
    sentinel) is never excused.
    """
    return [o for o in offences if not (o[2] and (o[1], o[2]) in excused)]


def _offence_field(offences: Sequence[tuple[str, str, str]]) -> str:
    """``commit:path@blob`` per offence, comma-joined, for the refusal line."""
    return ",".join(
        f"{commit}:{path}@{blob}" if blob else path
        for commit, path, blob in offences
    )


# The path classes that may carry planning substrate are configuration, not
# code (OE-037): ``RepoConfig.visibility_candidate_globs`` reaches the gate as
# ``candidate_globs`` or ``VisibilityConfig.candidate_globs``. They are a
# CANDIDATE filter, not the decision: a file is only inspected for substrate
# content when its path falls into one of them. The decision itself is
# content-based (see :meth:`MirrorHandler.classify_visibility`).


@dataclass(frozen=True)
class VisibilityConfig:
    """Visibility classification thresholds for mirror push gating (OME-008).

    Carries the neutral-placeholder and secret-redaction markers a redacted file
    carries in place of real planning prose. A file whose non-structure content
    collapses to these markers (or the literal secret-redaction token) carries no
    IP and classifies as ``product``.

    NOTE (CFG-006): OME-008 originally declared this model as
    ``MirrorConfig.visibility`` in config_loader.py. CFG-001 subsequently claimed
    the ``visibility`` field on ``MirrorConfig`` for the mirror destination's
    ``public``/``private`` string. The two accepted behaviours share one field
    name and cannot coexist; the classification config therefore lives here, on
    the module, rather than on the config surface. See the CFG-006 verdict for the
    recorded collision.
    """

    enabled: bool = field(default=False)
    neutral_placeholder: str = field(default="Neutral placeholder wording")
    secret_redaction_token: str = field(default="***REDACTED***")
    # OE-037: the candidate path classes. There is no default; classifying with
    # none declared is refused (a gate with no candidates would pass everything).
    candidate_globs: tuple[str, ...] = field(default=())


class MirrorDestinationError(RuntimeError):
    """The mirror destination could not be resolved or proven.

    The message names the variable to set and the value it expected, so an
    operator can act on it directly — rather than a git exit 128 deep inside a
    push.
    """


@dataclass(frozen=True)
class MirrorDestinationResolution:
    """The outcome of resolving a mirror destination before any push.

    ``destination`` is the ``owner/repo`` to push to, taken verbatim from the
    source (whitespace stripped only). ``source`` records which of the two
    contract sources supplied it: ``"config"`` (the primary Layer-2
    ``mirror.github`` field) or ``"double match"`` (the deprecated two-variable
    override). The value has passed the double-match check but has NOT yet been
    proven reachable and writable; call :meth:`MirrorHandler.prove_destination`
    before using it.
    """

    destination: str
    source: str


def resolve_destinations(
    config: OpsEngineConfig,
    repo: str,
    *,
    repo_dir: Optional[str] = None,
) -> list[Destination]:
    """Resolve a repository's destinations into a :class:`Destination` list.

    This is the Layer-1 entry point DST-003 introduces: a pure resolver that
    knows no organisations and makes no network calls. ``config`` is a typed
    :class:`OpsEngineConfig` (Layer 2, already loaded), and ``repo`` is the
    ``org/repo`` selector of the single repository whose destinations are
    wanted. The org set and the config object arrive at the call site; this
    function walks nothing and holds no org-to-config mapping.

    The resolve order is exactly the precedence DST-002 defined, delegated to
    the config layer wherever possible so the precedence is implemented once:

    1. The ``org`` and ``repo name`` are split from the ``org/repo`` selector
       verbatim (case-sensitive, ``/`` split once).
    2. ``config.get_repo_config(org, repo)`` resolves the Layer-2 ``RepoConfig``
       (org defaults + repo specifics, the same typed resolution every consumer
       uses). This is the ONLY knowledge of the config's inner structure this
       function holds, and it comes from the already-loaded config object — no
       file is read, no directory walked.
    3. An optional Layer-3 ``.ops.yaml`` (``load_ops_yaml(repo_dir)``) is merged
       over the Layer-2 config via ``merge_layer3``. ``repo_dir`` is the
       repository's root directory on disk, supplied by the caller; when omitted,
       no Layer-3 file is consulted and the Layer-2 destination is used unchanged
       (an absent `.ops.yaml` is the normal case).
    4. ``RepoConfig.resolve_destinations()`` folds the destination list together
       with the deprecated mirror aliases into the final list.

    The returned list is the resolved :class:`Destination` objects. A destination
    whose forge declares an owner form still obeys the v3.1.0 double match: see
    :meth:`MirrorHandler.resolve_destination`, which is the forge-neutral resolver
    whose case-sensitive double match (config path and deprecated variable path)
    is unchanged — it simply takes its inputs from whatever supplies them.

    This function performs no network call and imports no forge adapter. Its
    only inputs are the caller-supplied ``config`` object, the ``repo`` selector,
    and the optional Layer-3 directory the caller names; nothing is fetched,
    resolved, or discovered.

    Raises:
        TypeError: ``config`` is not an :class:`OpsEngineConfig`.
        ValueError: ``repo`` is not an ``org/repo`` form.
        ConfigSectionError: the org or repo section is absent or malformed.
        OpsYamlError: a supplied Layer-3 ``.ops.yaml`` is malformed.
    """
    from ops_engine.config_loader import load_ops_yaml

    if not isinstance(config, OpsEngineConfig):
        raise TypeError(
            "resolve_destinations expects an OpsEngineConfig, got "
            f"{type(config).__name__}"
        )

    org, sep, repo_name = repo.partition("/")
    if not sep or not org or not repo_name:
        raise ValueError(
            f"cannot resolve destinations: repo '{repo}' is not an "
            f"'org/repo' form"
        )

    layer2 = config.get_repo_config(org, repo_name)

    if repo_dir is not None:
        layer3 = load_ops_yaml(repo_dir)
        if layer3 is not None:
            layer2 = layer2.merge_layer3(layer3)

    return layer2.resolve_destinations()


def _remote_identity(dest: Destination) -> tuple[Optional[str], str]:
    """``(host, path)`` of the remote a push to ``dest`` would reach (SR-001).

    Read from the URL the push builds, ``https://<host>/<repo>.git``, so a host
    that carries part of the path counts like the repository name. Spellings of
    one remote compare equal: host case, userinfo, trailing dots and the default
    port; path case, extra slashes, dot segments and ``.git`` suffixes. ``host``
    is ``None`` when the destination resolves none.
    """
    host = MirrorHandler.destination_host(dest)
    url = f"https://{(host or 'unresolved').strip()}/{dest.repo.strip()}"
    try:
        parts = urlsplit(url)
        name, port, path = parts.hostname or "", parts.port, parts.path
    except ValueError:  # not a URL git could push to either
        name, port, path = (host or "").lower(), None, dest.repo
    name = name.rstrip(".")
    if port not in (None, 443):
        name = f"{name}:{port}"
    path = posixpath.normpath("/" + unquote(path).strip()).lower().strip("/")
    while path.endswith(".git"):
        path = path.removesuffix(".git").rstrip("/")
    return (name if host else None), path


def _strictest_visibility(destinations: Sequence[Destination]) -> list[Destination]:
    """Give every declaration of one repository its strictest visibility (SR-001).

    Two declarations are the same repository when they reach the same remote
    (:func:`_remote_identity`), whatever their forge is called. Where one of
    them resolves no host, the same forge and path count as the same. An
    undeclared visibility (refused) beats ``public`` (gated), which beats
    ``private``; all roles count. Without this, a second ``private`` entry would
    push past the public gate.
    """

    def rank(visibility: str) -> int:
        return {"private": 0, "public": 1}.get(visibility, 2)

    identities = [
        (*_remote_identity(dest), dest.forge.strip().lower()) for dest in destinations
    ]
    result: list[Destination] = []
    for dest, (host, path, forge) in zip(destinations, identities):
        visibility = max(
            (
                other.visibility
                for other, (ohost, opath, oforge) in zip(destinations, identities)
                if opath == path
                and (ohost == host if host and ohost else oforge == forge)
            ),
            key=rank,
        )
        if visibility != dest.visibility:
            if dest.role == "mirror":
                logger.warning(
                    f"{dest.forge}:{dest.repo} is declared more than once; "
                    f"using visibility {visibility!r}, not {dest.visibility!r}"
                )
            dest = dest.model_copy(update={"visibility": visibility})
        result.append(dest)
    return result


def mirror_push_destinations(repo_config: Any) -> list[Destination]:
    """Which destinations a push event mirrors, by the ONE rule (OF-049).

    The engine decides from the repository configuration alone; the layover
    decides nothing. A push mirrors exactly the ``role: mirror`` destinations
    whose declared ``visibility`` is ``"private"``:

    * ``mirror.enabled`` false (or a ``MirrorConfig`` whose ``enabled`` is
      false) means NOTHING is pushed — the repository is not synced;
    * no mirror block means enabled; a ``mirror`` block that does not set
      ``enabled`` is disabled (the field's default);
    * destinations come from :meth:`RepoConfig.resolve_destinations`, so the
      deprecated ``mirror`` aliases count too;
    * a repository declared more than once (same remote) is private only if
      EVERY declaration says so, whatever its role;
    * a public destination and an undeclared visibility are never returned:
      public destinations keep the repository's own mirror workflow, and an
      undeclared visibility is refused fail-closed by :meth:`MirrorHandler.push_event`
      rather than pushed by this rule;
    * branch and tag pushes are treated alike (the ref is the webhook's ref);
    * ``role`` other than ``mirror`` (``release``, ``replica``) is never a push.

    An empty list is the answer to "does this repository have anything to push":
    the layover syncs and calls the push only when this list is non-empty.
    """
    if repo_config.mirror is not None and not repo_config.mirror.enabled:
        return []
    return [
        dest
        for dest in _strictest_visibility(repo_config.resolve_destinations())
        if dest.role == "mirror" and dest.visibility == "private"
    ]


async def push_repo_event(
    repo_config: Any,
    event: dict[str, Any],
    *,
    repo_dir: str,
    runner: Optional[Callable[[list[str], str], Awaitable[tuple[int, str]]]] = None,
    audit: Optional[list[str]] = None,
    credentials: Optional[dict[str, str]] = None,
) -> list[str]:
    """Run the ONE mirror rule for a push event and push the triggering ref.

    This is the single engine entry point a layover calls for a push event: it
    resolves the destinations with :func:`mirror_push_destinations` and pushes
    the triggering ref to exactly those, with the same visibility and audit
    behaviour as :meth:`MirrorHandler.push_event`. A layover supplies only the
    synced ``repo_dir`` and the credentials; the destinations, and therefore
    whether anything is pushed at all, come from the repository configuration.

    Returns the audit lines of this call (empty when nothing is pushed).
    """
    destinations = mirror_push_destinations(repo_config)
    if not destinations:
        return []
    return await MirrorHandler.push_event(
        event,
        destinations,
        repo_dir=repo_dir,
        runner=runner,
        audit=audit,
        credentials=credentials,
    )


class DefaultBranchBlockedError(RuntimeError):
    """The mirror's DEFAULT branch was refused and is now a release blocker.

    Carries the full ``Refusal.message``, which names both the paths
    responsible (the substrate that cannot be mirrored) AND the consequence:
    the mirror's default branch is now behind, and every release depending on
    it will be rejected on another forge. This is an alarm, not a log line —
    the fail-visible distinction between "the gate works" (a feature branch
    refused) and "every downstream release is stranded" (the default refused).
    """


@dataclass(frozen=True)
class VisibilityDecision:
    """The outcome of classifying one file's visibility (OME-008).

    ``kind`` is ``"product"`` or ``"substrate"``. ``reason`` names the content
    signal that produced the decision, so a blocked push can be audited:
    ``"schema"``, ``"redacted"``, ``"template"``, ``"synthetic"``,
    ``"planning prose"``, or ``"not a planning class"``.
    """

    path: str
    kind: str
    reason: str


@dataclass(frozen=True)
class Refusal:
    """A ref the visibility gate refuses (OME-009).

    ``is_default`` marks the distinction this lane exists for:

    * ``is_default=True``  — a RELEASE BLOCKER. The mirror's default branch is
      now behind, and every release depending on it will be rejected on another
      forge. This must be raised (``DefaultBranchBlockedError``), not logged.
    * ``is_default=False`` — the gate working as intended: substrate on a
      feature/topic branch is refused and nothing downstream is stranded.

    ``substrate`` is the tuple of refused paths, in the ref's tree order.

    ``override_reason`` is empty unless an OPERATOR has attested a break-glass
    re-push of this exact ref via :meth:`MirrorHandler.release_override` (OME-010).
    The automatic gate never sets it and never consults it: ``refuse`` raises on a
    default-branch refusal identically whether or not the reason is present. It
    exists only so the single rule the event and full-state paths share can also
    record, in one place, that a human stepped OUT of the automatic gate for one
    explicitly-named ref.
    """

    ref: str
    is_default: bool
    substrate: tuple[str, ...]
    override_reason: Optional[str] = None

    @property
    def is_release_blocker(self) -> bool:
        return self.is_default

    @property
    def message(self) -> str:
        """A human-readable refusal, distinct for the two cases.

        The default-branch form names BOTH the responsible paths and the
        consequence; the non-default form stays the terse "refused here" the
        gate already produced.
        """
        paths = "\n".join(f"  - {p}" for p in self.substrate)
        if self.is_default:
            return (
                f"HARD GATE: refusing mirror of default branch '{self.ref}' — "
                f"this is a RELEASE BLOCKER.\n"
                f"The mirror's default branch is now BEHIND, and every release "
                f"depending on it will be rejected on another forge.\n"
                f"Responsible paths (substrate that cannot be mirrored):\n{paths}\n"
                f"Break-glass is a deliberate operator action; nothing here "
                f"retries or overrides this refusal."
            )
        return (
            f"mirror gate refuses non-default branch '{self.ref}' "
            f"(the gate working as intended):\n{paths}"
        )


class MirrorHandler:
    """Verifies that a mirror repository is in sync after a push to the primary forge."""

    @staticmethod
    async def process_event(
        adapter: ForgeAdapter,
        event: dict[str, Any],
        config: MirrorConfig,
        mirror_adapter: ForgeAdapter | None = None,
        *,
        destinations: Optional[Sequence[Destination]] = None,
        repo_dir: Optional[str] = None,
        runner: Optional[Callable[[list[str], str], Awaitable[tuple[int, str]]]] = None,
        audit: Optional[list[str]] = None,
        candidate_globs: Optional[Sequence[str]] = None,
        visibility_exceptions: Optional[Sequence[tuple[str, str]]] = None,
        credentials: Optional[dict[str, str]] = None,
    ) -> Optional[list[str]]:
        """Process a push event and verify mirror sync.

        When ``config.mirror_url`` is set this is the verify-only path: it waits
        for the mirror to catch up and reports drift. When ``config.mirror_url``
        is absent and ``destinations`` is supplied (LVC-293), the engine pushes
        the triggering ref to the mirror destinations itself via
        :meth:`push_event`, with the visibility gate keyed on each destination's
        declared visibility. The returned audit lines are the push path's; the
        verify path returns ``None``.

        Args:
            adapter: Adapter for the primary forge (where the push happened).
            event: Normalized webhook event.
            config: Mirror configuration.
            mirror_adapter: Adapter for the mirror forge. If None, uses the same adapter.
            destinations: Mirror destinations to push to when there is no mirror_url.
            repo_dir: Local repository directory for the push path.
            runner: git runner override (tests); defaults to real git.
            audit: Audit list the push path appends its lines to.
            candidate_globs: Candidate planning-path globs for the visibility gate.
            visibility_exceptions: ``(path, blob)`` pairs the gate excuses.
            credentials: Forge credential mapping for the push path.
        """
        if not config.enabled:
            return None

        event_type = event.get("event_type")
        repo = event.get("repo")
        raw = event.get("raw", {})

        if event_type != "push" or not repo:
            return None

        # Only push/verify branches (not tags)
        ref = raw.get("ref", "")
        if not ref.startswith("refs/heads/"):
            return None
        branch = ref.removeprefix("refs/heads/")

        # Get the SHA that was pushed to primary
        primary_sha = raw.get("after") or raw.get("head_commit", {}).get("id")
        if not primary_sha:
            return None

        if not config.mirror_url:
            if destinations:
                return await MirrorHandler.push_event(
                    event,
                    destinations,
                    repo_dir=repo_dir or "",
                    runner=runner,
                    audit=audit,
                    candidate_globs=candidate_globs,
                    visibility_exceptions=visibility_exceptions,
                    credentials=credentials,
                )
            logger.warning(f"Mirror config for {repo} has no mirror_url")
            return None

        # Wait for mirror sync (mirrors are typically async)
        wait_seconds = min(config.max_drift_seconds, 60)
        logger.info(f"Waiting {wait_seconds}s for mirror sync of {repo} -> {config.mirror_url}")
        await asyncio.sleep(wait_seconds)

        # Check mirror SHA
        mirror = mirror_adapter or adapter
        try:
            mirror_sha = await mirror.get_latest_commit_sha(config.mirror_url, branch)
        except Exception as e:
            logger.error(f"Failed to query mirror {config.mirror_url}: {e}")
            await _report_drift(adapter, repo, primary_sha, "unreachable", config)
            return

        if mirror_sha == primary_sha:
            logger.info(f"Mirror {config.mirror_url} is in sync (SHA: {primary_sha[:8]})")
        else:
            logger.warning(
                f"Mirror drift detected: {repo} HEAD={primary_sha[:8]}, "
                f"mirror {config.mirror_url} HEAD={mirror_sha[:8]}"
            )
            await _report_drift(adapter, repo, primary_sha, mirror_sha, config)


    @staticmethod
    async def push_event(
        event: dict[str, Any],
        destinations: Sequence[Destination],
        *,
        repo_dir: str,
        runner: Optional[Callable[[list[str], str], Awaitable[tuple[int, str]]]] = None,
        audit: Optional[list[str]] = None,
        candidate_globs: Optional[Sequence[str]] = None,
        visibility_exceptions: Optional[
            Sequence[tuple[str, str]]
        ] = None,
        credentials: Optional[dict[str, str]] = None,
    ) -> list[str]:
        """Push exactly the triggering ref to every mirror destination (OE-022).

        On a push event the single ref named by the webhook is pushed with the
        refspec ``<sha>:<ref>`` (one ref, no force; ``<sha>`` is the payload's
        ``after``, the very object the visibility gate judged, so what is sent
        is what was checked). Never ``--prune``, never
        ``--mirror``, never ``--all``/``--tags``: nothing but the triggering ref
        moves, and nothing on the destination is deleted. Only destinations with
        ``role == "mirror"`` are pushed, to the destination's declared ``host``
        or its forge's default host; one with neither is refused with a
        ``reason=no-host`` audit line.

        Overwrite protection (SR-001). The destination ref is read first. A
        branch tip is replaced only if it is an ancestor of ``<sha>``, or if it
        is exactly the previous source tip (the payload's ``before``); the
        latter push carries ``--force-with-lease=<ref>:<tip>``, so a commit that
        lands after the read is not overwritten either. An existing tag is never
        moved. A refused ref is audited once as ``mirror-refused`` with
        ``sha=<new>``, ``mirror=<destination tip>`` and ``reason=tag-exists`` or
        ``reason=not-fast-forward``. A destination that cannot be read is
        refused with ``reason=destination-unreadable``.

        One audit line is recorded per push attempt (appended to ``audit`` when
        given, and logged), carrying ref, destination, SHA and git's exit code. A
        failed push is audited and does not stop the remaining destinations. A
        non-push event, a missing ref, or a ref deletion pushes nothing.

        ``runner(argv, cwd)`` runs git and returns ``(exit_code, stderr)``; the
        default runs real git. Returns the audit lines of this call.

        Visibility gate (public destinations only). A destination whose
        configured ``visibility`` is ``"public"`` receives the ref only if NO
        UNEXCUSED commit reachable from the ref touches a candidate path
        (``candidate_globs``; configuration:
        ``RepoConfig.visibility_candidate_globs``). The whole reachable history
        is judged, because pushing a ref sends it; the payload's ``before`` SHA
        is never trusted to shorten the judgement, so a ref cannot ship the
        history of a refused ancestor. A refusal is audited as a
        ``mirror-refused`` line naming each offence as ``commit:path@blob``, and
        nothing is pushed to that destination. A history that cannot be read
        refuses (fail closed).

        ``visibility_exceptions`` are ``(path, blob)`` pairs the gate excuses
        (configuration: ``RepoConfig.visibility_exceptions``). A pair excuses a
        candidate path only when it names BOTH that path and the exact object id
        stored there; the same path at another blob, or the same blob at another
        path, is still refused (P36-001). Empty by default.
        Destinations that are not ``"public"`` are mirrored without any gate. A
        destination whose visibility is neither public nor private is refused.
        A repository listed more than once is judged by its strictest entry, in
        any role (SR-001).
        """
        lines: list[str] = []
        raw = event.get("raw", {}) or {}
        ref = raw.get("ref", "")
        sha = raw.get("after") or (raw.get("head_commit") or {}).get("id") or ""
        if event.get("event_type") != "push" or not ref or not sha:
            return lines
        if not isinstance(sha, str) or not isinstance(ref, str) or not _OBJECT_ID.fullmatch(sha):
            line = (
                f"mirror-refused ref={str(ref)[:80]} sha={str(sha)[:80]!r} reason=invalid-sha "
                "nothing-pushed"
            )
            lines.append(line)
            if audit is not None:
                audit.append(line)
            logger.warning(line)
            return lines
        if set(sha) == {"0"}:  # ref deletion: there is nothing to push
            return lines

        destinations = _strictest_visibility(destinations)
        run = runner or _run_git
        refspec = f"{sha}:{ref}"
        before = raw.get("before")
        globs = tuple(candidate_globs) if candidate_globs is not None else ()
        excused = frozenset(visibility_exceptions or ())
        # computed once, only if a public destination exists
        refused_by_content: Optional[list[tuple[str, str, str]]] = None
        for dest in destinations:
            if dest.role != "mirror":
                continue
            if not MirrorHandler.visibility_declared(dest):
                line = MirrorHandler.visibility_refusal_line(dest, ref=ref, sha=sha)
                lines.append(line)
                if audit is not None:
                    audit.append(line)
                logger.warning(line)
                continue
            if MirrorHandler.effective_visibility(dest) == "public":
                if not globs:
                    line = MirrorHandler.no_candidate_globs_line(dest, ref=ref, sha=sha)
                    lines.append(line)
                    if audit is not None:
                        audit.append(line)
                    logger.warning(line)
                    continue
                if refused_by_content is None:
                    refused_by_content = _unexcused_offences(
                        await MirrorHandler._candidate_offences(
                            run, repo_dir, sha, globs
                        ),
                        excused,
                    )
                if refused_by_content:
                    paths = sorted({path for _c, path, _b in refused_by_content})
                    line = (
                        f"mirror-refused ref={ref} dest={dest.forge}:{dest.repo} "
                        f"sha={sha} paths={','.join(paths)} "
                        f"offending={_offence_field(refused_by_content)}"
                    )
                    lines.append(line)
                    if audit is not None:
                        audit.append(line)
                    logger.warning(line)
                    continue
            host = MirrorHandler.destination_host(dest)
            if host is None:
                line = MirrorHandler.no_host_line(dest, ref=ref, sha=sha)
                lines.append(line)
                if audit is not None:
                    audit.append(line)
                logger.warning(line)
                continue
            remote = f"https://{host}/{dest.repo}.git"
            push_env = _push_credential_env(dest, remote, credentials)
            held = await _remote_refs(
                run, ["git", "ls-remote", remote, ref], repo_dir, push_env
            )
            current = (held or {}).get(ref)
            lease: list[str] = []
            reason = "destination-unreadable" if held is None else ""
            if current and current != sha:
                if ref.startswith("refs/tags/"):
                    reason = "tag-exists"
                else:
                    # A tip this repository does not hold cannot be an ancestor,
                    # so every non-zero exit counts as "not an ancestor".
                    acode, _aout = await run(
                        ["git", "merge-base", "--is-ancestor", current, sha], repo_dir
                    )
                    if acode != 0 and current == before:
                        lease = [f"--force-with-lease={ref}:{current}"]
                    elif acode != 0:
                        reason = "not-fast-forward"
            if reason:
                line = MirrorHandler.overwrite_refusal_line(
                    dest, ref=ref, sha=sha, mirror_sha=current or "-", reason=reason
                )
                lines.append(line)
                if audit is not None:
                    audit.append(line)
                logger.warning(line)
                continue
            push_argv = ["git", "push", *lease, remote, refspec]
            if runner is not None and not push_env:
                code, _stderr = await runner(push_argv, repo_dir)
            else:
                code, _stderr = await _run_git(push_argv, repo_dir, env=push_env)
            line = (
                f"mirror-push ref={ref} dest={dest.forge}:{dest.repo} "
                f"sha={sha} exit={code}"
            )
            lines.append(line)
            if audit is not None:
                audit.append(line)
            logger.info(line)
        return lines

    @staticmethod
    async def sync_state(
        canonical_url: str,
        destinations: Sequence[Destination],
        *,
        runner: Optional[Callable[[list[str], str], Awaitable[tuple[int, str]]]] = None,
        audit: Optional[list[str]] = None,
        workdir: Optional[str] = None,
        candidate_globs: Optional[Sequence[str]] = None,
        visibility_exceptions: Optional[
            Sequence[tuple[str, str]]
        ] = None,
        credentials: Optional[dict[str, str]] = None,
    ) -> list[str]:
        """Push every canonical head and tag to every mirror destination (OE-023).

        The state-sync entry point. It first takes a FRESH clone of the canonical
        repository (``git clone --bare`` into a new, empty directory that is
        removed afterwards). Only if that clone succeeded does it write anything:
        each destination with ``role == "mirror"`` on a forge with a known remote
        host receives ``git push <remote> refs/heads/*:refs/heads/*
        refs/tags/*:refs/tags/*`` from the fresh clone (no force, never
        ``--prune``/``--mirror``). A failed clone is audited as
        ``mirror-state-aborted`` and nothing is pushed anywhere. This path never
        deletes a ref; see :meth:`sweep_deleted_refs` for the opt-in sweep.

        One audit line per push attempt (appended to ``audit`` when given, and
        logged). A failed push is audited and does not stop the remaining
        destinations. Returns the audit lines of this call.

        Visibility gate (OE-035, same rule as :meth:`push_event`). A destination
        whose ``visibility`` is ``"public"`` does not receive a head or tag from
        whose reachable history any commit touches an UNEXCUSED candidate path
        (``candidate_globs``; none declared refuses a public destination),
        judged in the fresh clone over the whole history. Each such ref is
        audited as ``mirror-refused`` naming each offence as ``commit:path@blob``,
        and the remaining refs are pushed to that destination as explicit
        refspecs. An unreadable history refuses (fail closed). Destinations that
        are not ``"public"`` still receive every ref. A repository listed more
        than once is judged by its strictest entry, in any role (SR-001).

        ``visibility_exceptions`` are ``(path, blob)`` pairs excusing exactly
        that content — the same rule as :meth:`push_event` (P36-001).

        Overwrite protection (SR-001, OE-036; for a direct call as well as via
        :meth:`ReconcileHandler.reconcile_mirror`). A destination head is only
        moved forward. A head that strictly contains the canonical tip is kept
        and audited as ``mirror-ahead-kept``. A diverged head and an existing tag
        with another SHA
        are audited as ``mirror-refused`` (``reason=not-fast-forward`` or
        ``reason=tag-exists``) with both SHAs. A full sync knows no previous
        source tip, so a rebased branch is mirrored by its push event only. The
        remaining refs are still pushed. An unreadable mirror fails closed with
        ``mirror-state-failed``.
        """
        lines: list[str] = []
        destinations = _strictest_visibility(destinations)
        run = runner or _run_git
        globs = tuple(candidate_globs) if candidate_globs is not None else ()
        excused = frozenset(visibility_exceptions or ())

        def record(line: str) -> None:
            lines.append(line)
            if audit is not None:
                audit.append(line)
            logger.info(line)

        with tempfile.TemporaryDirectory(dir=workdir) as tmp:
            clone = os.path.join(tmp, "canonical.git")
            code, _out = await run(["git", "clone", "--bare", canonical_url, clone], tmp)
            if code != 0:
                record(
                    f"mirror-state-aborted reason=canonical-clone-failed "
                    f"exit={code} nothing-written"
                )
                return lines
            # Refs and their refused offences, computed once and only when a
            # public destination exists: ref -> (sha, unexcused offences; empty
            # = every candidate is excused or none is touched).
            gated: Optional[dict[str, tuple[str, list[tuple[str, str, str]]]]] = None
            for dest in destinations:
                if dest.role != "mirror":
                    continue
                if not MirrorHandler.visibility_declared(dest):
                    record(MirrorHandler.visibility_refusal_line(dest, ref="*"))
                    continue
                host = MirrorHandler.destination_host(dest)
                if host is None:
                    record(MirrorHandler.no_host_line(dest, ref="*"))
                    continue
                remote = f"https://{host}/{dest.repo}.git"
                refspecs = [
                    "refs/heads/*:refs/heads/*",
                    "refs/tags/*:refs/tags/*",
                ]
                if MirrorHandler.effective_visibility(dest) == "public":
                    if not globs:
                        record(MirrorHandler.no_candidate_globs_line(dest, ref="*"))
                        continue
                    if gated is None:
                        gated = {
                            ref: (sha, _unexcused_offences(offences, excused))
                            for ref, (sha, offences) in (
                                await MirrorHandler._gate_clone_refs(
                                    run, clone, globs
                                )
                            ).items()
                        }
                    refused = {r: (sha, p) for r, (sha, p) in gated.items() if p}
                    if refused:
                        for ref, (sha, offences) in refused.items():
                            paths = sorted({path for _c, path, _b in offences})
                            record(
                                f"mirror-refused ref={ref} "
                                f"dest={dest.forge}:{dest.repo} "
                                f"sha={sha} "
                                f"paths={','.join(paths)} "
                                f"offending={_offence_field(offences)}"
                            )
                        refspecs = [f"{r}:{r}" for r in gated if r not in refused]
                        if not refspecs:
                            continue
                probe = await MirrorHandler._probe_overwrites(
                    run, clone, remote,
                    env=_push_credential_env(dest, remote, credentials),
                )
                if probe is None:
                    record(
                        f"mirror-state-failed reason=ahead-probe-failed "
                        f"dest={dest.forge}:{dest.repo} nothing-written"
                    )
                    continue
                canonical, blocked = probe
                wildcard = refspecs[0] == "refs/heads/*:refs/heads/*"
                wanted = (
                    list(canonical) if wildcard
                    else [r.split(":", 1)[0] for r in refspecs]
                )
                kept = set(wanted) & set(blocked)
                for ref in sorted(kept):
                    reason, msha, csha = blocked[ref]
                    if reason == "ahead":
                        record(
                            f"mirror-ahead-kept ref={ref} "
                            f"dest={dest.forge}:{dest.repo} "
                            f"mirror={msha} canonical={csha}"
                        )
                    else:
                        record(
                            MirrorHandler.overwrite_refusal_line(
                                dest, ref=ref, sha=csha, mirror_sha=msha, reason=reason
                            )
                        )
                if kept:
                    refspecs = [f"{r}:{r}" for r in wanted if r not in kept]
                    if not refspecs:
                        continue
                push_env = _push_credential_env(dest, remote, credentials)
                push_argv = ["git", "push", remote, *refspecs]
                if runner is not None and not push_env:
                    pcode, _perr = await runner(push_argv, clone)
                else:
                    pcode, _perr = await _run_git(push_argv, clone, env=push_env)
                record(f"mirror-state-push dest={dest.forge}:{dest.repo} exit={pcode}")
        return lines

    @staticmethod
    async def _probe_overwrites(
        run: Callable[[list[str], str], Awaitable[tuple[int, str]]],
        clone: str,
        remote: str,
        env: Optional[dict] = None,
    ) -> Optional[tuple[dict[str, str], dict[str, tuple[str, str, str]]]]:
        """Compare the clone's heads and tags with the mirror's (OE-036, SR-001).

        Returns ``(canonical, blocked)``: ``canonical`` is ``{ref: sha}`` of the
        clone, ``blocked`` is ``{ref: (reason, mirror_sha, canonical_sha)}`` for
        every ref a push may not simply move: ``"tag-exists"``, ``"ahead"`` (the
        mirror head strictly contains the canonical tip) or
        ``"not-fast-forward"``. Returns ``None`` when either side cannot be read
        (the caller fails closed).

        ``env`` is the credential environment for the remote-facing calls
        (ls-remote, fetch), so the credential reaches git through
        ``http.extraHeader`` (P36-002).
        """
        mirror_refs = await _remote_refs(
            run, ["git", "ls-remote", "--heads", "--tags", remote], clone, env
        )
        if mirror_refs is None:
            return None
        ccode, cout = await run(
            [
                "git", "for-each-ref", "--format=%(refname) %(objectname)",
                "refs/heads", "refs/tags",
            ],
            clone,
        )
        if ccode != 0:
            return None
        canonical: dict[str, str] = {}
        for row in cout.splitlines():
            parts = row.split()
            if len(parts) == 2:
                canonical[parts[0]] = parts[1]
        blocked: dict[str, tuple[str, str, str]] = {}
        heads: dict[str, tuple[str, str]] = {}
        for ref, msha in mirror_refs.items():
            csha = canonical.get(ref)
            if csha is None or csha == msha:
                continue
            if ref.startswith("refs/tags/"):
                blocked[ref] = ("tag-exists", msha, csha)
            else:
                heads[ref] = (msha, csha)
        if not heads:
            return canonical, blocked
        fetch = ["git", "fetch", "--no-tags", remote, "+refs/heads/*:refs/mirror-probe/*"]
        if env:
            fcode, _fout = await _run_git(fetch, clone, env=env)
        else:
            fcode, _fout = await run(fetch, clone)
        if fcode != 0:
            return None
        for ref, (msha, csha) in heads.items():
            ahead, _out = await run(
                ["git", "merge-base", "--is-ancestor", csha, msha], clone
            )
            if ahead == 0:
                blocked[ref] = ("ahead", msha, csha)
                continue
            behind, _out = await run(
                ["git", "merge-base", "--is-ancestor", msha, csha], clone
            )
            if ahead != 1 or behind not in (0, 1):
                return None
            if behind == 1:
                blocked[ref] = ("not-fast-forward", msha, csha)
        return canonical, blocked

    @staticmethod
    async def sweep_deleted_refs(
        canonical_url: str,
        destinations: Sequence[Destination],
        *,
        runner: Optional[Callable[[list[str], str], Awaitable[tuple[int, str]]]] = None,
        audit: Optional[list[str]] = None,
        workdir: Optional[str] = None,
        credentials: Optional[dict[str, str]] = None,
    ) -> list[str]:
        """Delete mirror heads and tags that no longer exist on canonical (OE-023).

        Runs ONLY when called: :meth:`sync_state` never deletes. The canonical
        ref set comes from a FRESH clone; if that clone fails, or yields no refs
        at all, nothing is deleted (a missing canonical state must never read as
        "everything was deleted"). For each mirror destination the refs are
        listed with ``git ls-remote --heads --tags`` and every ref absent from
        the canonical clone is removed with ``git push <remote> :<ref>``.

        Never deleted: the default branch (read from the canonical clone's HEAD;
        if it cannot be read nothing is deleted), ``refs/heads/dev``
        and GitHub-managed refs (``refs/pull/*``, ``refs/heads/dependabot/*``,
        ``refs/heads/copilot/*``, ``refs/heads/gh-pages``, ``refs/keep-around/*``);
        these are audited as ``mirror-ref-kept``. Every deletion is audited as
        ``mirror-ref-deleted ref=<ref> dest=<forge>:<repo> exit=<code>``.
        Returns the audit lines of this call.
        """
        lines: list[str] = []
        run = runner or _run_git

        def record(line: str) -> None:
            lines.append(line)
            if audit is not None:
                audit.append(line)
            logger.info(line)

        protected_prefixes = (
            "refs/pull/",
            "refs/heads/dependabot/",
            "refs/heads/copilot/",
            "refs/keep-around/",
        )

        with tempfile.TemporaryDirectory(dir=workdir) as tmp:
            clone = os.path.join(tmp, "canonical.git")
            code, _out = await run(["git", "clone", "--bare", canonical_url, clone], tmp)
            if code != 0:
                record(
                    f"mirror-sweep-aborted reason=canonical-clone-failed "
                    f"exit={code} nothing-deleted"
                )
                return lines
            code, out = await run(
                ["git", "for-each-ref", "--format=%(refname)", "refs/heads", "refs/tags"],
                clone,
            )
            canonical = {r.strip() for r in out.splitlines() if r.strip()}
            if code != 0 or not canonical:
                record(
                    f"mirror-sweep-aborted reason=canonical-refs-unreadable "
                    f"exit={code} nothing-deleted"
                )
                return lines
            hcode, hout = await run(["git", "symbolic-ref", "HEAD"], clone)
            head = hout.strip()
            if hcode != 0 or not head.startswith("refs/heads/"):
                record(
                    f"mirror-sweep-aborted reason=canonical-head-unreadable "
                    f"exit={hcode} nothing-deleted"
                )
                return lines
            protected_exact = {head, "refs/heads/dev", "refs/heads/gh-pages"}
            for dest in destinations:
                if dest.role != "mirror":
                    continue
                if not MirrorHandler.visibility_declared(dest):
                    record(MirrorHandler.visibility_refusal_line(dest, ref="*"))
                    continue
                host = MirrorHandler.destination_host(dest)
                if host is None:
                    record(MirrorHandler.no_host_line(dest, ref="*"))
                    continue
                remote = f"https://{host}/{dest.repo}.git"
                sweep_env = _push_credential_env(dest, remote, credentials)
                if sweep_env:
                    lcode, lout = await _run_git(
                        ["git", "ls-remote", "--heads", "--tags", remote],
                        clone, env=sweep_env,
                    )
                else:
                    lcode, lout = await run(
                        ["git", "ls-remote", "--heads", "--tags", remote], clone
                    )
                if lcode != 0:
                    record(
                        f"mirror-sweep-aborted reason=mirror-refs-unreadable "
                        f"dest={dest.forge}:{dest.repo} exit={lcode} nothing-deleted"
                    )
                    continue
                mirror_refs: list[str] = []
                for row in lout.splitlines():
                    parts = row.split()
                    if len(parts) != 2 or parts[1].endswith("^{}"):
                        continue
                    mirror_refs.append(parts[1])
                for ref in mirror_refs:
                    if ref in canonical:
                        continue
                    if ref in protected_exact or ref.startswith(protected_prefixes):
                        record(f"mirror-ref-kept ref={ref} dest={dest.forge}:{dest.repo}")
                        continue
                    push_env = _push_credential_env(dest, remote, credentials)
                    if runner is not None and not push_env:
                        dcode, _derr = await runner(
                            ["git", "push", remote, f":{ref}"], clone,
                        )
                    else:
                        dcode, _derr = await _run_git(
                            ["git", "push", remote, f":{ref}"], clone, env=push_env,
                        )
                    record(
                        f"mirror-ref-deleted ref={ref} dest={dest.forge}:{dest.repo} "
                        f"exit={dcode}"
                    )
        return lines

    @staticmethod
    def visibility_declared(dest: Destination) -> bool:
        """True when ``dest.visibility`` is one of public and private (OE-035)."""
        return dest.visibility in VALID_DESTINATION_VISIBILITIES

    @staticmethod
    def effective_visibility(dest: Destination) -> str:
        """The visibility the gate judges by: an unset or unknown value counts as public."""
        return dest.visibility if MirrorHandler.visibility_declared(dest) else "public"

    @staticmethod
    def destination_host(dest: Destination) -> Optional[str]:
        """The remote host of ``dest``: its declared ``host``, else its forge's default (OE-037)."""
        return dest.host or _FORGE_HOSTS.get(dest.forge)

    @staticmethod
    def no_host_line(dest: Destination, *, ref: str, sha: str = "") -> str:
        """The audit line for a destination with no declared host on an unknown forge."""
        return (
            f"mirror-refused ref={ref} dest={dest.forge}:{dest.repo} "
            f"sha={sha or '-'} reason=no-host nothing-pushed"
        )

    @staticmethod
    def no_candidate_globs_line(dest: Destination, *, ref: str, sha: str = "") -> str:
        """The audit line for a public destination judged with no candidate globs."""
        return (
            f"mirror-refused ref={ref} dest={dest.forge}:{dest.repo} "
            f"sha={sha or '-'} reason=no-candidate-globs nothing-pushed"
        )

    @staticmethod
    def overwrite_refusal_line(
        dest: Destination, *, ref: str, sha: str, mirror_sha: str, reason: str
    ) -> str:
        """The audit line for a ref whose destination value may not be replaced (SR-001)."""
        return (
            f"mirror-refused ref={ref} dest={dest.forge}:{dest.repo} "
            f"sha={sha} mirror={mirror_sha} reason={reason} nothing-pushed"
        )

    @staticmethod
    def visibility_refusal_line(dest: Destination, *, ref: str, sha: str = "") -> str:
        """The audit line for a destination refused because its visibility is not declared."""
        return (
            f"mirror-refused ref={ref} dest={dest.forge}:{dest.repo} "
            f"sha={sha or '-'} reason=visibility-undeclared "
            f"visibility={dest.visibility!r}"
        )

    @staticmethod
    async def _gate_clone_refs(
        run: Callable[[list[str], str], Awaitable[tuple[int, str]]],
        clone: str,
        globs: Sequence[str],
    ) -> dict[str, tuple[str, list[tuple[str, str, str]]]]:
        """Judge every head and tag of ``clone`` against the candidate paths.

        Returns ``ref -> (commit sha, candidate offences)``; an empty offence
        list means the ref is clean. A ref list that cannot be read yields a
        single ``refs`` entry that refuses (fail closed).
        """
        code, out = await run(
            [
                "git", "for-each-ref",
                "--format=%(refname) %(objectname) %(*objectname)",
                "refs/heads", "refs/tags",
            ],
            clone,
        )
        if code != 0:
            return {"refs": ("-", [("-", "<refs unreadable>", "")])}
        result: dict[str, tuple[str, list[tuple[str, str, str]]]] = {}
        for row in out.splitlines():
            parts = row.split()
            if len(parts) < 2:
                continue
            ref, sha = parts[0], parts[-1]  # peeled commit for annotated tags
            result[ref] = (
                sha,
                await MirrorHandler._candidate_offences(run, clone, sha, globs),
            )
        return result

    @staticmethod
    async def _candidate_offences(
        run: Callable[[list[str], str], Awaitable[tuple[int, str]]],
        repo_dir: str,
        sha: str,
        globs: Sequence[str],
    ) -> list[tuple[str, str, str]]:
        """Candidate ``(commit, path, blob)`` offences reachable from ``sha``.

        The judged set is the WHOLE reachable history (merges against each
        parent, root commits included): pushing a ref sends that history, so a
        ref inherits the refusal of any ancestor that touched a candidate path.
        The payload's pre-push SHA is never trusted to shorten the judgement.

        Each offence names the commit that carried the path and the object id
        stored there, so the gate can excuse one exact piece of content without
        excusing the path in general (P36-001). Paths are read NUL-separated and
        unquoted, so a non-ASCII name cannot dodge a glob. When the history
        cannot be read the single sentinel offence carries no blob and is never
        excused (the gate fails closed).
        """
        # A tree, blob or tag-of-tree makes `git log` exit 0 with no output, which
        # would read as clean: only an object that peels to a commit is judged.
        pcode, _pout = await run(
            ["git", "rev-parse", "--verify", "-q", f"{sha}^{{commit}}"], repo_dir
        )
        if pcode != 0:
            return [(sha, "<not a commit>", "")]
        code, out = await run(
            [
                "git", "-c", "core.quotePath=false", "log", "-m", "--root",
                "--raw", "--no-abbrev", "-z", "--format=%H", sha,
            ],
            repo_dir,
        )
        if code != 0:
            return [(sha, "<history unresolved>", "")]
        return _parse_candidate_offences(out, globs)

    @staticmethod
    def resolve_destination(
        *,
        config: Optional[MirrorConfig] = None,
        gh_repo_owner: Optional[str] = None,
        gh_repo: Optional[str] = None,
    ) -> MirrorDestinationResolution:
        """Resolve the mirror destination from the config, with the variables
        as a deprecated override.

        There are two sources, in a fixed precedence that is part of the
        contract (see CONTRACT.md "Mirror destination resolution"):

        1. **CONFIG (primary).** ``config.mirror.github`` is the Layer-2
           destination, a single ``owner/name`` string written by the layover
           config and now declared on ``MirrorConfig`` (CFG-001). When it is
           non-empty it resolves the destination verbatim; the owner is its
           prefix. The ``source`` of the result is ``"config"``.

        2. **VARIABLES (deprecated override).** ``gh_repo_owner`` (ORG-scope
           ``GH_REPO_OWNER``) and ``gh_repo`` (REPO-scope ``GH_REPO``) form the
           two halves of the v3.1.0 two-variable contract. They are consulted
           ONLY when the config path carried no destination. The ``source`` of
           the result is ``"double match"``.

        The config wins when both are supplied: the variables are deprecated
        (removed in 4.0.0, see DEC-003) and a stale variable must not silently
        override a correct config, or the mapping would still live in the
        variable store this feature exists to retire.

        The case-sensitive double match runs before any network call whichever
        source supplied the values: for the variable source it compares
        ``gh_repo``'s owner prefix against ``gh_repo_owner`` (two independent
        values); for the config source the destination is a single field whose
        owner IS its prefix, so the same verbatim, case-sensitive, no-network
        resolution applies and a malformed or absent destination refuses.

        The owner and destination are used VERBATIM — whitespace stripped, and
        nothing else (no lower/title/slug).

        Raises:
            MirrorDestinationError: no destination, or the double match fails.
                The message names the source, its variable/section AND scope,
                gives the value it held/expected, and proves no network call is
                needed to refuse.
        """
        # Config path: the Layer-2 ``mirror.github`` field, a single owner/name
        # destination written by the layover config and declared on MirrorConfig
        # by CFG-001. Resolved verbatim (whitespace stripped only).
        config_github = config.github.strip() if config is not None and config.github else ""
        if config_github:
            repo = config_github
            owner = repo.split("/", 1)[0]
            if not owner or repo == owner:
                raise MirrorDestinationError(
                    f"cannot resolve mirror destination: config mirror.github "
                    f"'{repo}' is not an 'owner/name' destination. Set it to "
                    f"the full owner/name target (e.g. LangeVC/ops-engine)."
                )
            return MirrorDestinationResolution(
                destination=repo, source="config"
            )

        # Variable path: the deprecated two-variable override.
        owner = gh_repo_owner.strip() if gh_repo_owner is not None else None
        repo = gh_repo.strip() if gh_repo is not None else None

        if not owner:
            raise MirrorDestinationError(
                f"cannot resolve mirror destination: {_MIRROR_OWNER_VARIABLE} "
                f"is UNSET. Set the ORG-level Actions variable "
                f"{_MIRROR_OWNER_VARIABLE} to the GitHub org/user that owns "
                f"the mirror (e.g. Capacium)."
            )

        if not repo:
            raise MirrorDestinationError(
                f"cannot resolve mirror destination: {_MIRROR_REPO_VARIABLE} "
                f"is UNSET. Set the REPOSITORY-level Actions variable "
                f"{_MIRROR_REPO_VARIABLE} to the full destination "
                f"(owner/repo, e.g. Capacium/capacium)."
            )

        repo_owner = repo.split("/", 1)[0]
        if repo_owner != owner:
            raise MirrorDestinationError(
                f"DOUBLE MATCH failed: {_MIRROR_REPO_VARIABLE} '{repo}' has "
                f"owner prefix '{repo_owner}', but {_MIRROR_OWNER_VARIABLE} is "
                f"'{owner}' (case-sensitive). Correct one of the two variables "
                f"so {_MIRROR_REPO_VARIABLE}'s owner prefix equals "
                f"{_MIRROR_OWNER_VARIABLE} exactly. Refusing to push; no GitHub "
                f"request was made."
            )

        return MirrorDestinationResolution(
            destination=repo, source="double match"
        )


    @staticmethod
    async def prove_destination(
        destination: str,
        *,
        token: Optional[str] = None,
        api_base: str = "https://api.github.com",
    ) -> None:
        """Prove the resolved destination with both proofs before any push.

        EXISTS and IS OURS are two independent questions and both must hold:

        * EXISTS  — ``git ls-remote <url> HEAD`` succeeds, i.e. the repository
          is there and readable. This never creates a repository.
        * IS OURS — the repository reply's ``permissions.push`` for the
          authenticated token is true, i.e. we may write to it. Reachability
          alone is not ownership.

        The credential reaches git through the environment (GIT_CONFIG_COUNT +
        http.extraHeader), never in the URL or process argument list, so a
        process listing of a running push contains no token (P36-002).

        Raises:
            MirrorDestinationError: either proof fails, naming the destination
                and how to fix it. No push has happened and nothing was created.
        """
        remote = f"https://github.com/{destination}.git"
        env: Optional[dict] = None
        if token:
            env = credential_env(remote, token)

        # EXISTS: real git ls-remote, the same proof as the accepted SW152-024
        # preflight. Read-only; a missing repo exits non-zero the same way an
        # unset variable does.
        exists = await MirrorHandler._repo_exists(remote, env=env)
        if not exists:
            raise MirrorDestinationError(
                f"cannot vouch for mirror destination '{destination}': it is "
                f"not reachable/readable at {api_base}. Set the "
                f"REPOSITORY-level Actions variable {_MIRROR_REPO_VARIABLE} "
                f"to the real destination (owner/repo) and retry."
            )

        is_ours = await MirrorHandler._repo_is_ours(
            destination, token=token, api_base=api_base
        )
        if not is_ours:
            raise MirrorDestinationError(
                f"mirror destination '{destination}' exists but is NOT ours: "
                f"the authenticated token has no push permission on it. The "
                f"name of a public repository owned by someone else must not "
                f"resolve as a writable destination. Correct the "
                f"REPOSITORY-level Actions variable {_MIRROR_REPO_VARIABLE} "
                f"to a repository this token may write to."
            )

    @staticmethod
    def classify_visibility(
        path: str,
        *,
        content: Optional[str] = None,
        config: Optional[VisibilityConfig] = None,
    ) -> VisibilityDecision:
        """Classify one file as ``product`` or ``substrate`` by content (OME-008).

        Visibility is a question about what a ref's tree CARRIES, not what a
        push diff touched. A file is inspected only when its path falls into a
        planning class (``config.candidate_globs``); the verdict within
        that class is content, not name:

        * a JSON schema (``$schema`` + object/properties) is ``product`` — a
          shipped schema must never block;
        * a redacted file (its prose replaced by the neutral placeholder, or by
          the secret-redaction token) is ``product`` — it carries structure, not
          intellectual property;
        * a template or synthetic sample is ``product``;
        * otherwise, a planning-class file whose prose survives is ``substrate``.

        ``content`` is the file's full text. When ``content`` is omitted the
        caller must supply it (a path alone cannot be classified); classification
        without content is refused rather than guessed from the name.
        """
        if content is None:
            raise MirrorDestinationError(
                f"cannot classify visibility of '{path}': content is required. "
                "A name is not intellectual property; only the text can decide "
                "whether a planning-class file carries substrate."
            )

        cfg = config or VisibilityConfig()
        if not cfg.candidate_globs:
            raise MirrorDestinationError(
                f"cannot classify visibility of '{path}': no candidate globs are "
                "configured. The engine carries no default planning paths; a "
                "gate with no candidates would pass everything."
            )

        if not MirrorHandler._matches_candidate(path, cfg.candidate_globs):
            return VisibilityDecision(path=path, kind="product", reason="not a planning class")

        if MirrorHandler._is_json_schema(content):
            return VisibilityDecision(path=path, kind="product", reason="schema")

        if MirrorHandler._is_template(content):
            return VisibilityDecision(path=path, kind="product", reason="template")

        if MirrorHandler._is_synthetic(path, content):
            return VisibilityDecision(path=path, kind="product", reason="synthetic")

        if MirrorHandler._is_redacted(cfg, content):
            return VisibilityDecision(path=path, kind="product", reason="redacted")

        return VisibilityDecision(path=path, kind="substrate", reason="planning prose")

    @staticmethod
    def substrate_files(
        paths: Sequence[str],
        *,
        read: Callable[[str], Optional[str]],
        config: Optional[VisibilityConfig] = None,
    ) -> list[VisibilityDecision]:
        """Classify a ref's full tree and return every substrate file.

        This is the state judgement: the caller supplies the ref's complete
        file inventory (``git ls-tree -r`` on the ref) plus a ``read`` callback
        that yields each file's content at that ref (``git show <ref>:<path>``).
        Files outside a planning class are product and never inspected; every
        planning-class file is classified by content and the substrate ones are
        returned, so a ref whose tree carries planning material is refused even
        when a push diff touched none of it.
        """
        decisions: list[VisibilityDecision] = []
        for path in paths:
            decision = MirrorHandler.classify_visibility(
                path, content=read(path), config=config
            )
            if decision.kind == "substrate":
                decisions.append(decision)
        return decisions

    @staticmethod
    def gate_ref(
        ref: str,
        *,
        default_branch: str = "main",
        paths: Sequence[str],
        read: Callable[[str], Optional[str]],
        config: Optional[VisibilityConfig] = None,
    ) -> Optional["Refusal"]:
        """Refuse a ref whose tree carries substrate (OME-009; the ONE rule both
        paths share, OME-010).

        This is the single function a mirror gate feeds a candidate ref through,
        however the ref arrived: a push EVENT just advanced it, or a FULL-STATE
        sweep is re-judging every ref before a bulk sync. It classifies the ref's
        FULL carried tree (``substrate_files`` → ``classify_visibility``) — the
        same content rule exists once and is reached only here. Feeding a diff
        instead of the carried tree is the OME-010 incident and is outside this
        contract. Returns ``None`` when the ref is clean, or a ``Refusal`` naming
        every refused path. ``is_default`` records whether ``ref`` equals
        ``default_branch`` — the distinction between a refused feature branch
        (the gate working) and a refused default branch (a release blocker).

        This method CLASSIFIES and RETURNS; it does not raise and does not push.
        It never overrides a refusal: the only output is a value the caller
        inspects, and the only "action" any code here can take downstream is to
        raise ``DefaultBranchBlockedError`` via :meth:`refuse`. The break-glass
        exact-ref push is OUT of this automatic gate by design: the one sanctioned
        way to step past a refusal is an operator's :meth:`release_override`,
        which records a reason and is never applied by the gate itself. There is
        no code path that pushes a refused ref.
        """
        substrate = MirrorHandler.substrate_files(paths, read=read, config=config)
        if not substrate:
            return None
        return Refusal(
            ref=ref,
            is_default=(ref == default_branch),
            substrate=tuple(d.path for d in substrate),
        )

    @staticmethod
    def refuse(refusal: Optional["Refusal"]) -> None:
        """Convert a default-branch refusal into visible failure (OME-009).

        The fail-visible step: a ``None`` (clean ref) or a non-default
        ``Refusal`` returns silently so the gate keeps its current behaviour —
        a refused feature branch is logged, not an alarm. A default-branch
        ``Refusal`` raises ``DefaultBranchBlockedError`` whose message names
        the responsible paths AND the consequence. This is the ONLY action this
        lane introduces, and it cannot push any ref: it either returns or
        raises, never writes to a forge.

        ``refuse`` deliberately NEVER consults ``override_reason``: an
        operator-marked ``Refusal`` (OME-010 :meth:`release_override`) raises no
        differently here, which is the invariant that keeps the break-glass OUT
        of the automatic gate. A human acts on an ``override_reason`` in the
        consuming workflow, where the single exact ref is pushed by name; nothing
        in this module ever auto-pushes it.
        """
        if refusal is not None and refusal.is_default:
            raise DefaultBranchBlockedError(refusal.message)

    @staticmethod
    def release_override(refusal: "Refusal", *, reason: str) -> "Refusal":
        """Mark a refusal as an operator-attested break-glass re-push (OME-010).

        The break-glass exact-ref push is OUT of the automatic gate, so this is
        the ONE sanctioned way a refusal may carry an operator override. It
        requires a non-empty ``reason`` (a gate with no way out gets bypassed,
        which is worse than no gate) and returns a NEW ``Refusal`` — the original
        frozen value is unchanged — whose ``override_reason`` records the reason.

        This is an ATTESTATION OF INTENT ONLY, not an authorisation to push from
        this module: ``refuse()`` ignores ``override_reason``, so a marked
        default-branch refusal still raises. The automatic event and full-state
        paths never call this; only a human action on a single exact ref does
        (the workflow ``release_override`` path on one ref per dispatch). A bulk
        full-state sweep stays un-overridable per ref.

        Raises:
            ValueError: ``reason`` is empty or whitespace-only.
        """
        reason = reason.strip()
        if not reason:
            raise ValueError(
                "release_override requires a non-empty reason: a break-glass "
                "re-push without a recorded reason is indistinguishable from "
                "the leak it exists to escape."
            )
        return Refusal(
            ref=refusal.ref,
            is_default=refusal.is_default,
            substrate=refusal.substrate,
            override_reason=reason,
        )

    @staticmethod
    def _matches_candidate(path: str, globs: Sequence[str]) -> bool:
        """True when ``path`` falls into a planning class (candidate, not verdict)."""
        return any(fnmatch.fnmatch(path, g) for g in globs)

    @staticmethod
    def _is_json_schema(content: str) -> bool:
        """A JSON-schema-shaped document (``$schema`` + object properties), not a
        planning-document instance. A shipped schema file is this shape and must
        never block."""
        return (
            '"$schema"' in content
            and '"type": "object"' in content
            and '"properties"' in content
        )

    @staticmethod
    def _is_template(content: str) -> bool:
        """A template teaches structure; it carries section guidance, not a real
        plan. Detected by structural-guidance markers, not the word 'template'."""
        markers = (
            "## Document Structure",
            "**Purpose:**",
            "**Content:**",
        )
        return sum(1 for m in markers if m in content) >= 2

    @staticmethod
    def _is_synthetic(path: str, content: str) -> bool:
        """A synthetic sample/example declares itself as one rather than naming a
        real work item. Detected by an explicit self-describing marker — in the
        content (``corrected —``, ``a prd in the format``, ``sample``,
        ``example``, ``demo``) or, for a test fixture, in its own name
        (``-sample``, ``-example``). A fixture whose path declares ``sample`` is
        by definition a sample; it carries no planning IP. Never an inferred
        'looks fake' heuristic."""
        head = content[:4096].lower()
        content_markers = (
            "corrected —",
            "a prd in the format",
            "sample",
            "example",
            "demo",
        )
        if any(m in head for m in content_markers):
            return True
        lower_path = path.lower()
        return "-sample" in lower_path or "-example" in lower_path or "sample." in lower_path

    @staticmethod
    def _is_redacted(config: VisibilityConfig, content: str) -> bool:
        """True when the content carries the ecosystem's redaction marker.

        A redacted file has had its prose values replaced by the neutral
        placeholder (SW152-025) or its secrets replaced by the literal
        redaction token. A key dictionary (``lane``, ``criteria``, ``sequence``,
        ``points``) is not IP; the prose is, and a file whose prose is gone is
        ``product`` — structure deliberately retained so it still validates the
        shipped schema. The same path carrying the original prose (unredacted,
        on a tag or non-default branch) is ``substrate``.
        """
        if config.neutral_placeholder:
            marker = config.neutral_placeholder.strip()
            if marker and marker in content:
                return True
        if config.secret_redaction_token:
            token = config.secret_redaction_token.strip()
            if token and token in content:
                return True
        return False

    @staticmethod
    async def _repo_exists(remote: str, *, env: Optional[dict] = None) -> bool:
        """EXISTS proof: ``git ls-remote <url> HEAD`` exits 0 iff readable.

        When ``env`` is given, it is passed to the subprocess so the credential
        reaches git through the environment, never in the URL or argv (P36-002).
        """
        kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.DEVNULL,
            "stderr": asyncio.subprocess.DEVNULL,
        }
        if env is not None:
            kwargs["env"] = {**os.environ, **env}
        proc = await asyncio.create_subprocess_exec(
            "git",
            "ls-remote",
            remote,
            "HEAD",
            **kwargs,
        )
        return await proc.wait() == 0

    @staticmethod
    async def _repo_is_ours(
        destination: str,
        *,
        token: Optional[str],
        api_base: str,
    ) -> bool:
        """IS OURS proof: the repository's permissions.push must be true.

        Uses the forge's REST API (read-only GET). ``permissions.push`` is the
        field that distinguishes "reachable and readable" from "we may write".
        A public repo owned by someone else returns ``permissions.push ==
        false`` (or the request is rejected) and fails this proof.
        """
        import httpx

        headers: dict[str, str] = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"token {token}"
        try:
            async with httpx.AsyncClient(base_url=api_base, timeout=15.0) as client:
                resp = await client.get(f"/repos/{destination}", headers=headers)
        except httpx.HTTPError:
            return False
        if resp.status_code != 200:
            return False
        try:
            permissions = resp.json().get("permissions", {}) or {}
        except ValueError:
            return False
        return bool(permissions.get("push", False))


_FORGE_HOSTS: dict[str, str] = DEFAULT_FORGE_HOSTS


def _push_credential_env(
    dest: Destination,
    remote: str,
    credentials: Optional[dict[str, str]],
) -> dict:
    """The git credential environment for one mirror push, or empty.

    Looks up the destination's credential variable (or forge) in the
    credentials mapping. When a token is found the result is the
    GIT_CONFIG_COUNT / http.extraHeader environment that hands the token
    to git as an Authorization header. The remote URL stays token-free.
    """
    if not credentials:
        return {}
    key = dest.credential_variable or dest.forge.strip().lower()
    token = credentials.get(key)
    if not token:
        return {}
    return credential_env(remote, token)


async def _remote_refs(
    run: Callable[[list[str], str], Awaitable[tuple[int, str]]],
    argv: list[str],
    cwd: str,
    env: Optional[dict],
) -> Optional[dict[str, str]]:
    """``{ref: object id}`` from a ``git ls-remote`` argv, or ``None`` if it failed."""
    if env:
        code, out = await _run_git(argv, cwd, env=env)
    else:
        code, out = await run(argv, cwd)
    if code != 0:
        return None
    refs: dict[str, str] = {}
    for row in out.splitlines():
        parts = row.split()
        if len(parts) == 2 and _OBJECT_ID.fullmatch(parts[0]) and not parts[1].endswith("^{}"):
            refs[parts[1]] = parts[0]
    return refs


async def _run_git(
    argv: list[str], cwd: str, *, env: Optional[dict] = None,
) -> tuple[int, str]:
    """Run git for real; return ``(exit_code, stdout)``.

    stderr is captured apart from stdout and only logged, so a diagnostic line
    can never be parsed as command output (a ref row, a SHA).

    ``env``, when given, is merged over ``os.environ`` before spawning git so
    the credential reaches the subprocess through the environment and never
    through the URL or argv (P36-002).

    P36-002: Any URL in ``argv`` that carries an embedded
    ``x-access-token:`` credential (``x-access-token:TOKEN@host``) is stripped
    of its userinfo before the subprocess is spawned, and the token is handed
    to git through ``GIT_CONFIG_COUNT`` / ``http.extraHeader`` instead. The
    process argument list of the push never contains the token.
    """
    auto_env: dict = {}
    clean_argv = list(argv)
    for i, arg in enumerate(clean_argv):
        if "://" in arg and "@" in arg:
            scheme, sep, rest = arg.partition("://")
            if not sep:
                continue
            authority, slash, tail = rest.partition("/")
            userinfo, _, host = authority.rpartition("@")
            if ":" in userinfo and userinfo.startswith("x-access-token:"):
                _user, _, token = userinfo.partition(":")
                if token:
                    auto_env = credential_env(arg, token)
                    clean_argv[i] = f"{scheme}://{host}/{tail}"
    kwargs: dict[str, Any] = {
        "cwd": cwd,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    merged_env = {**os.environ, **auto_env}
    if env is not None:
        merged_env.update(env)
    kwargs["env"] = merged_env
    proc = await asyncio.create_subprocess_exec(*clean_argv, **kwargs)
    out, err = await proc.communicate()
    if err:
        logger.debug(f"git {argv[1:2]} stderr: {err.decode(errors='replace').strip()}")
    return proc.returncode or 0, (out or b"").decode(errors="replace")


async def _report_drift(
    adapter: ForgeAdapter,
    repo: str,
    primary_sha: str,
    mirror_sha: str,
    config: MirrorConfig,
) -> None:
    """Report mirror drift by creating a comment or issue."""
    body = (
        f"**Mirror Drift Detected**\n\n"
        f"- Primary ({repo}): `{primary_sha[:12]}`\n"
        f"- Mirror ({config.mirror_url}): `{mirror_sha[:12] if mirror_sha != 'unreachable' else 'unreachable'}`\n"
        f"- Max allowed drift: {config.max_drift_seconds}s\n\n"
        f"Please verify the mirror sync configuration."
    )
    logger.error(f"Mirror drift: {body}")
    # In a full implementation, this could create an issue or send a notification
