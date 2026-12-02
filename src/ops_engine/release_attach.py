"""REA-015: one entry point for repository workflows — attach and verify.

A repository workflow builds its declared files and then runs one command:

    ops-engine-release-attach --repo org/name --tag v1.2.3 \
        --artifacts dist --repo-dir . --notes-file NOTES.md

For every declared release destination it finds or creates the release,
converges it to the intended state (REA-012), attaches the files (REA-013) and
verifies the declared asset set by reading the release back (REA-014). The
command resolves each destination from the same config the engine uses, and
each destination supplies its own credential: the runner populates only the
variables it holds, and a destination whose variable is absent fails by name.
A GitHub runner therefore needs no Forgejo credential.

``--destination FORGE:REPO`` (repeatable) narrows a run to the named declared
destinations, in the form the report's ``destination`` field uses
(``forge:owner/name``). Only the selected destinations are resolved,
credentialed, published to and verified; a selector that names no declared
destination is a usage error that exits ``2``. Without the option every
declared destination is used. On a GitHub runner, pass
``secrets.GITHUB_TOKEN`` as ``GH_MIRROR_TOKEN``, grant ``contents: write`` on
the job and select ``--destination github:org/name``; no Forgejo credential is
set. A workflow step showing that is::

    permissions:
      contents: write
    jobs:
      attach:
        runs-on: ubuntu-latest
        steps:
          - name: Attach release assets
            env:
              GH_MIRROR_TOKEN: ${{ secrets.GITHUB_TOKEN }}
            run: |
              ops-engine-release-attach --repo org/name --tag "$GITHUB_REF_NAME" \\
                --artifacts dist --repo-dir . \\
                --destination github:org/name

``--config`` is optional. A repository that declares its destinations, release
block and ``release.assets`` in its own ``.ops.yaml`` needs no Layer-2 file:
without ``--config`` the command reads exactly that Layer-3 declaration from
``--repo-dir`` and nothing is invented. A missing ``.ops.yaml``, or one that
declares no destination, is a usage error naming the file. With ``--config``
the command reads the Layer-2 file first, then the Layer-3 ``.ops.yaml`` over
it, exactly as before.

The command is a thin wire around :meth:`ReleaseHandler.publish_release`, not
a second publication path: it loads the layers the engine loads, passes
``repo_dir`` and ``audit`` so the declared-asset verification fires, and turns
the returned :class:`PublicationReport` into the machine-readable report
(schema v1) documented in CONTRACT.md.

Exit codes (CONTRACT.md, "Release attach CLI"):

* ``0`` every destination is done: published, converged, already equal or
  verified.
* ``1`` at least one destination failed by name; the report's ``failure``
  strings name the file and the destination.
* ``2`` the command could not resolve what to publish (a bad config, a
  missing artifact directory, an unknown forge, or a ``--destination`` that
  names no declared destination): a named usage error, printed as the same
  report shape with ``ok: false``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

import yaml

from ops_engine.adapters.base import ForgeAdapter
from ops_engine.adapters.factory import Credential
from ops_engine.config_loader import (
    Destination,
    OpsEngineConfig,
    RepoConfig,
    load_config_file,
    load_ops_yaml,
)
from ops_engine.modules.mirror import resolve_destinations
from ops_engine.modules.release import (
    DEFAULT_NAME_TEMPLATE,
    PublicationReport,
    ReleaseHandler,
)

SCHEMA = "ops-engine-release-attach-report/v1"

# Exit codes, documented in CONTRACT.md.
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2


class AttachUsageError(ValueError):
    """The command cannot resolve what to publish; the message names the input."""


@dataclass
class AttachRequest:
    """What one attach run is asked to do, resolved from the command line."""

    config: OpsEngineConfig
    repo: str
    tag_name: str
    artifact_dir: Path
    # The directory whose ``.ops.yaml`` the engine merges. A ``--destination``
    # run points this at the temporary directory holding the narrowed file, so
    # the engine resolves exactly the selected destinations and nothing else;
    # without the option it is the repository root ``--repo-dir`` names.
    repo_dir: Path
    name_template: str
    notes: str
    release_body: Optional[str]
    # None means "not supplied": the engine then falls back to the repository's
    # declared tracker_prefixes (REA-018). An empty list would instead say
    # "supplied, and it names nothing".
    ticket_prefixes: Optional[list[str]]
    credentials: dict[str, Credential]
    # The Forgejo instance address, read from FORGEJO_BASE_URL (the variable the
    # release workflows export). Empty means "not supplied": a Forgejo
    # destination then has no host to call, which the run reports by name. This
    # is the API address only; it is never used to derive the CHANGELOG link.
    base_url: str = ""
    # The CHANGELOG link the engine composes into the body. Derived by the CLI
    # from the repository's declared ``forge_hosts`` (``--changelog-url``
    # overrides), so an attach run composes the same body a layover did. Empty
    # composes no link, as 3.7.1 did.
    changelog_url: str = ""
    # The narrowed ``.ops.yaml`` directory this run must use, or None when no
    # ``--destination`` narrowed the run (then ``repo_dir`` is used unchanged).
    # A selected run needs a Layer-3 file that declares only the selected
    # destinations, so the engine resolves nothing else; the object is held so
    # the directory outlives the request until the run finishes.
    layer3_temp: Optional[tempfile.TemporaryDirectory] = field(
        default=None, repr=False, compare=False
    )
    # True when ``--destination`` narrowed the run to a subset of the declared
    # destinations. The engine then asks each selected destination only for the
    # manifest pieces the manifest assigns to it (RA-005); a full run is judged
    # exactly as before, so a fixture keeps the verdicts it had before the
    # narrowing existed.
    selected_only: bool = False

    def cleanup(self) -> None:
        """Remove the temporary narrowed directory, if one was made."""
        if self.layer3_temp is not None:
            self.layer3_temp.cleanup()
            self.layer3_temp = None


def request_from_args(
    args: argparse.Namespace, environment: Optional[dict[str, str]] = None
) -> AttachRequest:
    """Resolve the command line into a request, refusing a named input error.

    The credentials come from the environment variables each destination
    declares (``credential_variable``); the runner populates only the ones it
    holds, so a destination whose variable is absent fails by name. A variable
    that names a secret is read by that name; ``environment`` is the runner's
    environment (``os.environ`` by default).

    Without ``--config`` the command builds the minimal Layer-2 stand-in the
    engine needs — one repository entry named by ``--repo`` — and lets the
    Layer-3 ``.ops.yaml`` in ``--repo-dir`` supply the destinations, the release
    block and ``release.assets``. The file must exist and declare at least one
    destination; either absence is a usage error naming the file. Nothing is
    invented, so the same argv that works with ``--config`` works without it.

    Raises:
        AttachUsageError: the config file cannot be read or parsed, the
            artifact directory is not a directory, or no ``--config`` was
            passed and ``--repo-dir`` declares no destination (a missing or
            empty ``.ops.yaml``).
    """
    env = os.environ if environment is None else environment
    repo_dir = Path(args.repo_dir or ".")
    if args.config:
        try:
            config = load_config_file(args.config)
        except Exception as exc:  # noqa: BLE001 (a usage error, reported by name)
            raise AttachUsageError(f"cannot load config {args.config}: {exc}") from exc
    else:
        config = _config_from_ops_yaml(args.repo, repo_dir)

    selectors = list(getattr(args, "destination", None) or [])
    layer3_temp: Optional[tempfile.TemporaryDirectory] = None
    request_repo_dir = repo_dir
    if selectors:
        # Only the selected destinations are resolved, credentialed, published
        # to and verified. The engine re-reads the Layer-3 file from the
        # directory it is given, so selection is expressed by handing it a
        # narrowed ``.ops.yaml`` that declares exactly these destinations; the
        # unchecked destinations are then never resolved and no adapter is
        # built for them.
        try:
            declared = resolve_destinations(
                config, args.repo, repo_dir=str(repo_dir)
            )
        except Exception as exc:  # noqa: BLE001 (a usage error, reported by name)
            raise AttachUsageError(str(exc)) from exc
        selected = _select_destinations(selectors, declared)
        variables = [destination.credential_variable for destination in selected]
        layer3_temp, request_repo_dir = _narrow_layer3(repo_dir, selected)
    elif args.config:
        # The destinations already resolved from the config say which variables
        # supply their credentials; the command reads exactly those.
        variables = [
            destination.credential_variable
            for destination in _all_destinations(config)
        ]
    else:
        # Without a Layer-2 file the destinations are the Layer-3 declaration
        # itself; read the same resolved list the engine will publish to.
        variables = [
            destination.credential_variable
            for destination in resolve_destinations(
                config, args.repo, repo_dir=str(repo_dir)
            )
        ]

    artifact_dir = Path(args.artifacts)
    if not artifact_dir.is_dir():
        if layer3_temp is not None:
            layer3_temp.cleanup()
        raise AttachUsageError(
            f"artifact directory {artifact_dir} does not exist or is not a directory"
        )

    credentials: dict[str, Credential] = {}
    for variable in variables:
        if not variable or variable in credentials:
            continue
        token = env.get(variable, "")
        if token:
            credentials[variable] = Credential(token=token)

    notes = ""
    release_body = None
    try:
        if args.notes_file:
            notes = Path(args.notes_file).read_text(encoding="utf-8")
        if args.body_file:
            release_body = Path(args.body_file).read_text(encoding="utf-8")
    except OSError as exc:
        if layer3_temp is not None:
            layer3_temp.cleanup()
        raise AttachUsageError(f"cannot read a text input: {exc}") from exc

    try:
        name_template = _resolve_name_template(args, config, repo_dir)
        changelog_url = _resolve_changelog_url(args, config, env, repo_dir)
    except AttachUsageError:
        if layer3_temp is not None:
            layer3_temp.cleanup()
        raise

    return AttachRequest(
        config=config,
        repo=args.repo,
        tag_name=args.tag,
        artifact_dir=artifact_dir,
        repo_dir=request_repo_dir,
        name_template=name_template,
        notes=notes,
        release_body=release_body,
        ticket_prefixes=list(args.ticket_prefix) if args.ticket_prefix else None,
        credentials=credentials,
        base_url=(env.get("FORGEJO_BASE_URL") or "").strip(),
        changelog_url=changelog_url,
        layer3_temp=layer3_temp,
        selected_only=bool(selectors),
    )


def _select_destinations(
    selectors: Iterable[str], declared: Iterable[Destination]
) -> list[Destination]:
    """The declared destinations named by ``--destination`` selectors.

    A selector is the ``forge:repo`` label the report uses, matched verbatim
    against the declared destinations. A selector that names no declared
    destination is a usage error: it names the selector and every declared
    label, so a typo is corrected against the config rather than silently
    publishing nothing.

    Raises:
        AttachUsageError: a selector matches no declared destination.
    """
    declared = list(declared)
    labels = [f"{destination.forge}:{destination.repo}" for destination in declared]
    by_label = dict(zip(labels, declared))
    selected: list[Destination] = []
    unknown: list[str] = []
    for selector in selectors:
        destination = by_label.get(selector)
        if destination is None:
            unknown.append(selector)
        elif destination not in selected:
            selected.append(destination)
    if unknown:
        declared_text = ", ".join(labels) if labels else "(none)"
        raise AttachUsageError(
            f"no declared destination matches --destination "
            f"{', '.join(unknown)}; declared destinations are: {declared_text}"
        )
    return selected


def _destination_entry(destination: Destination) -> dict:
    """A destination as the mapping the narrowing ``.ops.yaml`` carries."""
    return destination.model_dump()


def _narrow_layer3(
    repo_dir: Path, selected: list[Destination]
) -> tuple[tempfile.TemporaryDirectory, Path]:
    """A temporary directory whose ``.ops.yaml`` declares only ``selected``.

    The engine re-reads Layer 3 from the directory it is given, so handing it
    this directory makes it resolve exactly the selected destinations while the
    remaining Layer-3 fields (release block, ``release.assets``, ``forge_hosts``,
    tracker prefixes, install block) survive from the original file. The
    deprecated ``mirror`` aliases are cleared so a Layer-2 alias cannot add an
    unselected destination back. Returns the temporary directory (kept alive by
    the caller) and the directory to use as the run's ``repo_dir``.
    """
    raw: dict = {}
    source = repo_dir / ".ops.yaml"
    if source.is_file():
        try:
            loaded = yaml.safe_load(source.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:  # noqa: BLE001
            raise AttachUsageError(f"cannot read {source}: {exc}") from exc
        if isinstance(loaded, dict):
            raw = dict(loaded)
        elif loaded is not None:
            raise AttachUsageError(
                f"{source} is not a mapping; cannot select a destination from it"
            )
    raw["destinations"] = [_destination_entry(destination) for destination in selected]
    raw["mirror"] = {}
    temp = tempfile.TemporaryDirectory(prefix="ops-engine-attach-")
    (Path(temp.name) / ".ops.yaml").write_text(
        yaml.safe_dump(raw, sort_keys=False), encoding="utf-8"
    )
    return temp, Path(temp.name)


def _resolve_name_template(
    args: argparse.Namespace, config: OpsEngineConfig, repo_dir: Path
) -> str:
    """The release title template, in the order the layover resolves it (OE-101).

    Precedence (D2): ``--name-template``, then the ``.ops.yaml``
    ``release.name_template``, then the layer the layover config declares
    (Layer 2 ``release.name_template``), then :data:`DEFAULT_NAME_TEMPLATE`.
    This is exactly ``_release_tag``'s order (``release.py``): it reads
    ``context.name_template``, then the Layer-3 release block, then the
    ``ReleaseConfig`` it was called with, then the default.

    The three are read SEPARATELY, never merged: ``merge_layer3`` replaces a
    top-level field the Layer-3 file sets, so a ``release:`` block in the
    ``.ops.yaml`` that omits ``name_template`` would replace the whole Layer-2
    release block and drop its template. The layover reads the two blocks side
    by side for the title, and so does this command.

    A declaration that cannot be read is a named usage error, never a silent
    default: an ignored broken ``.ops.yaml`` would leave the author believing
    the declared template is in force.
    """
    if args.name_template:
        return args.name_template
    org, _, name = args.repo.partition("/")
    try:
        layer2 = config.get_repo_config(org, name)
        layer3 = load_ops_yaml(repo_dir)
    except Exception as exc:  # noqa: BLE001 (a usage error, reported by name)
        raise AttachUsageError(f"{type(exc).__name__}: {exc}") from exc
    layer3_release = layer3.release if layer3 is not None else None
    layer2_release = layer2.release
    declared = (
        (layer3_release.name_template if layer3_release is not None else None)
        or (layer2_release.name_template if layer2_release is not None else None)
    )
    return declared or DEFAULT_NAME_TEMPLATE


def _resolve_changelog_url(
    args: argparse.Namespace,
    config: OpsEngineConfig,
    env: dict[str, str],
    repo_dir: Path,
) -> str:
    """The CHANGELOG link the CLI passes to the engine, or "" for none.

    The layover derives the link from its declared canonical host (the same
    ``<host>/<repo>/src/tag/<tag>/<path>`` shape ``_release_tag`` builds). The
    attach CLI derives the same link from the repository's declared
    ``forge_hosts[0]`` — the organisation's public forge, which the release
    gate already reads from ``.ops.yaml``. It is deliberately NOT derived from
    ``FORGEJO_BASE_URL``: on a runner that variable is the internal container
    address (``http://forgejo:3000``), never the organisation's forge, so a
    link built from it would embed an address the world cannot reach and the
    body would not match the layover's.

    Precedence: ``--body-file`` (published verbatim, so no link is composed),
    then ``--changelog-url``, then ``forge_hosts[0]``, then no link. ``env`` is
    accepted for the signature the caller uses but never read for the link.
    """
    if getattr(args, "body_file", ""):
        # A supplied body is published verbatim and the engine never composes
        # one, so no link is needed and the config is not read for one.
        return ""
    if getattr(args, "changelog_url", ""):
        return args.changelog_url
    if not args.tag:
        return ""
    try:
        host, changelog_path = _declared_forge_host_and_changelog(
            config, args.repo, repo_dir
        )
    except Exception as exc:  # noqa: BLE001 (a usage error, reported by name)
        # Deriving the link reads the same config the run will. A bad config is
        # the documented exit-2 usage error named by its type, exactly as the
        # run itself would report it — never a traceback out of the command.
        raise AttachUsageError(f"{type(exc).__name__}: {exc}") from exc
    if not host:
        return ""
    link_path = (changelog_path or "CHANGELOG.md").strip("/")
    return f"https://{host}/{args.repo}/src/tag/{args.tag}/{link_path}"


def _declared_forge_host_and_changelog(
    config: OpsEngineConfig, repo: str, repo_dir: Path
) -> tuple[str, str]:
    """The declared forge host and CHANGELOG path, Layer 2 merged with ``.ops.yaml``.

    The link the CLI passes names the same host and file the layover's own
    composition would: ``forge_hosts[0]`` (the organisation's canonical forge)
    and the declared CHANGELOG path from the same merge. An absent or empty
    ``forge_hosts`` yields ``""`` for the host, and the engine then composes no
    link, exactly as 3.7.1 did.
    """
    org, _, name = repo.partition("/")
    layer2 = config.get_repo_config(org, name)
    layer3 = load_ops_yaml(repo_dir)
    if layer3 is not None:
        layer2 = layer2.merge_layer3(layer3)
    host = layer2.forge_hosts[0].strip() if layer2.forge_hosts else ""
    release_config = layer2.release
    changelog_path = (
        release_config.changelog_path if release_config is not None else "CHANGELOG.md"
    )
    return host, changelog_path


def _all_destinations(config: OpsEngineConfig) -> Iterable:
    """Yield every declared destination across the config's orgs.

    The command needs the credential variable names before it knows which
    repository it serves; reading them all is a lookup, not a publication.
    """
    for org in config.orgs.values():
        for repo in org.repositories.values():
            yield from repo.destinations


def _config_from_ops_yaml(repo: str, repo_dir: Path) -> OpsEngineConfig:
    """The minimal config a run without ``--config`` needs.

    The Layer-2 object holds one repository entry named by ``--repo`` and
    nothing else: the Layer-3 ``.ops.yaml`` supplies the destinations, the
    release block and everything the engine reads through ``repo_dir``. The
    engine's ``get_repo_config`` needs the org to exist, so the org key is the
    one ``--repo`` names. Reading the file here (rather than letting the engine
    find it) is what makes a missing file, or one with no destination, a named
    usage error instead of a silent empty publication.

    Raises:
        AttachUsageError: ``repo`` is not ``org/name``; the ``.ops.yaml`` is
            absent, malformed, or declares no destination.
    """
    org, _, name = repo.partition("/")
    if not org or not name:
        raise AttachUsageError(
            f"repository selector {repo!r} is not an org/name form"
        )
    path = repo_dir / ".ops.yaml"
    if not path.is_file():
        raise AttachUsageError(
            f"no --config was passed and {path} does not exist; a run without "
            "a Layer-2 config needs the repository's .ops.yaml to declare its "
            "destinations"
        )
    config = OpsEngineConfig.load(
        {"orgs": {org: {"repositories": {name: RepoConfig()}}}}
    )
    try:
        # The resolved list is what the engine publishes to, so the check and
        # the credential lookup below judge the same destinations.
        destinations = resolve_destinations(config, repo, repo_dir=str(repo_dir))
    except Exception as exc:  # noqa: BLE001 (a usage error, reported by name)
        raise AttachUsageError(str(exc)) from exc
    if not destinations:
        raise AttachUsageError(
            f"{path} declares no destination; a run without a Layer-2 config "
            "needs the repository's .ops.yaml to declare at least one"
        )
    return config


async def run_attach(
    config: OpsEngineConfig,
    repo: str,
    tag_name: str,
    artifact_dir: str | Path,
    *,
    adapters: Optional[list[ForgeAdapter]] = None,
    repo_dir: str | Path,
    name_template: str = DEFAULT_NAME_TEMPLATE,
    notes: str = "",
    release_body: Optional[str] = None,
    ticket_prefixes: Optional[Iterable[str]] = None,
    credentials: Optional[dict[str, Credential]] = None,
    audit: Optional[list[str]] = None,
    skip_existing: bool = True,
    asset_downloader: object = None,
    free_space_reader: object = None,
    base_url: str = "",
    changelog_url: str = "",
    selected_only: bool = False,
) -> PublicationReport:
    """Run one attach and return the engine's publication report.

    ``repo_dir`` and ``audit`` are always passed: ``repo_dir`` lets the engine
    merge the Layer-3 ``.ops.yaml`` (so the declared assets are read and
    verified), and ``audit`` receives one line per destination. ``adapters`` is
    the test injection point of :meth:`ReleaseHandler.publish_release` and
    never changes the destination resolution. ``asset_downloader`` and
    ``free_space_reader`` are the REA-017 injection points; ``None`` lets the
    engine build the shipped HTTP collaborators. ``changelog_url`` is the link
    the engine composes into the body when the caller supplied no body file.
    ``selected_only`` says ``--destination`` narrowed the run, so each selected
    destination is judged only for the manifest pieces it is assigned (RA-005).
    """
    report = await ReleaseHandler.publish_release(
        config,
        repo,
        tag_name,
        notes,
        artifact_dir,
        name_template=name_template,
        adapters=adapters,
        repo_dir=repo_dir,
        skip_existing=skip_existing,
        audit=audit,
        credentials=credentials,
        release_body=release_body,
        ticket_prefixes=ticket_prefixes,
        asset_downloader=asset_downloader,
        free_space_reader=free_space_reader,
        base_url=base_url,
        changelog_url=changelog_url,
        selected_only=selected_only,
    )
    _name_body_mismatch_remedies(
        report, changelog_url=changelog_url, release_body=release_body,
    )
    return report


def _name_body_mismatch_remedies(
    report: PublicationReport,
    *,
    changelog_url: str,
    release_body: Optional[str],
) -> None:
    """Name the remedy when a body mismatch could not be decided (RB-004).

    When no body was composed — no ``forge_hosts`` in ``.ops.yaml``, no
    ``--changelog-url`` and no ``--body-file`` — the CLI had nothing to
    compare an existing release's body against, so the engine reports
    ``notes differ`` without saying why or what would settle it. This appends
    the two inputs that make the same body: a declared ``forge_hosts`` in
    ``.ops.yaml`` (from which the CHANGELOG link is derived) or
    ``--changelog-url`` (which overrides the derivation). With a URL
    available or a supplied body, a genuine difference stands on its own and
    no remedy is added; the engine still refuses and never writes.
    """
    if changelog_url or release_body is not None:
        return
    remedy = (
        "the CLI composed no body to compare because no CHANGELOG link was "
        "available: declare forge_hosts in .ops.yaml or pass --changelog-url "
        "so the layover's composed body is reproduced"
    )
    for label, detail in report.failure_details.items():
        if "notes differ" in detail:
            report.failure_details[label] = f"{detail} ({remedy})"


def _outcome(report: PublicationReport, label: str) -> str:
    """The single outcome of a destination, in precedence order."""
    if label in report.failed:
        return "failed"
    if label in report.published:
        return "published"
    if label in report.supplemented:
        return "converged"
    if label in report.skipped:
        return "skipped"
    if label in report.up_to_date:
        return "up-to-date"
    if label in report.rc_skipped:
        return "rc-skipped"
    return "verified" if label in report.verified else "unknown"


def _labels(report: PublicationReport) -> list[str]:
    """Every destination the run touched, in the order it first appears.

    ``pulled``, ``free_space`` and ``pending`` are read after the outcome
    buckets because a reading is recorded even when nothing else about the
    destination changed (REA-017): a destination that only carries evidence
    still belongs in the report.
    """
    seen: list[str] = []
    for bucket in (
        report.published,
        report.supplemented,
        report.skipped,
        report.up_to_date,
        report.rc_skipped,
        report.failed,
        list(report.verified),
        list(report.pulled),
        list(report.pending),
        list(report.free_space),
    ):
        for label in bucket:
            if label not in seen:
                seen.append(label)
    return seen


def _pulled_names(entries: Iterable[str]) -> list[str]:
    """The file names out of the engine's ``<name> sha256:<hex>`` entries.

    The report names the files, not their digests: the digest is the same one
    the verified list already carries, and a consumer that wants to compare
    pins it there.
    """
    return [entry.split(" ", 1)[0] for entry in entries]


def _pending_entries(entries: Iterable[str]) -> list[dict]:
    """Parse the engine's ``<name> producer=<forge> since=<iso>`` text.

    A piece still on its way is reported as the structured fact it is —
    which file, from which forge, since when — so a consumer does not have to
    parse a sentence to see that the publish is not yet complete.
    """
    parsed = []
    for entry in entries:
        parts = entry.split(" ")
        name, producer, since = parts[0], "", ""
        for part in parts[1:]:
            if part.startswith("producer="):
                producer = part.split("=", 1)[1]
            elif part.startswith("since="):
                since = part.split("=", 1)[1]
        parsed.append({"name": name, "producer": producer, "since": since})
    return parsed


def _free_space(reading: Optional[str]):
    """The free-space reading as the report shows it: a byte count or a reason.

    A ``free_bytes=<n>`` reading becomes the integer; anything else is the
    engine's ``unavailable: <reason>`` string, passed through verbatim. It is
    never ``null``: a missing reading is evidence about the host, not a hole.
    """
    if reading is None:
        return "unavailable: no reading recorded"
    if reading.startswith("free_bytes="):
        try:
            return int(reading.split("=", 1)[1])
        except ValueError:
            return reading
    return reading


def render_report(report: PublicationReport) -> dict:
    """Serialize a publication report to the machine-readable schema v1.

    One entry per destination, in the engine's order: the destination label,
    its single outcome, the verified ``<name> sha256:<hex>`` list (empty when
    nothing was declared) and the failure detail naming the file and the
    destination (``None`` on success). REA-017 adds, per destination, the
    pulled file names, the host free-space reading (an integer, or an explicit
    ``unavailable: <reason>`` string — never null) and the still-pending
    pieces with their producer and since. ``exit_code`` is the code the
    command returns, so a consumer reads the outcome from the report alone.
    """
    destinations = []
    for label in _labels(report):
        detail = report.failure_details.get(label)
        # The failure names both the destination and what differs, so a
        # consumer that reads only the string still knows where it failed.
        failure = f"{label}: {detail}" if detail else None
        destinations.append(
            {
                "destination": label,
                "outcome": _outcome(report, label),
                "verified": list(report.verified.get(label, [])),
                "failure": failure,
                "pulled": _pulled_names(report.pulled.get(label, [])),
                "free_space": _free_space(report.free_space.get(label)),
                "pending": _pending_entries(report.pending.get(label, [])),
            }
        )
    failed = bool(report.failed)
    return {
        "schema": SCHEMA,
        "repo": report.repo,
        "tag_name": report.tag_name,
        "ok": not failed,
        "exit_code": EXIT_FAILED if failed else EXIT_OK,
        "destinations": destinations,
    }


def usage_report(message: str) -> dict:
    """The report shape for a run that could not start, with no destinations."""
    return {
        "schema": SCHEMA,
        "repo": "",
        "tag_name": "",
        "ok": False,
        "exit_code": EXIT_USAGE,
        "error": message,
        "destinations": [],
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ops-engine-release-attach",
        description=(
            "Find or create a release, converge it, attach the built files "
            "and verify the declared asset set on every destination."
        ),
    )
    parser.add_argument(
        "--config",
        default="",
        help=(
            "the Layer-2 org config file; omit it when --repo-dir's .ops.yaml "
            "declares the destinations and the release block"
        ),
    )
    parser.add_argument("--repo", required=True, help="the repository selector, org/name")
    parser.add_argument("--tag", required=True, help="the tag being released")
    parser.add_argument(
        "--artifacts", required=True, help="the directory of built files to attach"
    )
    parser.add_argument(
        "--repo-dir",
        default=".",
        help="the repository root holding .ops.yaml (default: the current directory)",
    )
    parser.add_argument("--name-template", default="", help="the release name template")
    parser.add_argument(
        "--notes-file", default="", help="a file holding the tag's release notes"
    )
    parser.add_argument(
        "--body-file", default="", help="a file holding the composed release body"
    )
    parser.add_argument(
        "--changelog-url",
        default="",
        help=(
            "the CHANGELOG link the composed body carries; absent it is derived "
            "from forge_hosts in .ops.yaml, and absent both no link is composed"
        ),
    )
    parser.add_argument(
        "--ticket-prefix",
        action="append",
        default=None,
        help=(
            "an external tracker prefix the body must not name (repeatable); "
            "absent, the repository's declared tracker_prefixes arm the gate"
        ),
    )
    parser.add_argument(
        "--destination",
        action="append",
        default=None,
        metavar="FORGE:REPO",
        help=(
            "publish to only this declared destination (repeatable); only the "
            "selected destinations are resolved, credentialed, published to "
            "and verified. A selector that matches no declared destination is "
            "a usage error (exit 2). Absent, every declared destination is used"
        ),
    )
    return parser


def main(
    argv: Optional[list[str]] = None,
    *,
    adapters: Optional[list[ForgeAdapter]] = None,
    asset_downloader: object = None,
    free_space_reader: object = None,
) -> int:
    """Run the command, print the JSON report and return the exit code.

    ``argv`` is the command line (``sys.argv[1:]`` by default); ``adapters``,
    ``asset_downloader`` and ``free_space_reader`` are the test injection
    points passed through to :func:`run_attach`. They do not change what the
    command resolves or publishes.
    """
    args = _parser().parse_args(argv)
    try:
        request = request_from_args(args)
    except AttachUsageError as exc:
        print(json.dumps(usage_report(str(exc)), indent=2))
        return EXIT_USAGE

    audit: list[str] = []
    try:
        report = asyncio.run(
            run_attach(
                request.config,
                request.repo,
                request.tag_name,
                request.artifact_dir,
                adapters=adapters,
                repo_dir=request.repo_dir,
                name_template=request.name_template,
                notes=request.notes,
                release_body=request.release_body,
                ticket_prefixes=request.ticket_prefixes,
                credentials=request.credentials,
                audit=audit,
                asset_downloader=asset_downloader,
                free_space_reader=free_space_reader,
                base_url=request.base_url,
                changelog_url=request.changelog_url,
                selected_only=request.selected_only,
            )
        )
    except Exception as exc:  # noqa: BLE001 (a named failure, never a traceback)
        print(json.dumps(usage_report(f"{type(exc).__name__}: {exc}"), indent=2))
        return EXIT_USAGE
    finally:
        request.cleanup()

    payload = render_report(report)
    print(json.dumps(payload, indent=2))
    return payload["exit_code"]


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
