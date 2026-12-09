"""Config models — Pydantic schemas for ops-engine configuration.

v2: Added ReleaseConfig, MergeConfig, MirrorConfig, NotificationConfig.
v2.1: Added MigrationSourceConfig and MigrationTargetConfig (CORE-007).
v3.2: Added Destination (DST-001) — the forge becomes a value, not a key name.
"""

import hashlib
import re
import warnings
from pathlib import Path
from typing import Any, Literal, Optional

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)


_DESTINATION_REMOVAL_VERSION = "4.0.0"

# OE-035: the only visibilities a destination may declare. Anything else
# (including unset) is refused at configuration load and by the mirror gate,
# and counts as public wherever it is reached anyway.
VALID_DESTINATION_VISIBILITIES: tuple[str, ...] = ("public", "private")

# OE-037 (D14): the template carries no candidate globs. The path classes that
# may carry planning substrate are the adopter's configuration
# (``RepoConfig.visibility_candidate_globs``); a public destination without them
# is refused at load.

# OE-037: the remote host per forge when a destination declares none. A
# destination on any other forge must declare ``host``.
DEFAULT_FORGE_HOSTS: dict[str, str] = {"github": "github.com", "gitlab": "gitlab.com"}
_OPS_YAML_FILENAME = ".ops.yaml"

# SHA-256 (hex) of the exact Layer-2 ``config.yml`` bytes the process loaded
# successfully, or None when none has been loaded. Only ``load_config_file``
# writes it, and only after the file parsed. Read via ``last_config_sha256``.
_last_config_sha256: Optional[str] = None


def last_config_sha256() -> Optional[str]:
    """Return the SHA-256 (hex) of the Layer-2 config bytes last loaded, if any."""
    return _last_config_sha256


def _reset_last_config_sha256() -> None:
    global _last_config_sha256
    _last_config_sha256 = None


def _read_config_bytes(path: Path) -> bytes:
    """Read ``path`` as bytes; recording the hash is the Layer-2 loader's job."""
    return path.read_bytes()


def canonical_org_key(repository: dict[str, Any]) -> str:
    """Derive the canonical org key from a Forgejo webhook ``repository`` mapping.

    The canonical org key is used by every internal lookup (see
    :meth:`OpsEngineConfig.get_repo_config`). It must be derived from a field the
    Forgejo API actually sends — not from the database schema. Measured 2026-08-26
    against git.langevc.com's live API, the webhook ``owner`` object carries no
    ``lower_name``; that is a column of the ``user`` table, not a payload field
    (see LVC-238).

    The source of truth is ``repository.full_name`` (``"org/repo"``): LVC-229's
    evidence recorded the webhook delivering ``full_name = "fusionaize/faigrid"``
    — already lowercase. The org portion is lowercased in case a consumer sends
    display case. ``owner.username`` is the fallback: it is the always-lowercase
    unique handle the API sends. If neither yields an org, this refuses with a
    named error rather than keying on a display-only field (``owner.login``,
    ``owner.full_name``) or a free-form display name.
    """
    if not isinstance(repository, dict):
        raise ValueError(
            "cannot derive canonical org key: repository is not a mapping"
        )

    full_name = repository.get("full_name")
    if isinstance(full_name, str) and "/" in full_name:
        org, _sep, _rest = full_name.partition("/")
        if org:
            return org.lower()

    owner = repository.get("owner")
    if isinstance(owner, dict):
        username = owner.get("username")
        if isinstance(username, str) and username:
            return username.lower()

    raise ValueError(
        "cannot derive canonical org key: repository carries no 'full_name' "
        "with an 'org/repo' form and no owner with a 'username'; "
        "refusing to key on a display-only field"
    )


class ConfigSectionError(TypeError):
    """A config section failed to resolve to a typed model.

    Identifies the exact section (and org/repo scope) that is missing, malformed,
    or holds a raw value instead of a typed config model. Raised instead of
    silently falling back to a default so a raw dict can never reach an
    ``.enabled`` access downstream.
    """

    def __init__(
        self,
        section: str,
        *,
        org_name: Optional[str] = None,
        repo_name: Optional[str] = None,
        detail: str = "",
    ) -> None:
        self.section = section
        self.org_name = org_name
        self.repo_name = repo_name
        self.detail = detail
        scope: list[str] = []
        if org_name is not None:
            scope.append(f"org {org_name!r}")
        if repo_name is not None:
            scope.append(f"repo {repo_name!r}")
        scope.append(f"section {section!r}")
        message = " -> ".join(scope) + " is not a valid typed config section"
        if detail:
            message += f": {detail}"
        super().__init__(message)


class OpsYamlError(ValueError):
    """A repository's ``.ops.yaml`` (Layer-3 override) is malformed.

    Raised naming the exact file, so a broken Layer-3 override is a refusal that
    identifies its source — never a silent fallback to the Layer-2 config. A
    silent fallback would leave the author believing an override is in force
    when it is not.
    """

    def __init__(self, path: Path | str, *, detail: str = "") -> None:
        self.path = str(path)
        message = f"{self.path}: malformed .ops.yaml"
        if detail:
            message += f": {detail}"
        super().__init__(message)


class StaleManagementConfig(BaseModel):
    days_until_stale: int = Field(default=60)
    days_until_close: int = Field(default=7)
    stale_label: str = Field(default="stale")
    exempt_labels: list[str] = Field(default_factory=list)


# ── Health monitor (scheduled probes; CORE-006) ───────────────────────────────

class HealthCheck(BaseModel):
    """A single probe definition."""
    name: str
    url: str
    method: str = Field(default="GET")
    timeout_seconds: int = Field(default=10)
    expect_status: int = Field(default=200)
    # Optional JSON-path check: response[field] == value (top-level fields only).
    expect_json_field: Optional[str] = None
    expect_json_value: Optional[str] = None
    # Extra request headers. The probe always sets a sensible default
    # User-Agent so Cloudflare-fronted endpoints don't 403 the python-urllib
    # default; override per-check here if needed.
    headers: dict[str, str] = Field(default_factory=dict)


class HealthSink(BaseModel):
    """Where to write health-check results.

    Sink types:
      - "stdout"        — one-line JSON summary to STDOUT (default, always safe).
      - "file"          — append JSONL to ``path`` (SHOULD NOT be inside the
                          source repo; use a CI runner tmp path or external volume).
      - "webhook"       — POST the JSON result to ``url``.
      - "github_issue"  — only on failure, create/update a labeled issue via the
                          configured GitHub adapter (avoids repo pollution).
    """
    type: str = Field(default="stdout")
    # file
    path: Optional[str] = None
    # webhook
    url: Optional[str] = None
    headers: dict[str, str] = Field(default_factory=dict)
    # github_issue
    issue_label: str = Field(default="health-alert")
    issue_title: str = Field(default="Health Check Failed")
    only_on_failure: bool = Field(default=True)


class HealthMonitorConfig(BaseModel):
    """Configuration for scheduled health probes (HealthMonitor module).

    Drop this section into your org-layover config.yml to enable health monitoring
    without writing handler code. Repo-layover does NOT override this (org-only).
    """
    enabled: bool = Field(default=False)
    checks: list[HealthCheck] = Field(default_factory=list)
    sinks: list[HealthSink] = Field(default_factory=lambda: [HealthSink(type="stdout")])
    # On any failed check, exit the runner with non-zero status (CI signal).
    fail_run_on_error: bool = Field(default=True)


class AutoTriageConfig(BaseModel):
    add_needs_triage_label: bool = Field(default=True)
    assign_author: bool = Field(default=False)
    keyword_labels: dict[str, str] = Field(default_factory=dict)


class WorkflowDispatchConfig(BaseModel):
    enabled: bool = Field(default=False)
    cron_schedule: str = Field(default="")
    workflow_name: str = Field(default="")


class DependencyTriggerConfig(BaseModel):
    target_repo: str
    target_event_type: str = Field(default="dependency-update")


# --- v2 Config Models ---


ASSET_DECLARATION_TYPES: tuple[str, ...] = (
    "capacium_exchange",
    "ghcr_image",
    "github_release_tarball",
    "github_release_zip",
)


class _AssetDeclaration(BaseModel):
    """One entry of a release block's ``assets`` list (REA-010).

    Private on purpose: consumers see the declarations through
    ``ReleaseConfig.assets``, and the entry shape is not a promised export.
    ``extra="forbid"`` makes a typo inside a declaration a refusal instead of
    a silently ignored key.
    """

    model_config = ConfigDict(extra="forbid")

    type: str
    name: Optional[str] = None
    via: Optional[str] = None
    frameworks: list[str] = Field(default_factory=list)


# REA-016: the manifest declares, per piece, who produces it and which
# destinations must hold it. Only these two types are assets OF the release
# object; a ghcr image and the capacium exchange are channels (published
# elsewhere) and are declared under ``manifest.channels``.
RELEASE_MANIFEST_ASSET_TYPES: tuple[str, ...] = (
    "github_release_tarball",
    "github_release_zip",
)
MANIFEST_PRODUCERS: tuple[str, ...] = ("forgejo", "github")
# The channels capacium's ``verify-channels`` step reads read-only. winget has
# no read-only probe and is reported as manual, never as a failure.
MANIFEST_CHANNELS: tuple[str, ...] = ("pypi", "ghcr", "homebrew", "winget")


def _require_manifest_producer(entry: dict, where: str) -> None:
    """Refuse a manifest piece whose producer is not a known forge."""
    producer = entry.get("producer", "forgejo")
    if producer not in MANIFEST_PRODUCERS:
        raise ValueError(
            f"{where} declares producer {producer!r}; release.manifest accepts "
            f"one of {list(MANIFEST_PRODUCERS)}"
        )


class ReleaseManifestAsset(BaseModel):
    """One piece of ``release.manifest.assets`` (REA-016).

    ``producer`` names the forge that builds the piece; a ``github``-produced
    piece is pending until the manifest's deadline, a ``forgejo``-produced one
    is required at once. ``destinations`` lists the destination labels that
    must hold it; empty means the producer's own forge (``github:org/repo``),
    so a GitHub-built binary stays on GitHub (D4).
    """

    model_config = ConfigDict(extra="forbid")

    type: str
    name: str
    producer: str = Field(default="forgejo")
    destinations: list[str] = Field(default_factory=list)


class ReleaseManifestChannel(BaseModel):
    """One channel of ``release.manifest.channels`` (REA-016).

    Channels are read read-only, the way capacium's ``verify-channels`` step
    reads them: presence and nothing else.
    """

    model_config = ConfigDict(extra="forbid")

    channel: str
    name: str
    producer: str = Field(default="forgejo")


class AssetManifest(BaseModel):
    """The parsed ``release.manifest`` block (REA-016).

    ``deadline_minutes`` is how long a github-produced piece may be pending
    before the run is red; 60 by default, overridable per repository. The block
    is the additive, optional extension of the REA-010 ``release.assets``
    declaration: an absent block means every asset is forgejo-produced and
    required at once.
    """

    model_config = ConfigDict(extra="forbid")

    deadline_minutes: int = Field(default=60, ge=0)
    assets: list[ReleaseManifestAsset] = Field(default_factory=list)
    channels: list[ReleaseManifestChannel] = Field(default_factory=list)


class ReleaseConfig(BaseModel):
    """Configuration for automatic release creation.

    ``assets`` (REA-010) is an optional declaration of the artifacts a release
    must carry. It is deliberately not a model field: it survives as an extra,
    parsed by the validator below, so a release block that does not declare it
    is unchanged and a block that does is read instead of dropped. An absent
    key, a YAML ``null`` and the fleet's bare ``assets: none`` all mean "no
    required assets".

    ``manifest`` (REA-016) is the optional extension of that declaration: per
    piece, its producer and the destinations that must hold it, plus the
    channels. It is an extra for the same reason as ``assets``: an absent block
    leaves the release block exactly as it was.

    ``forgejo_assets`` (REA-017, D4) decides whether a GitHub-built asset is
    pulled into the Forgejo release: ``off`` (the default for every
    repository) leaves it on GitHub, ``pull`` downloads and attaches it. It is
    an extra for the same reason: an absent key is ``off`` and an existing
    block keeps loading.

    ``forgejo_free_space_url`` (REA-017) is the declared HTTP source of the
    Forgejo host's free-space reading. It is an extra for the same reason: an
    absent key means no reading is attempted, and an existing block keeps
    loading unchanged.
    """

    model_config = ConfigDict(extra="allow")

    enabled: bool = Field(default=False)
    trigger: str = Field(default="tag_push")  # "tag_push" | "merge_label" | "both"
    tag_pattern: str = Field(default="v*")
    changelog_path: str = Field(default="CHANGELOG.md")
    draft: bool = Field(default=False)
    create_tag_on_merge: bool = Field(default=False)
    # Optional directory of built artifacts, RELATIVE to the artifact root the
    # layover declares (``ReleaseContext.artifact_dir``). When the directory
    # exists its files are attached to the release through ``publish_release``;
    # when it is empty or absent nothing is attached, and that is allowed (the
    # webhook has no built artifacts of its own). An absolute path or one that
    # leaves the artifact root is refused. Read from the layover's own config,
    # never from a repository's ``.ops.yaml`` (D18).
    artifact_dir: Optional[str] = Field(default=None)
    # P36-021: the title form of a release (``"<Product> {tag_name}"``). Declared
    # here so a layover ``config.yml`` release block and a repository
    # ``.ops.yaml`` release block are read instead of dropped by pydantic's
    # ignored extras. The engine already renders and gates it; without a value
    # the release keeps the derived default (``DEFAULT_NAME_TEMPLATE``).
    name_template: Optional[str] = Field(default=None)
    # Switch for the release reconcile cycle (OE-010): false disables it, so a
    # tag pushed while the layover was stopped gets no release from the cycle.
    reconcile: bool = Field(default=True)

    @model_validator(mode="before")
    @classmethod
    def _parse_assets(cls, data: Any) -> Any:
        """Refuse a malformed ``assets`` declaration, naming the key.

        The validator runs before pydantic's own field handling so the reason
        names ``release.assets`` rather than an opaque model error; the callers
        that wrap a ``ValidationError`` (``load_ops_yaml`` and
        ``OpsEngineConfig.load``) then add the source file or section. Runs
        only on the raw mapping, so a model built from an already-parsed
        instance is left as-is.
        """
        if not isinstance(data, dict) or "assets" not in data:
            return data
        raw = data["assets"]
        if raw is None or raw == "none":
            # Record the declaration explicitly as None rather than dropping
            # the key: a Layer-3 ``assets: none`` REPLACES a Layer-2
            # declaration, so the merged config must carry "no required
            # assets" instead of silently keeping the Layer-2 list.
            overridden = dict(data)
            overridden["assets"] = None
            return overridden
        if not isinstance(raw, list):
            raise ValueError(
                "release.assets must be a list of asset declarations or the "
                f"string 'none', got {type(raw).__name__}"
            )
        parsed: list[_AssetDeclaration] = []
        for index, entry in enumerate(raw):
            if not isinstance(entry, dict):
                raise ValueError(
                    f"release.assets[{index}] must be a mapping, "
                    f"got {type(entry).__name__}"
                )
            asset_type = entry.get("type")
            if asset_type not in ASSET_DECLARATION_TYPES:
                raise ValueError(
                    f"release.assets[{index}] has unknown type {asset_type!r}; "
                    f"expected one of {list(ASSET_DECLARATION_TYPES)}"
                )
            try:
                declaration = _AssetDeclaration.model_validate(entry)
            except ValidationError as exc:
                raise ValueError(
                    f"release.assets[{index}] ({asset_type}) is malformed: "
                    f"{exc.errors()[0]['msg']}"
                ) from exc
            if asset_type == "capacium_exchange":
                if not declaration.via:
                    raise ValueError(
                        f"release.assets[{index}] (capacium_exchange) is "
                        "missing 'via'"
                    )
            elif not declaration.name:
                raise ValueError(
                    f"release.assets[{index}] ({asset_type}) is missing 'name'"
                )
            parsed.append(declaration)
        overridden = dict(data)
        overridden["assets"] = tuple(parsed)
        return overridden

    @model_validator(mode="before")
    @classmethod
    def _parse_manifest(cls, data: Any) -> Any:
        """Refuse a malformed ``release.manifest`` block, naming the key.

        The manifest is the REA-016 extension of ``release.assets``: it declares
        per piece its producer and the destinations that must hold it. It is
        parsed here, before pydantic's field handling, so the reason names
        ``release.manifest`` rather than an opaque model error — the callers
        that wrap a ``ValidationError`` then add the source file or section.
        """
        if not isinstance(data, dict) or "manifest" not in data:
            return data
        raw = data["manifest"]
        if raw is None:
            return data
        if not isinstance(raw, dict):
            raise ValueError(
                "release.manifest must be a mapping with 'deadline_minutes', "
                f"'assets' and/or 'channels', got {type(raw).__name__}"
            )
        overridden = dict(data)
        parsed: dict[str, Any] = {}
        if "deadline_minutes" in raw:
            parsed["deadline_minutes"] = raw["deadline_minutes"]
        assets = raw.get("assets") or []
        if not isinstance(assets, list):
            raise ValueError(
                "release.manifest.assets must be a list of asset declarations, "
                f"got {type(assets).__name__}"
            )
        parsed_assets: list[ReleaseManifestAsset] = []
        for index, entry in enumerate(assets):
            if not isinstance(entry, dict):
                raise ValueError(
                    f"release.manifest.assets[{index}] must be a mapping, "
                    f"got {type(entry).__name__}"
                )
            asset_type = entry.get("type")
            if asset_type not in RELEASE_MANIFEST_ASSET_TYPES:
                if asset_type in ASSET_DECLARATION_TYPES:
                    raise ValueError(
                        f"release.manifest.assets[{index}] has type "
                        f"{asset_type!r}, which is not a release-object asset; "
                        "declare a ghcr image or the capacium exchange under "
                        "release.manifest.channels"
                    )
                raise ValueError(
                    f"release.manifest.assets[{index}] has unknown type "
                    f"{asset_type!r}; expected one of "
                    f"{list(RELEASE_MANIFEST_ASSET_TYPES)}"
                )
            _require_manifest_producer(entry, f"release.manifest.assets[{index}]")
            try:
                parsed_assets.append(ReleaseManifestAsset.model_validate(entry))
            except ValidationError as exc:
                raise ValueError(
                    f"release.manifest.assets[{index}] ({asset_type}) is "
                    f"malformed: {exc.errors()[0]['msg']}"
                ) from exc
        parsed["assets"] = tuple(parsed_assets)
        channels = raw.get("channels") or []
        if not isinstance(channels, list):
            raise ValueError(
                "release.manifest.channels must be a list of channel "
                f"declarations, got {type(channels).__name__}"
            )
        parsed_channels: list[ReleaseManifestChannel] = []
        for index, entry in enumerate(channels):
            if not isinstance(entry, dict):
                raise ValueError(
                    f"release.manifest.channels[{index}] must be a mapping, "
                    f"got {type(entry).__name__}"
                )
            channel = entry.get("channel")
            if channel not in MANIFEST_CHANNELS:
                raise ValueError(
                    f"release.manifest.channels[{index}] has unknown channel "
                    f"{channel!r}; expected one of {list(MANIFEST_CHANNELS)}"
                )
            _require_manifest_producer(
                entry, f"release.manifest.channels[{index}]"
            )
            try:
                parsed_channels.append(ReleaseManifestChannel.model_validate(entry))
            except ValidationError as exc:
                raise ValueError(
                    f"release.manifest.channels[{index}] ({channel}) is "
                    f"malformed: {exc.errors()[0]['msg']}"
                ) from exc
        parsed["channels"] = tuple(parsed_channels)
        try:
            overridden["manifest"] = AssetManifest.model_validate(parsed)
        except ValidationError as exc:
            raise ValueError(
                f"release.manifest is malformed: {exc.errors()[0]['msg']}"
            ) from exc
        return overridden

    @model_validator(mode="before")
    @classmethod
    def _parse_forgejo_assets(cls, data: Any) -> Any:
        """Refuse an unknown ``release.forgejo_assets`` value, naming the key.

        Only ``off`` and ``pull`` load. Parsed here, before pydantic's field
        handling, so the reason names ``release.forgejo_assets`` rather than an
        opaque model error — the callers that wrap a ``ValidationError`` add
        the source file or section.
        """
        if not isinstance(data, dict) or "forgejo_assets" not in data:
            return data
        raw = data["forgejo_assets"]
        if raw not in ("off", "pull"):
            raise ValueError(
                "release.forgejo_assets must be 'off' or 'pull', "
                f"got {raw!r}"
            )
        return data

    @property
    def forgejo_assets(self) -> str:
        """``off`` unless declared; the switch that arms the REA-017 pull.

        Read through the extras mapping so it stays out of ``model_fields``
        (an existing release block that never sets it keeps loading) and so a
        Layer-3 block that sets it reaches the merged config.
        """
        extra = self.__pydantic_extra__ or {}
        return extra.get("forgejo_assets") or "off"

    @property
    def forgejo_free_space_url(self) -> str:
        """The declared HTTP source of the Forgejo free-space reading, or ``""``.

        Empty means undeclared: the engine reads no host and the report says
        so by name. Read through the extras mapping for the same reason as
        :attr:`forgejo_assets`.
        """
        extra = self.__pydantic_extra__ or {}
        return extra.get("forgejo_free_space_url") or ""

    @property
    def assets(self) -> Optional[tuple[_AssetDeclaration, ...]]:
        """The parsed ``release.assets`` declarations, or None for no requirement.

        Read through the extras mapping so the value set by
        :meth:`_parse_assets` reaches callers while staying out of
        ``model_fields`` (an existing block that carries the key keeps loading,
        and its absence is still the default).
        """
        extra = self.__pydantic_extra__ or {}
        return extra.get("assets")

    @property
    def manifest(self) -> Optional[AssetManifest]:
        """The parsed ``release.manifest`` block, or None when absent.

        Read through the extras mapping for the same reason as :attr:`assets`:
        an absent block leaves a previously loaded release block unchanged.
        """
        extra = self.__pydantic_extra__ or {}
        return extra.get("manifest")


class ReconcileConfig(BaseModel):
    """Configuration of the release reconcile cycle (OE-010, D17).

    ``since`` is a tag name or an ISO date (``YYYY-MM-DD``). The reconcile entry
    point considers only tags at or after it and refuses to run without it, so
    a first run can never publish the whole tag history of a repository.
    """

    since: Optional[str] = Field(default=None)


class MergeConfig(BaseModel):
    """Configuration for automatic PR merging."""
    enabled: bool = Field(default=False)
    trigger_label: str = Field(default="auto-merge")
    required_checks: list[str] = Field(default_factory=list)
    merge_method: str = Field(default="squash")  # "squash" | "merge" | "rebase"
    delete_branch: bool = Field(default=True)


class Destination(BaseModel):
    """A single destination a repository publishes to.

    The forge is a VALUE, not a key name (DST-001): ``mirror.github`` encoded the
    forge in its key, which is why a GitHub-only or GitLab adopter could not
    express a destination. This model replaces the three competing mirror shapes
    — ``mirror.github`` + ``visibility``, ``mirror_url`` + ``primary_forge``, and
    an absent ``mirror`` section — with one list form:

      destinations:
        - forge: github        # github | forgejo | gitlab | local
          repo: LangeVC/ops-engine
          role: mirror         # mirror | release | replica
          visibility: public

    ``role`` distinguishes the kind of destination: ``mirror`` (read-only
    distribution copy), ``release`` (publishes release artifacts), ``replica``
    (a full transactional copy). ``visibility`` is the per-repo public/private
    classification LVC-247 CFG-006/007 reads.
    """

    forge: str = Field(default="github")  # "github" | "forgejo" | "gitlab" | "local"
    repo: str
    role: str = Field(default="mirror")  # "mirror" | "release" | "replica"
    visibility: str = Field(default="")  # "public" | "private" | ""
    # OE-037: the remote host. Empty means the forge's default host
    # (``DEFAULT_FORGE_HOSTS``); a mirror destination on any other forge must
    # declare it, or the configuration is refused at load.
    host: str = Field(default="")
    # P36-002: each release destination names the environment variable that
    # supplies its credential, so two destinations on the same forge receive
    # distinct tokens and a Forgejo destination never receives the GitHub token.
    # A release destination without its own variable is refused.
    credential_variable: str = Field(default="")

    @model_validator(mode="before")
    @classmethod
    def _overwrite_ahead_is_removed(cls, data: Any) -> Any:
        """Load a configuration that still carries ``overwrite_ahead``, and say so.

        SR-001: no mirror push rewinds a destination, so the key has no effect.
        """
        if isinstance(data, dict) and "overwrite_ahead" in data:
            warnings.warn(
                f"destination {data.get('repo')}: 'overwrite_ahead' was removed "
                "and has no effect; a mirror push never rewinds a destination. "
                "Delete the key.",
                FutureWarning,
                stacklevel=2,
            )
            data = {k: v for k, v in data.items() if k != "overwrite_ahead"}
        return data


class MirrorConfig(BaseModel):
    """Configuration for mirror sync verification.

    As of DST-001 the mirror destination is expressed by ``RepoConfig.destinations``
    (a :class:`Destination` list). The fields below remain only as DEPRECATED
    aliases whose values resolve into that list via
    :meth:`RepoConfig.resolve_destinations`; reading them emits a
    ``DeprecationWarning`` naming the removal version. They are no longer the
    canonical form.
    """
    enabled: bool = Field(default=False)
    primary_forge: str = Field(default="forgejo")  # DEPRECATED alias (4.0.0)
    mirror_url: str = Field(default="")            # DEPRECATED alias (4.0.0)
    verify_on_push: bool = Field(default=True)
    max_drift_seconds: int = Field(default=300)
    # Layer-2 mirror destination, declared here so config.yml's ``mirror.github``
    # ("owner/name") and ``mirror.visibility`` are no longer dropped silently.
    github: str = Field(default="")                # DEPRECATED alias (4.0.0)
    visibility: str = Field(default="")  # "public" | "private" | ""  (DEPRECATED alias)


class NotificationChannel(BaseModel):
    """A single notification destination."""
    type: str = Field(default="webhook")  # "webhook" | "slack" | "discord"
    url: str = Field(default="")
    events: list[str] = Field(default_factory=lambda: ["release"])
    template: str = Field(default="default")


class NotificationConfig(BaseModel):
    """Configuration for event notifications."""
    enabled: bool = Field(default=False)
    channels: list[NotificationChannel] = Field(default_factory=list)


# ── Migration runner (forward-only SQL migrations; CORE-007) ─────────────────


class MigrationSourceConfig(BaseModel):
    """Where the runner gets its ``.sql`` files from.

    Two source types are supported:

      - ``local`` — point ``path`` at a directory of ``[0-9]{4}_*.sql`` files.
        Used for dev and tests.
      - ``git``   — shallow clone ``url`` at ``ref`` and read ``subpath`` from
        the resulting tree. ``token_env_var`` names the env var holding a token
        used to authenticate the clone (GitHub form:
        ``https://x-access-token:<token>@github.com/...``).
    """
    type: str = Field(default="git")  # "git" | "local"
    # git
    url: Optional[str] = None
    ref: str = Field(default="main")
    subpath: str = Field(default="migrations")
    token_env_var: Optional[str] = None
    # local
    path: Optional[str] = None


class MigrationTargetConfig(BaseModel):
    """One database the runner can manage.

    The layover supplies one of these per service it owns a database for.
    Lives under ``<Org>.migrations.<service_name>`` in config.yml.
    """
    db_url_env: str
    source: MigrationSourceConfig
    table_name: str = Field(default="schema_migrations")
    lock_timeout: str = Field(default="5s")
    max_retries: int = Field(default=5)
    # Cron drift-check cadence in seconds (the cron loop's sleep interval).
    check_interval_seconds: int = Field(default=900)
    # ``manual_apply`` — cron only emits drift events; applies go through the
    #                    admin endpoint. Safe default; what capacium-ops uses.
    # ``auto_apply``   — cron applies pending migrations automatically. Only
    #                    suitable for ephemeral envs (CI, throwaway dev).
    mode: str = Field(default="manual_apply")


# P36-001: one excused piece of planning substrate. An exception names BOTH a
# path and the blob SHA stored there, so it can only excuse exactly that
# content: the same path at another blob, or the same blob at another path, is
# not excused.
_BLOB_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class VisibilityException(BaseModel):
    """A ``(path, blob)`` pair the visibility gate lets through (P36-001).

    ``path`` must be a non-empty, non-whitespace repository path; ``blob`` must
    be a full lowercase hexadecimal object id (SHA-1 40 or SHA-256 64). A
    malformed entry is refused here, at the configuration boundary, rather than
    at gate time where it would silently never match.
    """

    path: str
    blob: str

    @field_validator("path")
    @classmethod
    def _path_is_named(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("visibility exception 'path' must not be empty")
        return value

    @field_validator("blob")
    @classmethod
    def _blob_is_a_full_object_id(cls, value: str) -> str:
        if not _BLOB_SHA_RE.fullmatch(value):
            raise ValueError(
                "visibility exception 'blob' must be 40 or 64 lowercase "
                f"hexadecimal characters, got {value!r}"
            )
        return value


# --- SR-011: check gate configuration (one block; the gate itself is in
# ``ops_engine.modules.check_gate`` and knows no scanner) ---


class CheckGateConfig(BaseModel):
    """Required checks for one gate (inbound or outbound).

    ``mode`` defaults to ``observe``: report, never block.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["observe", "enforce"] = "observe"
    required: list[str] = Field(default_factory=list)

    @field_validator("required")
    @classmethod
    def _names_not_blank(cls, value: list[str]) -> list[str]:
        if any(not name.strip() for name in value):
            raise ValueError("a required check name must not be blank")
        return value


class CheckWaiver(BaseModel):
    """A time-boxed excuse for one rule of one check on one exact subject."""

    model_config = ConfigDict(extra="forbid")

    check: str
    rule: str
    subject: str  # full commit SHA or "sha256:<64 hex>"
    reason: str
    expires: str  # ISO-8601 with a time zone

    @field_validator("check", "rule", "reason")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("subject")
    @classmethod
    def _full_subject(cls, value: str) -> str:
        from ops_engine.modules.check_gate import is_subject_id

        if not is_subject_id(value):
            raise ValueError("must be a full lower-case SHA or 'sha256:<64 hex>'")
        return value

    @field_validator("expires")
    @classmethod
    def _zoned_timestamp(cls, value: str) -> str:
        from ops_engine.modules.check_gate import parse_timestamp

        parse_timestamp(value)
        return value


class ChecksConfig(BaseModel):
    """Named check verdicts the engine requires, read from the commit statuses
    of one designated identity. Absent section: nothing is checked."""

    model_config = ConfigDict(extra="forbid")

    identity: str = ""
    inbound: Optional[CheckGateConfig] = None
    outbound: Optional[CheckGateConfig] = None
    waivers: list[CheckWaiver] = Field(default_factory=list)

    @model_validator(mode="after")
    def _required_checks_need_an_identity(self) -> "ChecksConfig":
        wants = any(g is not None and g.required for g in (self.inbound, self.outbound))
        if wants and not self.identity.strip():
            raise ValueError("required checks need the designated 'identity'")
        return self


_SOURCE_KINDS = ("branches", "pull_requests")
_HEX40 = frozenset("0123456789abcdef")
# Forges a source may live on: those with a default host. forgejo has none and a
# source carries no ``host`` key, so it is refused (it is also the canonical forge).
_SOURCE_FORGES = tuple(DEFAULT_FORGE_HOSTS)
_REPO_PART = re.compile(r"^[A-Za-z0-9_.-]+\Z")
_BRANCH_FORBIDDEN = re.compile(r"[\x00-\x20\x7f~^:?\[\\]")


def source_endpoint_key(forge: str, repo: str) -> tuple[str, str, str]:
    """(forge, host, owner/name) lower-cased: the key shared with destinations."""
    f = forge.strip().lower()
    return (f, DEFAULT_FORGE_HOSTS.get(f, ""), repo.strip().lower())


def _check_branch_pattern(name: str) -> str:
    """One branch pattern: git check-ref-format rules plus a restricted glob.

    The single glob dialect is ``*``: it matches any run of characters within one
    path segment and never crosses ``/``. ``**``, a bare ``*`` and ``?``/``[``
    are refused.
    """
    n = name
    if not n or n != n.strip():
        raise ValueError("branch entries must be non-empty names without padding")
    if n.startswith(("-", "/", "refs/")) or n.endswith(("/", ".", ".lock")):
        raise ValueError(f"branch {name!r} is not a plain branch name")
    if _BRANCH_FORBIDDEN.search(n) or ".." in n or "//" in n or "@{" in n or n == "@":
        raise ValueError(f"branch {name!r} violates git ref-name rules")
    if any(seg.startswith(".") or seg.endswith(".lock") for seg in n.split("/")):
        raise ValueError(f"branch {name!r} violates git ref-name rules")
    if "**" in n:
        raise ValueError(f"branch {name!r}: '**' is not supported; '*' stays in one segment")
    if n == "HEAD":
        raise ValueError("branch 'HEAD' is refused (git check-ref-format --branch)")
    if n == "*":
        raise ValueError("a bare '*' branch pattern is refused; name the branches")
    return n


def branch_matches(pattern: str, branch: str) -> bool:
    """Match ``branch`` against a source pattern; ``*`` never crosses ``/``."""
    rx = "".join("[^/]*" if c == "*" else re.escape(c) for c in pattern)
    return re.fullmatch(rx, branch) is not None


class SourceDeclaration(BaseModel):
    """SR-020: what one endpoint may contribute to this repository.

    Canonical stays one forge per repository. An endpoint named here may in
    addition be a *source* for named branches (``accepts: [branches]`` with a
    non-empty ``branches`` list) or for pull requests (``pull_requests``).
    Without a declaration nothing is ever imported.
    """

    model_config = ConfigDict(extra="forbid")

    forge: str
    repo: str
    accepts: list[str]
    branches: list[str] = Field(default_factory=list)

    @field_validator("forge")
    @classmethod
    def _closed_forge(cls, value: str) -> str:
        v = value.strip().lower() if isinstance(value, str) else ""
        if v not in _SOURCE_FORGES:
            raise ValueError(
                f"forge {value!r} is not a source forge; use one of "
                f"{list(_SOURCE_FORGES)} (forgejo has no default host and is canonical)"
            )
        return v

    @field_validator("repo")
    @classmethod
    def _owner_name(cls, value: str) -> str:
        parts = value.split("/") if isinstance(value, str) else []
        if (
            len(parts) != 2
            or any(
                not _REPO_PART.match(x)
                or x in (".", "..")
                or x.startswith(("-", "."))
                or x.lower().endswith(".git")
                for x in parts
            )
            or ".." in value
        ):
            raise ValueError(f"repo {value!r} must be exactly owner/name")
        return value

    @field_validator("accepts")
    @classmethod
    def _known_kinds(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("accepts must name at least one of branches, pull_requests")
        unknown = [k for k in value if k not in _SOURCE_KINDS]
        if unknown:
            raise ValueError(
                f"accepts has unknown kind(s) {unknown}; use {list(_SOURCE_KINDS)}"
            )
        return list(dict.fromkeys(value))

    @field_validator("branches")
    @classmethod
    def _branch_names(cls, value: list[str]) -> list[str]:
        out = [_check_branch_pattern(b) if isinstance(b, str) else _check_branch_pattern("") for b in value]
        if len(set(out)) != len(out):
            raise ValueError("branches must not repeat an entry")
        return out

    @model_validator(mode="after")
    def _branches_match_accepts(self) -> "SourceDeclaration":
        if "branches" in self.accepts and not self.branches:
            raise ValueError("accepts 'branches' needs a non-empty branches list")
        if "branches" not in self.accepts and self.branches:
            raise ValueError("branches is set but accepts does not include 'branches'")
        return self

    @property
    def endpoint(self) -> tuple[str, str, str]:
        return source_endpoint_key(self.forge, self.repo)


def import_is_noop(sha: Any, known_shas: Any) -> bool:
    """SR-020: an already known SHA is never imported again.

    Fails closed: anything that is not a 40-hex string is a no-op too, so an
    unusable value is never imported. Comparison is case-insensitive.
    ``known_shas=None`` is a caller error (it cannot tell "nothing known" from
    "lookup failed") and raises ``TypeError``; pass an empty set for none.
    """
    if known_shas is None:
        raise TypeError("known_shas must be a collection of SHAs (empty set for none)")
    if not isinstance(sha, str):
        return True
    candidate = sha.strip().lower()
    if len(candidate) != 40 or not set(candidate) <= _HEX40:
        return True
    return candidate in {str(k).strip().lower() for k in known_shas}


# --- Aggregate Configs ---


class RepoConfig(BaseModel):
    stale_management: Optional[StaleManagementConfig] = None
    auto_triage: Optional[AutoTriageConfig] = None
    workflow_dispatches: list[WorkflowDispatchConfig] = Field(default_factory=list)
    dependency_triggers: list[DependencyTriggerConfig] = Field(default_factory=list)
    # The GitHub mirror name, only when it differs from the Forgejo repo name
    # (e.g. lvc-ops ``txt-humanizer`` -> ``txtHumanizer``). Declared so the
    # repo-level ``github_name`` config key is no longer dropped silently.
    github_name: str = Field(default="")
    # v2
    release: Optional[ReleaseConfig] = None
    reconcile: Optional[ReconcileConfig] = None
    auto_merge: Optional[MergeConfig] = None
    checks: Optional[ChecksConfig] = None  # SR-011
    # SR-020: additive; absent means nothing is ever imported.
    sources: list[SourceDeclaration] = Field(default_factory=list)

    @field_validator("sources")
    @classmethod
    def _sources_are_unique(cls, value: list[SourceDeclaration]) -> list[SourceDeclaration]:
        keys = [v.endpoint for v in value]
        if len(set(keys)) != len(keys):
            raise ValueError("sources must not declare the same endpoint twice")
        return value

    mirror: Optional[MirrorConfig] = None
    notifications: Optional[NotificationConfig] = None
    # v3.2 (DST-001): the canonical destination list. The forge is a value here,
    # not a key name. Deprecated mirror aliases resolve into this list.
    destinations: list[Destination] = Field(default_factory=list)
    # OE-022: path globs the visibility gate treats as planning substrate on a
    # public destination. Configuration, not code.
    # OE-037 (D14): no default; see ``_public_destination_declares_globs``.
    visibility_candidate_globs: list[str] = Field(default_factory=list)
    # P36-001: exact ``(path, blob)`` pairs the visibility gate excuses. Empty
    # by default: without an explicit exception the gate refuses as before.
    visibility_exceptions: list[VisibilityException] = Field(default_factory=list)
    # P36-017: per-repository release body parts. The install block and assets
    # line come from a per-repository declaration (business data, for example a
    # key in the repository's .ops.yaml), never from engine defaults.
    release_body_install_block: str = Field(default="")
    release_body_assets_line: str = Field(default="")
    # P36-017 criterion 3: the audience gate runs on the final body before
    # any destination write. The organisation's tracker prefixes come from
    # the per-repository declaration (Layer 3 .ops.yaml), never from engine
    # defaults. Empty by default: the gate refuses nothing.
    tracker_prefixes: list[str] = Field(default_factory=list)
    # REL-023 (RB-002b): the organisation's canonical forge host(s) — the same
    # vocabulary the release gate reads from ``.ops.yaml``. The attach CLI
    # derives the CHANGELOG link from ``forge_hosts[0]`` rather than
    # ``FORGEJO_BASE_URL``, which on a runner is the internal container address
    # (``http://forgejo:3000``) and never the organisation's public forge. Empty
    # by default: no host is declared, so no link is derived.
    forge_hosts: list[str] = Field(default_factory=list)

    @field_validator("forge_hosts")
    @classmethod
    def _forge_hosts_are_hostnames(cls, value: list[str]) -> list[str]:
        """Refuse a malformed ``forge_hosts`` entry, naming the key (REL-023).

        A host is a bare name: it carries no scheme or path (no ``/``) and has
        a dot. A dotless label is a forge type, a header prefix or a package
        name before it is anybody's hostname, exactly as the release gate's
        destination register refuses it. The loader wraps this message in
        ``OpsYamlError``, which names the file, so the refusal names both the
        key and the file.
        """
        for entry in value:
            if not isinstance(entry, str) or not entry.strip():
                raise ValueError(
                    "forge_hosts entries must be non-empty hostnames, "
                    f"got {entry!r}"
                )
            host = entry.strip()
            if "/" in host:
                raise ValueError(
                    f"forge_hosts entry {entry!r} is not a hostname; declare a "
                    "bare host such as 'git.example.com' (no scheme or path)"
                )
            if "." not in host:
                raise ValueError(
                    f"forge_hosts entry {entry!r} carries no dot; a dotless "
                    "label is a forge type or package name, not a hostname"
                )
        return value

    @field_validator("mirror")
    @classmethod
    def _legacy_mirror_declares_visibility(
        cls, value: Optional[MirrorConfig]
    ) -> Optional[MirrorConfig]:
        """The deprecated alias resolves to a mirror destination: same check (OE-035)."""
        if (
            value is not None
            and (value.github or value.mirror_url)
            and value.visibility not in VALID_DESTINATION_VISIBILITIES
        ):
            raise ValueError(
                f"mirror destination {value.github or value.mirror_url} has "
                f"visibility {value.visibility!r}; it must be 'public' or 'private'"
            )
        return value

    @field_validator("destinations")
    @classmethod
    def _destinations_declare_visibility(cls, value: list[Destination]) -> list[Destination]:
        """Refuse a mirror destination whose visibility is unset or not public/private (OE-035).

        Only ``role: mirror`` destinations are checked: they are the ones the
        mirror gate pushes to or deletes from. Release destinations without
        explicit visibility are accepted; the RC guard (P36-017 criterion 5)
        treats unset visibility as public for release destinations.
        """
        for dest in value:
            if dest.role == "mirror" and dest.visibility not in VALID_DESTINATION_VISIBILITIES:
                raise ValueError(
                    f"destination {dest.forge}:{dest.repo} has visibility "
                    f"{dest.visibility!r}; it must be 'public' or 'private'"
                )
        return value

    @field_validator("destinations")
    @classmethod
    def _destinations_resolve_a_host(cls, value: list[Destination]) -> list[Destination]:
        """Refuse a mirror destination on an unknown forge that declares no host (OE-037).

        The mirror gate used to skip such a destination silently; a destination
        nobody can reach is a configuration error, so it is refused at load.
        """
        for dest in value:
            if (
                dest.role == "mirror"
                and not dest.host
                and dest.forge not in DEFAULT_FORGE_HOSTS
            ):
                raise ValueError(
                    f"destination {dest.forge}:{dest.repo} is on forge "
                    f"{dest.forge!r}, which has no default host; declare "
                    "'host' for it"
                )
        return value

    @field_validator("destinations")
    @classmethod
    def _release_destinations_declare_credential_variable(
        cls, value: list[Destination],
    ) -> list[Destination]:
        """Validate release destinations have a credential key (P36-002, P36-020).

        Each release destination resolves its credential by
        ``credential_variable`` when set; otherwise the destination's
        ``forge`` value is used as the key. The adapter factory
        (``adapters_for``) already falls back from variable to forge, so
        the mandatory rule of P36-002 is lifted here (P36-020) to let a
        release destination without its own variable load from a
        repository ``.ops.yaml`` or from a layover ``config.yml``.

        The validation is now a no-op: the field is optional and the
        factory handles the fallback. The validator is retained as a
        documentation anchor so the policy is visible at the call site.
        """
        return value

    @model_validator(mode="after")
    def _public_destination_declares_globs(self, info: ValidationInfo) -> "RepoConfig":
        """Refuse a public mirror destination without ``visibility_candidate_globs`` (OE-037, D14).

        Only ``role: mirror`` destinations are checked: they are the ones the
        visibility gate judges (a release destination is never gated).

        The engine carries no default globs: without the adopter's own, the
        visibility gate would find no candidate path and let everything through.
        """
        if (info.context or {}).get("defer_candidate_globs"):
            # A Layer-3 ``.ops.yaml`` is validated alone, but it may rely on the
            # globs Layer 2 declares; the check runs on the merged result.
            return self
        return self._require_candidate_globs()

    def _require_candidate_globs(self) -> "RepoConfig":
        """The D14 check itself; also run on the Layer-2 + Layer-3 merge."""
        if self.visibility_candidate_globs:
            return self
        public: list[str] = [
            dest.repo
            for dest in self.destinations
            if dest.role == "mirror" and dest.visibility == "public"
        ]
        mirror = self.mirror
        if mirror is not None and mirror.visibility == "public":
            alias = mirror.github or mirror.mirror_url
            if alias:
                public.append(alias)
        if public:
            raise ValueError(
                f"destination {public[0]} has visibility 'public' but "
                "visibility_candidate_globs is not declared; the engine "
                "carries no default globs"
            )
        return self

    def visibility_exception_pairs(self) -> tuple[tuple[str, str], ...]:
        """The configured exceptions as immutable ``(path, blob)`` pairs (P36-001).

        The gate compares whole pairs; there is deliberately no path-only view
        a caller could match on.
        """
        return tuple((e.path, e.blob) for e in self.visibility_exceptions)

    def sources_accepting(self, kind: str) -> list[SourceDeclaration]:
        """Declared sources that accept ``kind`` (``branches``/``pull_requests``)."""
        return [s for s in self.sources if kind in s.accepts]

    def looped_endpoints(self) -> list[tuple[str, str, str]]:
        """Endpoints declared as both source and destination (SR-020).

        Callers pair this with :func:`import_is_noop` so such an endpoint
        cannot re-import its own pushes.
        """
        dest = {
            (d.forge.strip().lower(), (d.host or DEFAULT_FORGE_HOSTS.get(d.forge.strip().lower(), "")).lower(), d.repo.strip().lower())
            for d in self.resolve_destinations()
        }
        out: list[tuple[str, str, str]] = []
        for s in self.sources:
            if s.endpoint in dest and s.endpoint not in out:
                out.append(s.endpoint)
        return out

    def resolve_destinations(self) -> list[Destination]:
        """Resolve this repo's destinations into a :class:`Destination` list.

        The canonical list (``destinations``) is returned first, verbatim. Then
        the three DEPRECATED mirror aliases are consulted, each emitting a
        ``DeprecationWarning`` naming the removal version: ``mirror.github``
        (+``mirror.visibility``) and ``mirror_url`` (+``mirror.primary_forge``)
        each resolve into a single ``mirror``-role Destination, and an absent
        ``mirror`` section resolves to an empty list (the deliberate
        "unmirrored" case).
        """
        resolved: list[Destination] = list(self.destinations)

        if self.mirror is not None:
            mirror = self.mirror
            if mirror.github:
                warnings.warn(
                    "mirror.github is deprecated and will be removed in "
                    f"ops-engine {_DESTINATION_REMOVAL_VERSION}; use "
                    "destinations with forge/repo/role/visibility instead.",
                    DeprecationWarning,
                    stacklevel=2,
                )
                resolved.append(
                    Destination(
                        forge="github",
                        repo=mirror.github,
                        role="mirror",
                        visibility=mirror.visibility,
                    )
                )
            elif mirror.mirror_url:
                warnings.warn(
                    "mirror.mirror_url (with mirror.primary_forge) is deprecated "
                    f"and will be removed in ops-engine {_DESTINATION_REMOVAL_VERSION}; "
                    "use destinations with forge/repo/role/visibility instead.",
                    DeprecationWarning,
                    stacklevel=2,
                )
                forge = mirror.primary_forge or "forgejo"
                resolved.append(
                    Destination(
                        forge=forge,
                        repo=mirror.mirror_url,
                        role="mirror",
                        visibility=mirror.visibility,
                    )
                )

        return resolved

    def merge_layer3(self, layer3: "RepoConfig") -> "RepoConfig":
        """Merge a Layer-3 ``.ops.yaml`` :class:`RepoConfig` over this Layer-2 one.

        Layer 3 overrides Layer 2 field by field. For every top-level field the
        Layer-3 file explicitly sets, the Layer-3 value wins; every field it
        leaves unset keeps the Layer-2 value. A list section (``destinations``,
        ``workflow_dispatches``, ``dependency_triggers``) declared by Layer 3
        REPLACES the Layer-2 list outright — it is never concatenated. The
        replacement, not extension, keeps the resolved destinations equal to
        exactly what the most-local declaration said: no field is a union that
        requires reading two files to know its value.
        """
        if "checks" in layer3.model_fields_set:
            # SR-011: .ops.yaml belongs to the repository under check; it must
            # not replace, clear or loosen its own gate. Layer 2 only.
            raise OpsYamlError(
                _OPS_YAML_FILENAME,
                detail="'checks' is set by the org config only, not by .ops.yaml",
            )
        if "sources" in layer3.model_fields_set:
            # SR-020: what may be imported into a repository is the operator's
            # decision, never the repository's own.
            raise OpsYamlError(
                _OPS_YAML_FILENAME,
                detail="'sources' is set by the org config only, not by .ops.yaml",
            )
        overrides = {field: getattr(layer3, field) for field in layer3.model_fields_set}
        merged = self.model_copy(update=overrides, deep=True)
        # model_copy does not revalidate: a Layer 3 that sets the globs empty over
        # a public Layer-2 destination must be refused here, at load (OE-037, D14).
        merged._require_candidate_globs()
        return merged


class ForgejoIdentity(BaseModel):
    """Forgejo-specific identity attributes for an org, stored under its key.

    ``display_name`` is the human-facing display name (free-form, can carry
    display case or a company name like ``"Lange Ventures & Consulting"``). It
    is a stored attribute — NEVER a lookup key. The canonical lookup key is the
    lowercase org handle (see :func:`canonical_org_key`).
    """

    display_name: Optional[str] = None


class GithubIdentity(BaseModel):
    """GitHub-specific identity attributes for an org, stored under its key.

    ``login`` is the GitHub account/login handle (can carry display case, e.g.
    ``LangeVC``). It is a stored attribute — NEVER a lookup key. The canonical
    lookup key is the lowercase org handle (see :func:`canonical_org_key`).
    """

    login: Optional[str] = None


class OrgConfig(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def _checks_are_repository_level(cls, data: Any) -> Any:
        """SR-011: ``checks`` has no org default; refuse it rather than drop it."""
        if isinstance(data, dict) and any(
            isinstance(k, str) and k.strip().lower() == "checks" for k in data
        ):
            raise ConfigSectionError(
                "checks",
                detail="'checks' is a repository-level section; an org-level "
                "block would be ignored, so it is refused",
            )
        if isinstance(data, dict) and any(
            isinstance(k, str) and k.strip().lower() == "sources" for k in data
        ):
            raise ConfigSectionError(
                "sources",
                detail="'sources' is a repository-level section; an org-level "
                "block would be ignored, so it is refused",
            )
        return data

    # Forge identity attributes, stored under the canonical ``lower_name`` key.
    # These are data (attributes), never the key used to look a config up.
    forgejo: Optional[ForgejoIdentity] = None
    github: Optional[GithubIdentity] = None
    stale_management: StaleManagementConfig = Field(default_factory=StaleManagementConfig)
    auto_triage: AutoTriageConfig = Field(default_factory=AutoTriageConfig)
    # v2: org-level defaults for new configs
    release: Optional[ReleaseConfig] = None
    reconcile: Optional[ReconcileConfig] = None
    auto_merge: Optional[MergeConfig] = None
    notifications: Optional[NotificationConfig] = None
    repositories: dict[str, RepoConfig] = Field(default_factory=dict)
    # v2.1: schema-migration targets, keyed by service name. Org-only (a service
    # owns exactly one DB layout — there is no per-repo override.)
    migrations: dict[str, MigrationTargetConfig] = Field(default_factory=dict)


# The declared config sections and the model they must resolve to. Used to
# guarantee ``get_repo_config`` returns a typed model (never a raw dict) for
# every declared section, or raises ``ConfigSectionError`` naming the section.
_DECLARED_SECTIONS: dict[str, type[BaseModel]] = {
    "stale_management": StaleManagementConfig,
    "auto_triage": AutoTriageConfig,
    "workflow_dispatches": WorkflowDispatchConfig,
    "dependency_triggers": DependencyTriggerConfig,
    "release": ReleaseConfig,
    "reconcile": ReconcileConfig,
    "auto_merge": MergeConfig,
    "mirror": MirrorConfig,
    "notifications": NotificationConfig,
    "checks": ChecksConfig,  # SR-011
}


def _section_error_from_validation(exc: ValidationError) -> ConfigSectionError:
    """Map a Pydantic ValidationError to a ConfigSectionError naming the section."""
    errors = exc.errors()
    if not errors:
        return ConfigSectionError("config", detail=str(exc))
    loc = list(errors[0].get("loc", ()))
    section = "config"
    org_name: Optional[str] = None
    repo_name: Optional[str] = None
    for i, part in enumerate(loc):
        if part == "orgs" and i + 1 < len(loc):
            org_name = str(loc[i + 1])
        elif part == "repositories" and i + 1 < len(loc):
            repo_name = str(loc[i + 1])
    for part in loc:
        if part in _DECLARED_SECTIONS:
            section = str(part)
            break
    return ConfigSectionError(
        section,
        org_name=org_name,
        repo_name=repo_name,
        detail=str(errors[0].get("msg")),
    )


def _assert_typed_sections(
    repo_config: RepoConfig,
    org_name: str,
    repo_name: str,
) -> None:
    """Ensure every non-null declared section is a typed model, not a raw dict."""
    for section, model_type in _DECLARED_SECTIONS.items():
        value = getattr(repo_config, section)
        if value is None:
            continue
        if isinstance(value, list):
            for item in value:
                if not isinstance(item, model_type):
                    raise ConfigSectionError(
                        section,
                        org_name=org_name,
                        repo_name=repo_name,
                        detail=(
                            f"expected {model_type.__name__}, "
                            f"got {type(item).__name__}"
                        ),
                    )
            continue
        if not isinstance(value, model_type):
            raise ConfigSectionError(
                section,
                org_name=org_name,
                repo_name=repo_name,
                detail=f"expected {model_type.__name__}, got {type(value).__name__}",
            )


class OpsEngineConfig(BaseModel):
    orgs: dict[str, OrgConfig] = Field(default_factory=dict)

    @classmethod
    def load(cls, data: dict[str, Any]) -> "OpsEngineConfig":
        """Build a typed config from a raw mapping (e.g. ``yaml.safe_load``).

        A raw dict is coerced into typed section models here; a malformed
        section raises ``ConfigSectionError`` naming the section rather than a
        bare ``ValidationError``.
        """
        try:
            return cls.model_validate(data)
        except ConfigSectionError:
            raise
        except ValidationError as exc:
            raise _section_error_from_validation(exc) from exc

    def get_repo_config(self, org_name: str, repo_name: str) -> RepoConfig:
        """Returns a resolved RepoConfig merging Org defaults with Repo specifics.

        ``org_name`` is expected to be the canonical org key — the lowercase
        org handle (see :func:`canonical_org_key`). Lookup
        is resolved against the stored org keys on that lowercase basis, so a
        caller that still holds a display-cased name resolves to the same config
        instead of missing it.

        Every declared section resolves to a typed model (never a raw dict).
        A missing org, or a section holding an untyped value, raises
        ``ConfigSectionError`` naming the offending section.
        """
        org_config = self.orgs.get(org_name)
        if org_config is None:
            org_config = next(
                (v for k, v in self.orgs.items() if k.lower() == org_name.lower()),
                None,
            )
        if org_config is None:
            raise ConfigSectionError(
                "orgs",
                org_name=org_name,
                repo_name=repo_name,
                detail=f"no org named {org_name!r}",
            )
        repo_specific = org_config.repositories.get(repo_name, RepoConfig())

        resolved = RepoConfig(
            stale_management=repo_specific.stale_management or org_config.stale_management,
            auto_triage=repo_specific.auto_triage or org_config.auto_triage,
            workflow_dispatches=repo_specific.workflow_dispatches,
            dependency_triggers=repo_specific.dependency_triggers,
            github_name=repo_specific.github_name,  # no org default (repo-specific only)
            # v2: merge with org defaults
            release=repo_specific.release or org_config.release,
            reconcile=repo_specific.reconcile or org_config.reconcile,
            auto_merge=repo_specific.auto_merge or org_config.auto_merge,
            checks=repo_specific.checks,  # SR-011, repo-specific only
            sources=repo_specific.sources,  # SR-020, repo-specific only
            mirror=repo_specific.mirror,  # no org default (repo-specific only)
            notifications=repo_specific.notifications or org_config.notifications,
            destinations=repo_specific.destinations,  # no org default (repo-specific only)
            visibility_candidate_globs=repo_specific.visibility_candidate_globs,
            visibility_exceptions=repo_specific.visibility_exceptions,
            release_body_install_block=repo_specific.release_body_install_block,
            release_body_assets_line=repo_specific.release_body_assets_line,
            tracker_prefixes=repo_specific.tracker_prefixes,
            forge_hosts=repo_specific.forge_hosts,
        )
        _assert_typed_sections(resolved, org_name, repo_name)
        return resolved


def load_ops_yaml(repo_dir: Path | str) -> Optional[RepoConfig]:
    """Load a repository's Layer-3 ``.ops.yaml`` override, if present.

    ``repo_dir`` is the repository root — the directory that holds
    ``.ops.yaml``. The file carries a :class:`RepoConfig`-shaped mapping: the
    same shape as one ``repositories.<repo>`` entry of the Layer-2 org
    ``config.yml``.

    An absent file is the normal case and returns ``None`` ("no override"); the
    caller keeps the Layer-2 config unchanged. A present but malformed file
    raises :class:`OpsYamlError` naming the file — never a silent fallback to
    the Layer-2 config, because an ignored broken override is an override its
    author believes is in force.
    """
    path = Path(repo_dir) / _OPS_YAML_FILENAME
    if not path.exists():
        return None
    try:
        text = _read_config_bytes(path).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise OpsYamlError(path, detail=f"cannot read: {exc}") from exc
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise OpsYamlError(path, detail=f"invalid YAML: {exc}") from exc
    if raw is None:
        return RepoConfig()
    if not isinstance(raw, dict):
        raise OpsYamlError(
            path, detail=f"expected a mapping, got {type(raw).__name__}"
        )
    if "checks" in raw:
        raise OpsYamlError(
            path, detail="'checks' is set by the org config only, not by .ops.yaml"
        )
    if "sources" in raw:
        raise OpsYamlError(
            path, detail="'sources' is set by the org config only, not by .ops.yaml"
        )
    try:
        return RepoConfig.model_validate(
            raw, context={"defer_candidate_globs": True}
        )
    except ValidationError as exc:
        raise OpsYamlError(path, detail=str(exc)) from exc


def load_config_file(path: Path | str) -> OpsEngineConfig:
    """Load the Layer-2 org config file into a typed :class:`OpsEngineConfig`.

    The SHA-256 of the exact bytes read is recorded for
    :func:`last_config_sha256` once the file has parsed; a config that fails to
    parse is not recorded, and ``.ops.yaml`` loads never touch it.
    """
    global _last_config_sha256
    data = _read_config_bytes(Path(path))
    raw = yaml.safe_load(data.decode("utf-8"))
    config = OpsEngineConfig.load(raw if raw is not None else {})
    _last_config_sha256 = hashlib.sha256(data).hexdigest()
    return config
