# Public Surface Contract

The public surface of `ops-engine` is everything imported as a bare name from
the top-level package:

```python
from ops_engine import <name>
```

As of this contract, `ops_engine.__all__` declares 48 names. Every name is
classified below as either **contract** (consumers may rely on it) or
**internal** (exposed only because Python has no hard privacy; not a promise).

## Machine-readable declaration

The single source of truth for the classification is the `contract` field in
this table. `kind` describes the shape of the name (`class`, `typedef`, or
`function`); it records intent and is not itself versioned.

`schema` is `2`. Schema 2 adds the `methods` array: for the *methods* this
contract guarantees on its public classes, each entry records the ordered
positional-parameter names (`args`), the ordered keyword-only-parameter names
(`kwargs`), which of those parameters are *required* versus defaulted
(`required_args` / `required_kwargs`), and the method *kind* (`kind`: instance,
`classmethod`, or `staticmethod`, each sync or `async_`). `tests/test_public_surface.py`
derives these same facts from the class in source via `ast` and compares them
to this array, so a change in the parameter-NAME lists, in required-ness, or in
the method kind — with no matching declaration edit — fails CI.

That is the *whole* of what the gate checks. It does **not** gate: the
default *values*, type annotations, method *decorators* other than
`staticmethod`/`classmethod`, `*args`/`**kwargs` (none of the gated methods use
them), or the method **body**. In particular the semantic promises elsewhere in
this file — the case-sensitive double match, the check order, and the guarantee
that no network call happens before the double match — are **contract prose that
no machine check covers**; a reader who trusts CI to catch a change to those
promises is trusting something CI does not look at. The `methods` array does
**not** cover every method in the package — it covers only the
mirror-destination methods named in prose below, the ones whose semantics are
promised. Other methods on public classes are not signature-guarded here.

By the same line, a model declared `contract: true` promises the **name**, not
the **shape**. `MirrorConfig` is one of the 48 exports and is classified
`contract: true` by name only: the `methods` array above gates the
mirror-destination methods on `MirrorHandler`, not the fields of any model. A
consumer may rely on the name `MirrorConfig` remaining importable and classified
`contract`, but its fields — `github`, `visibility`, `github_name`, and the rest
— are documented in prose (here and in `config_loader.py`) and are not
machine-checked. This answers, rather than silences, the gap CFG-001 named:
field-level gating of a model's shape would be a schema change (schema 3), out
of scope for this revision.

```json
{
  "schema": 2,
  "package": "ops_engine",
  "semver": "SemVer 2.0.0",
  "exports": [
    {"name": "QueueManager",                  "kind": "class",    "contract": true},
    {"name": "QueueMetrics",                  "kind": "class",    "contract": true},
    {"name": "EventDeduplicator",             "kind": "class",    "contract": true},
    {"name": "OpsEngineConfig",               "kind": "class",    "contract": true},
    {"name": "OrgConfig",                     "kind": "class",    "contract": true},
    {"name": "RepoConfig",                    "kind": "class",    "contract": true},
    {"name": "AutoTriageConfig",              "kind": "class",    "contract": true},
    {"name": "StaleManagementConfig",         "kind": "class",    "contract": true},
    {"name": "WorkflowDispatchConfig",        "kind": "class",    "contract": true},
    {"name": "DependencyTriggerConfig",       "kind": "class",    "contract": true},
    {"name": "ReleaseConfig",                 "kind": "class",    "contract": true},
    {"name": "MergeConfig",                   "kind": "class",    "contract": true},
    {"name": "MirrorConfig",                  "kind": "class",    "contract": true},
    {"name": "Destination",                   "kind": "class",    "contract": true},
    {"name": "NotificationConfig",            "kind": "class",    "contract": true},
    {"name": "NotificationChannel",           "kind": "class",    "contract": true},
    {"name": "MigrationSourceConfig",         "kind": "class",    "contract": true},
    {"name": "MigrationTargetConfig",         "kind": "class",    "contract": true},
    {"name": "TriageHandler",                 "kind": "class",    "contract": true},
    {"name": "DependencyTriggerHandler",      "kind": "class",    "contract": true},
    {"name": "StaleManager",                  "kind": "class",    "contract": true},
    {"name": "CronDispatcher",                "kind": "class",    "contract": true},
    {"name": "ReleaseHandler",                "kind": "class",    "contract": true},
    {"name": "MergeHandler",                  "kind": "class",    "contract": true},
    {"name": "MirrorHandler",                 "kind": "class",    "contract": true},
    {"name": "NotificationHandler",           "kind": "class",    "contract": true},
    {"name": "MigrationRunner",               "kind": "class",    "contract": true},
    {"name": "MigrationSource",               "kind": "class",    "contract": true},
    {"name": "LocalDirSource",                "kind": "class",    "contract": true},
    {"name": "GitRepoSource",                 "kind": "class",    "contract": true},
    {"name": "MigrationFile",                 "kind": "class",    "contract": true},
    {"name": "CheckResult",                   "kind": "class",    "contract": true},
    {"name": "ApplyResult",                   "kind": "class",    "contract": true},
    {"name": "runner_from_config",            "kind": "function", "contract": true},
    {"name": "ChangelogParser",               "kind": "class",    "contract": true},
    {"name": "get_runtime_identity",          "kind": "function", "contract": true},
    {"name": "check_release_title",           "kind": "function", "contract": true},
    {"name": "extract_changelog_section",     "kind": "function", "contract": true},
    {"name": "check_release_notes_audience",  "kind": "function", "contract": true},
    {"name": "ReleaseTitleError",             "kind": "class",    "contract": true},
    {"name": "MissingChangelogEntryError",    "kind": "class",    "contract": true},
    {"name": "ReleaseNotesAudienceError",     "kind": "class",    "contract": true},
    {"name": "push_canonical_tag",             "kind": "function", "contract": true},
    {"name": "MirrorTagIdentity",             "kind": "class",    "contract": true},
    {"name": "MirrorTagIdentityError",        "kind": "class",    "contract": true},
    {"name": "ReconcileHandler",              "kind": "class",    "contract": true},
    {"name": "mirror_push_destinations",      "kind": "function", "contract": true},
    {"name": "push_repo_event",               "kind": "function", "contract": true}
  ],
  "methods": [
    {
      "class": "MirrorHandler",
      "module": "ops_engine.modules.mirror",
      "name": "resolve_destination",
      "kind": "staticmethod",
      "args": [],
      "required_args": [],
      "kwargs": ["config", "gh_repo_owner", "gh_repo"],
      "required_kwargs": []
    },
    {
      "class": "MirrorHandler",
      "module": "ops_engine.modules.mirror",
      "name": "prove_destination",
      "kind": "async_staticmethod",
      "args": ["destination"],
      "required_args": ["destination"],
      "kwargs": ["token", "api_base"],
      "required_kwargs": []
    },
    {
      "class": "MirrorHandler",
      "module": "ops_engine.modules.mirror",
      "name": "push_event",
      "kind": "async_staticmethod",
      "args": ["event", "destinations"],
      "required_args": ["event", "destinations"],
      "kwargs": ["repo_dir", "runner", "audit", "candidate_globs", "visibility_exceptions", "credentials"],
      "required_kwargs": ["repo_dir"]
    },
    {
      "class": "MirrorHandler",
      "module": "ops_engine.modules.mirror",
      "name": "sync_state",
      "kind": "async_staticmethod",
      "args": ["canonical_url", "destinations"],
      "required_args": ["canonical_url", "destinations"],
      "kwargs": ["runner", "audit", "workdir", "candidate_globs", "visibility_exceptions", "credentials"],
      "required_kwargs": []
    },
    {
      "class": "MirrorHandler",
      "module": "ops_engine.modules.mirror",
      "name": "sweep_deleted_refs",
      "kind": "async_staticmethod",
      "args": ["canonical_url", "destinations"],
      "required_args": ["canonical_url", "destinations"],
      "kwargs": ["runner", "audit", "workdir", "credentials"],
      "required_kwargs": []
    },
    {
      "class": "ReconcileHandler",
      "module": "ops_engine.modules.reconcile",
      "name": "measure_drift",
      "kind": "async_staticmethod",
      "args": ["primary", "primary_repo", "mirror", "mirror_repo"],
      "required_args": ["primary", "primary_repo", "mirror", "mirror_repo"],
      "kwargs": [],
      "required_kwargs": []
    },
    {
      "class": "ReconcileHandler",
      "module": "ops_engine.modules.reconcile",
      "name": "reconcile_mirror",
      "kind": "async_staticmethod",
      "args": ["primary", "primary_repo", "mirror", "mirror_repo", "canonical_url", "destinations"],
      "required_args": ["primary", "primary_repo", "mirror", "mirror_repo", "canonical_url", "destinations"],
      "kwargs": ["runner", "audit", "workdir", "measure_destinations", "candidate_globs", "credentials"],
      "required_kwargs": []
    }
  ],
  "fields": [
    {
      "class": "RepoConfig",
      "module": "ops_engine.config_loader",
      "name": "visibility_candidate_globs",
      "type": "list[str]",
      "default": "[]"
    },
    {
      "class": "RepoConfig",
      "module": "ops_engine.config_loader",
      "name": "visibility_exceptions",
      "type": "list[VisibilityException]",
      "default": "[]"
    },
    {
      "class": "Destination",
      "module": "ops_engine.config_loader",
      "name": "host",
      "type": "str",
      "default": "\"\""
    },
    {
      "class": "RepoConfig",
      "module": "ops_engine.config_loader",
      "name": "release_body_install_block",
      "type": "str",
      "default": "\"\""
    },
    {
      "class": "RepoConfig",
      "module": "ops_engine.config_loader",
      "name": "release_body_assets_line",
      "type": "str",
      "default": "\"\""
    }
  ]
}
```

Every name in `ops_engine.__all__` is classified `contract`. There are
currently **no internal names** in `__all__`; the internal surface lives in
submodules (`ops_engine.adapters.*`, `ops_engine.core.*`,
`ops_engine.modules.*`, `ops_engine.utils.*`) and is **not** covered by this
contract. In particular:

- `ForgeAdapter`, `GithubAdapter`, `ForgejoAdapter` (in
  `ops_engine.adapters.*`) are **internal** even though `README.md` shows them
  in layover examples — they are imported from their submodule paths, not from
  the top-level package, and are therefore not part of the guaranteed public
  surface.
- The module-side loader `ops_engine.config_loader` is **internal** to this
  dispatch and may not be modified or promised by it.

## Runtime identity

`get_runtime_identity` (a `contract` name above) is the function
`ops_engine.runtime_identity.runtime_identity`, exported under a different name
so that it does not collide with its module's name.

```python
get_runtime_identity() -> RuntimeIdentity
```

It takes **no parameters**. It returns the running ops-engine version and the
SHA-256 of the Layer-2 `config.yml` bytes the config loader loaded; a value
that cannot be determined is the string `"unknown"`, and the call never raises.
The `RuntimeIdentity` return type is not itself a promised name.

## Mirror push, state sync, sweep and reconcile (OE-037)

`ReconcileHandler` (a `contract` name above) is the class
`ops_engine.modules.reconcile.ReconcileHandler`; `MirrorHandler` was already
promised. Five of their methods are declared in the `methods` array of the
declaration block with their parameters, and three configuration fields in its
`fields` array. All five methods are `async` static methods.

```python
MirrorHandler.push_event(event, destinations, *, repo_dir, runner=None, audit=None, candidate_globs=None, visibility_exceptions=None, credentials=None) -> list[str]
MirrorHandler.sync_state(canonical_url, destinations, *, runner=None, audit=None, workdir=None, candidate_globs=None, visibility_exceptions=None, credentials=None) -> list[str]
MirrorHandler.sweep_deleted_refs(canonical_url, destinations, *, runner=None, audit=None, workdir=None, credentials=None) -> list[str]
ReconcileHandler.measure_drift(primary, primary_repo, mirror, mirror_repo) -> DriftReport
ReconcileHandler.reconcile_mirror(primary, primary_repo, mirror, mirror_repo, canonical_url, destinations, *, runner=None, audit=None, workdir=None, measure_destinations=None, candidate_globs=None, credentials=None) -> DriftReport
```

`push_event` pushes exactly the ref a push event names to every `mirror`
destination; `sync_state` pushes every canonical head and tag from a fresh
clone and never deletes; `sweep_deleted_refs` deletes mirror refs that no
longer exist on the canonical side, and only when called; `measure_drift`
compares heads and tags of both forges read-only; `reconcile_mirror` measures,
state-syncs when behind, and measures again. The first three return the audit
lines of the call. `candidate_globs` are the path globs the visibility gate
judges on a public destination.

`visibility_exceptions` are `(path, blob)` pairs the gate excuses. A pair
excuses candidate content only when it names BOTH that path and the exact
object id stored there: the same path at another blob, and the same blob at
another path, are still refused (P36-001). The refusal line names each offence
as `offending=<commit>:<path>@<blob>`.

```python
RepoConfig.visibility_candidate_globs: list[str] = []
RepoConfig.visibility_exceptions: list[VisibilityException] = []
Destination.host: str = ""
```

`visibility_candidate_globs` are the adopter's own path globs that may carry
planning substrate. The engine carries **no default** globs: a repository with
a public mirror destination that declares none is refused at configuration
load. `visibility_exceptions` are the adopter's exact `(path, blob)` pairs the
gate excuses, each a full lowercase hexadecimal object id; the engine carries
none, so the list is empty by default and a malformed entry is refused at
configuration load. `Destination.host` is the remote host of a destination;
empty means the default host of its forge (`github` and `gitlab` have one). A `mirror`
destination on any other forge must declare `host`, or the configuration is
refused at load.

## Release gates

`check_release_title`, `extract_changelog_section`,
`check_release_notes_audience` and the three errors `ReleaseTitleError`,
`MissingChangelogEntryError`, `ReleaseNotesAudienceError` (all `contract`
names above) are the functions and errors of
`ops_engine.modules.release_gates`, exported under names that differ from
their module's name. Each gate refuses with its named error; each error is a
`ValueError`.

The module imports only the standard library, so a release runner without
`yaml` and `pydantic` loads it by its path
(`src/ops_engine/modules/release_gates.py`) instead of importing the package.

```python
check_release_title(tag_name, name_template=None, prefix=None) -> str
```

`tag_name` is the tag being released. Exactly one of `name_template` (it
contains `{tag_name}` once) or `prefix` (rendered as `"<prefix> <tag_name>"`)
names the title form; neither or both is refused. It returns the rendered
title when `tag_name` is `vX.Y.Z` or the prerelease form `vX.Y.Z-rcN`
(lowercase `rc`, at least one digit), and raises `ReleaseTitleError` naming the
title otherwise.

```python
extract_changelog_section(changelog, tag_name) -> str
```

`changelog` is the text of `CHANGELOG.md`; `tag_name` may carry the leading
`v`. It returns the notes of that version's section and raises
`MissingChangelogEntryError` when the section is absent or its body is empty.

```python
check_release_notes_audience(notes, ticket_prefixes=None) -> None
```

`ticket_prefixes` are the organisation's own tracker prefixes, each one
uppercase `[A-Z]{2,5}` token. It raises `ReleaseNotesAudienceError`, quoting
each token and its line, when `notes` holds `PREFIX-<digits>` for a declared
prefix. A prefix that is not an uppercase 2-5 letter token is refused the same
way, never skipped. With no prefixes it refuses nothing: the engine carries no
organisation vocabulary.

## Mirror tag identity

`push_canonical_tag`, `MirrorTagIdentity` and `MirrorTagIdentityError` (all
`contract` names above) are the function, result and error of
`ops_engine.modules.tag_identity`, exported under names that differ from their
module's name.

```python
async push_canonical_tag(repo_dir, tag_name, canonical_url, canonical_token, mirror_remote, runner=None) -> MirrorTagIdentity
```

It reads the canonical tag's object and peel from `canonical_url` with
`canonical_token` (`git ls-remote`, never the local clone), restores the local
ref `refs/tags/<tag_name>` in `repo_dir` to that object, reads the tag on
`mirror_remote`, pushes the object (`<sha>:refs/tags/<tag_name>`) there, and
reads the mirror back, comparing object and peel. **An existing mirror tag is
never moved to another commit.** The push carries
`--force-with-lease=refs/tags/<tag_name>:<object read>` and never `--force`: an
absent tag must still be absent; a tag that peels to the canonical commit has
its object replaced (a lightweight tag by the annotated one) only while it still
holds the object read; a tag on another commit is refused with
`MirrorTagExistsError`, naming both objects, and nothing is pushed. A mirror
that cannot be read is refused with `MirrorPushError`. An annotated canonical tag arrives as the same
annotated object on the mirror, never as a lightweight tag; a lightweight
canonical tag stays lightweight. `mirror_remote` is used token-free; the mirror credential (`mirror_token`)
travels through the environment (GIT_CONFIG_COUNT / http.extraHeader), never
in the URL or argv (P36-002). `runner` is
`await runner(argv, cwd) -> (exit_code, output)` and defaults to real git.

`MirrorTagIdentity` carries `tag_name`, `object`, `peel` and `annotated`. Every
refusal raises a subclass of `MirrorTagIdentityError` (a `RuntimeError`) whose
message names the refusal and the credential-free URL; a credential is never
formatted into a message. Nothing is pushed before the canonical identity is
established. The module imports only the standard library.

## One release path

A tag becomes a release through one path and one publication function. The
webhook handler (`ReleaseHandler.process_event` on a tag push) and the tag
workflow (`.forgejo/workflows/forgejo-release.yml`) both publish through
`ReleaseHandler.publish_release`; neither carries a publication of its own. Both
run the three release gates above before it: the title and the CHANGELOG section
through `check_release_title` and `extract_changelog_section`, and the audience
through `check_release_notes_audience` (the workflow reaches the last one by
`scripts/release_notes_audience_gate.py`, which delegates to it). The release
reconcile below publishes through the webhook handler's path, so it too is not a
second way to release.

`ReleaseHandler.publish_release` is described under *Release publication to every
destination (ADP-003)*. On the webhook path the order is fixed: the gates, the
destinations read from `.ops.yaml` at the tag (a repository with no `release`
destination is refused), the body composed from the per-repository declaration
in `.ops.yaml` (the install block and assets line), the audience gate on the
final body, the mirror tag identity (`push_canonical_tag`), then
`publish_release` with `release_body=` carrying the composed body. A refusal in
any step before the identity step happens before a tag is pushed or a release
object exists. A tag push handed to `ReleaseHandler.process_event` without a
`ReleaseContext` is refused by name (`MissingReleaseContextError`).

The title form is `ReleaseConfig.name_template` (`release.name_template`,
default `null`). It is declared on the same model that carries a layover
`config.yml` release block and a repository `.ops.yaml` release block, so both
declarations are read instead of dropped as an unknown key. The webhook path
resolves it after the `.ops.yaml` read and before the CHANGELOG section is
extracted, in this order: the `name_template` of the `ReleaseContext` (the
workflow's `NAME_TEMPLATE`), the repository's own release block at the tag, the
layover's release block, and the derived default `{repo_name} {tag_name}`. The
resolved template is rendered around the tag and gated by `check_release_title`
under the same name; a refusal names the repository whose release block declared
the template, and the other repositories of the same run keep running. Without a
configured template the release keeps the derived default.

## Release assets declaration

`release.assets` (`ReleaseConfig.assets`, an optional key, default absent) is a
repository's declaration of the artifacts a release must carry. It is
**additive and optional**: an absent key, a YAML `null`, and the bare string
`none` the layover writes all mean "no required assets", so a config that does
not declare it behaves exactly as before. An explicit `none`/`null` is still a
declaration: in a Layer-3 `.ops.yaml` it clears a Layer-2 `assets` list instead
of leaving it in force. The key is not a `model_fields`
entry — it is read and validated as it is parsed, and exposed through
`ReleaseConfig.assets`, which is `None` or a sequence of declarations.

A declaration is a mapping with a required `type`, one of
`github_release_zip`, `github_release_tarball`, `ghcr_image` and
`capacium_exchange`. `github_release_*`, `ghcr_image` and any other type
require `name`; `capacium_exchange` requires `via` (the workflow step that
publishes it) instead. `frameworks` is an optional list for the types that
fan out over a matrix. Any other key inside a declaration is refused: a typo
is a refusal, never a silently ignored key.

The declarations belong to the release block, so they take part in the layer
merge as that block's value: a Layer-3 `.ops.yaml` that declares
`release.assets` makes the resolved config carry those declarations, replacing
the Layer-2 release block whole. An unknown type, a declaration missing the key
its type requires, an unknown key inside a declaration, or an `assets` value
that is neither a list nor `none`/`null` is refused. From a `.ops.yaml` the
refusal is `OpsYamlError` naming the `.ops.yaml` file; from the layover
`config.yml` it is `ConfigSectionError` naming the `release` section. In both
cases the detail names `release.assets` and the offending entry.

The change is a **minor** bump: it adds an optional key to a previously-sealed
config model and removes nothing, so a consumer pinned to the current version
is unaffected until it chooses to read the key.

## Release attach CLI

`ops-engine-release-attach` is the one command a repository workflow runs after
its build (`console_scripts` entry point in `pyproject.toml`, module
`ops_engine.release_attach`). It takes a tag and an artifact directory and, for
every declared release destination, finds or creates the release, converges it
(REA-012), attaches the files (REA-013) and verifies the declared asset set by
reading the release back (REA-014). Each destination is resolved from the same
Layer-2 + `.ops.yaml` merge the engine uses, and each supplies its own
credential: the runner populates only the variables it holds, and a destination
whose variable is absent fails by name. A GitHub runner therefore needs no
Forgejo credential; it passes a token for its GitHub destination and selects
that destination with `--destination`.

```text
ops-engine-release-attach [--config config.yml] --repo org/name --tag v1.2.3 \
    --artifacts dist [--repo-dir .] [--name-template T] \
    [--notes-file F] [--body-file F] [--ticket-prefix P ...] \
    [--destination FORGE:REPO ...]
```

`--destination FORGE:REPO` (repeatable) narrows a run to the named declared
destinations, in the form the report's `destination` field uses
(`forge:owner/name`, matching a destination declared in `.ops.yaml`). Only the
selected destinations are resolved, credentialed, published to and verified;
an unselected destination is never contacted. A selector that names no declared
destination is a usage error that exits `2` and names both the selector and the
declared labels. Without the option every declared destination is used exactly
as before.

On a GitHub runner the walkthrough below applies: the built-in
`secrets.GITHUB_TOKEN` is passed as `GH_MIRROR_TOKEN` (the variable the GitHub
destination declares), the job grants `contents: write` so the token may create
the release and upload assets, and `--destination` selects only the GitHub
destination. No Forgejo variable is set, so no Forgejo credential reaches the
runner.

```yaml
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
          ops-engine-release-attach --repo org/name --tag "$GITHUB_REF_NAME" \
            --artifacts dist --repo-dir . \
            --destination github:org/name
```

`--config` is optional. Without it the command builds the minimal Layer-2
stand-in the engine needs — one repository entry named by `--repo` — and the
repository's own `.ops.yaml` in `--repo-dir` supplies the destinations, the
release block and `release.assets`. A product repository therefore publishes
from the same declaration the engine reads, without shipping or inventing an
org `config.yml` that would drift from the layover's release block. With
`--config` the command reads that Layer-2 file first and merges the Layer-3
`.ops.yaml` over it, exactly as before. The command writes nothing of its own:
it is a wire around `ReleaseHandler.publish_release`, which remains the one
publication function (*One release path*).

The credentials come from the environment variables each destination declares
(`credential_variable`); the runner populates the ones it holds. `--repo-dir`
is the repository root holding `.ops.yaml`; it is always passed to the engine,
so `release.assets` is read and verified.

**No notes source leaves an existing body alone (RA-004).** A run that supplies
no notes source — no `--notes-file`, no `--body-file`, no `--changelog-url` and
no `forge_hosts` in `.ops.yaml` — has nothing to compare an existing release's
body against, so it does not compare it: an existing body is **left untouched**
(byte-identical to whatever the destination already carries, such as the body a
layover composed with its CHANGELOG link), the declared files still missing are
uploaded, and the run exits `0`. An absent release is still created by such a
GitHub-only attach. With a notes source (any of those four inputs) the body
comparison and the refusal for a differing body stand (§ *Effect on existing
releases*): the destination fails and nothing is written.

**A selected destination requires only the pieces its manifest assigns to it
(RA-005).** `--destination` narrows which destinations run; it does not widen
what each one is asked for. A destination requires the `release.manifest`
pieces whose `destinations` name it — a piece the manifest assigns to another
destination (such as a Forgejo-built ZIP assigned to `forgejo:org/name`, or a
GitHub-built wheel assigned to `github:org/name`) is neither demanded nor read
back on the selected one, so a GitHub-alone run is not failed by a piece that
belongs on Forgejo and vice versa. A declared `release.assets` file that the
manifest does **not** name at all keeps its REA-014 rule: it is still required
on every destination that reads its release back. The narrowing is applied
only to a run that carries `--destination`; without it every declared
destination is judged exactly as before, and the report schema is unchanged.

**Report schema v1** (`ops-engine-release-attach-report/v1`) is printed to
stdout as JSON, one run per invocation:

```json
{
  "schema": "ops-engine-release-attach-report/v1",
  "repo": "org/name",
  "tag_name": "v1.2.3",
  "ok": true,
  "exit_code": 0,
  "destinations": [
    {
      "destination": "forgejo:org/name",
      "outcome": "published",
      "verified": ["name-1.2.3.whl sha256:<hex>", "SHA256SUMS sha256:<hex>"],
      "failure": null,
      "pulled": ["ops-engine-tool-1.2.3-linux-amd64.tar.gz"],
      "free_space": 21474836480,
      "pending": [
        {"name": "ops-engine-tool-1.2.3-windows-amd64.zip",
         "producer": "github", "since": "2026-11-20T08:00:00+00:00"}
      ]
    }
  ]
}
```

`destinations` has one entry per destination the run touched, in the engine's
order. `outcome` is one of `published`, `converged`, `skipped`, `up-to-date`,
`rc-skipped`, `verified` or `failed`. `verified` lists each declared
release-object file found on read-back with the build's own SHA-256 (empty when
the repository declares none). `failure` is `null` on success and otherwise
names the destination and the failing file(s). The schema is **additive**: new
keys may appear; existing keys keep their meaning.

Three per-destination keys carry the REA-016/REA-017 decidable evidence:

- `pulled` — the file **names** of the GitHub-produced assets this run pulled
  into the Forgejo release (REA-017; empty when the switch is off or nothing
  was pulled). The digest of each pulled file is in `verified`.
- `free_space` — the Forgejo host's free-space reading as an **integer byte
  count**, or the string `unavailable: <reason>` when no reading could be made
  (for example `unavailable: no source declared`). It is **never `null`**: a
  missing reading is named evidence, not a hole, and it never changes the
  destination's outcome.
- `pending` — the manifest pieces still on their way (REA-016), each as
  `{"name", "producer", "since"}`. A pending piece is inside its deadline and
  is not a failure; an empty list means nothing is owed.

Two defect fixes from the REA-014 review ride in this change:
`body_states` records `failed: <detail>` for a destination that failed
verification (it no longer keeps its pre-verification state), and the
judgement's earlier audit line for that destination (`result=skipped`,
`incomplete`, `supplemented`) is superseded, so one destination carries one
audit line.

Exit codes (this is the promise; a consumer reads `exit_code` in the report for
the same value):

| Code | Meaning |
| ---- | ------- |
| 0 | Every destination is done: published, converged, already equal or verified. |
| 1 | At least one destination failed by name; `failure` names the file and the destination. |
| 2 | The run could not start: an unreadable config, a missing artifact directory, no `--config` and a `.ops.yaml` in `--repo-dir` that is absent, malformed, or declares no destination (the error names the file), or an error that escaped the engine. The report is still JSON, with `error` set and `destinations` empty. |

## Release reconcile entry point

`ReconcileHandler.reconcile_release_tags` (`ReconcileHandler` is a `contract`
name above) publishes the releases that are missing for tags that exist. It is
an `async` static method.

```python
ReconcileHandler.reconcile_release_tags(adapter, repo, release_config, context, reconcile_config=None, commit_date=None) -> ReleaseReconcileReport
```

Each tag of `repo` that matches `release_config.tag_pattern` is compared with the
release objects on **every** `release` destination; a tag missing on at least one
goes through the path in *One release path* (`skip_existing`, so a destination
that already holds the release is left alone). A tag that is refused or fails is
recorded in the report's `failed` and the other tags still run; the report also
carries `published` and `up_to_date`. The mirror state sync is never called.

The switch is `ReleaseConfig.reconcile` (`release.reconcile`, default `true`): a
repository whose `release.enabled` or `release.reconcile` is false is not read.
`ReconcileConfig.since` (`reconcile.since`) is a tag name or an ISO date
(`YYYY-MM-DD`) and is **required**: only tags at or after it are considered, and
a call without it raises `ReconcileSinceError` naming `reconcile.since` before
any forge call. A date is compared with `commit_date(repo, sha)`, which a caller
that passes a date must supply. `ReleaseReconcileReport` and
`ReconcileSinceError` are not themselves promised names.

## Unpromised names

A name is **promised** only if it appears in the machine-readable declaration
above. A name **absent** from that declaration is **unpromised**: it carries no
guarantee, however it happens to be reachable. For example, importing a
submodule as a bare name (`from ops_engine import config_loader`) succeeds at
runtime because Python resolves the submodule, but `config_loader` is absent
from the declaration and is therefore unpromised. The same holds for the other
submodule names reachable as bare names — `adapters`, `core`, `modules`, and
`utils` — and for the adapter classes `ForgeAdapter`, `GithubAdapter`, and
`ForgejoAdapter`.

A consumer may rely on a name only when it is both listed in
`ops_engine.__all__` and classified `contract` here. Anything else is
unpromised and may change or vanish in a minor bump.

## What a version bump may change

Versioning follows [Semantic Versioning 2.0.0](https://semver.org/). Applied
to this public surface:

- A **major** bump may change any contract, in any direction: rename or remove
  a `contract` name, move a public name into a submodule, add a required
  parameter, remove a constructor argument, narrow an accepted type, or change
  a default that an existing consumer relies on.
- A **minor** bump may change the internal surface freely, and may extend the
  contract **additively only**: add a new `contract` name, add a new
  (keyword, optional-before-positional-safe) parameter with a backwards
  compatible default, add a field to a previously-sealed config model, or add
  a new optional method to a public class. A minor bump may **not** remove,
  rename, or otherwise break any existing `contract` name, nor change the type
  of an existing parameter, field, or return value.

## Mirror destination resolution (OME-012)

`MirrorHandler` (a `contract` name above) gains two additive methods that
together form the mirror-destination resolution contract. They are additive
methods on an existing public class, so they do not change the exports table
above; a consumer that pins the current version is unaffected until it chooses
to call them.

The mirror destination is resolved from **two** sources in a fixed precedence,
listed first to last:

1. **Config (primary).** `MirrorConfig.github` (declared by CFG-001) is the
   Layer-2 destination — a single `owner/name` string written by the layover
   config. When non-empty it resolves the destination verbatim; its owner is
   its own prefix. On success `source` is `"config"`.
2. **Variables (deprecated override).** The two Actions variables below are
   consulted only when the config carried no destination. On success `source`
   is `"double match"`.

**Precedence: the config wins.** When both a non-empty `config.github` and the
variables are supplied, `config.github` is used. The variables are deprecated
(removed in 4.0.0, DEC-003), and a stale variable must not silently override a
correct config — otherwise the mapping would still live in the variable store
this feature exists to retire.

The deprecated variable path resolves from **two** Actions variables — the two
halves of one contract, not two sources of one value:

- `GH_REPO_OWNER` — **ORG scope**, the GitHub owner that owns the mirror
  (e.g. `Capacium`).
- `GH_REPO` — **REPO scope**, the full `owner/repo` destination
  (e.g. `Capacium/capacium`).

**Both are required** on the variable path. There is no precedence between them
and no fallback: an unset variable is a hard refusal, never a computed
candidate.

- `MirrorHandler.resolve_destination(*, config, gh_repo_owner, gh_repo)`
  resolves the destination. It refuses — before any network call — in this
  order: the config path is tried first (`config.github` non-empty), then the
  variable path: `gh_repo_owner` unset (naming the ORG-scope variable),
  `gh_repo` unset (naming the REPO-scope variable), then a **case-sensitive
  double match**: `gh_repo`'s owner prefix must equal `gh_repo_owner` exactly
  (no lower/title/slug; owner and destination are used verbatim,
  whitespace-stripped only). The config destination is likewise used verbatim
  and case-sensitively — the awkward corpus (`elementeer`, `fusionAIze`,
  `Veeona-AI`) resolves exactly, never re-cased. On success `source` is
  `"config"` (config path) or `"double match"` (variable path).

- `MirrorHandler.prove_destination(destination, *, token, api_base)` proves the
  destination with two independent proofs before any push: **EXISTS**
  (`git ls-remote` proves the repository exists and is readable) and
  **IS OURS** (the repository's `permissions.push` for the authenticated token
  is true — reachability is not ownership). Neither proof creates a repository
  under any outcome.

The methods above implement the deployed preflight guard — the
"Preflight — resolve, double-match, verify, and vouch for the destination" step
of the canonical `.forgejo/workflows/mirror.yml` — which is the source of truth
for this contract. The check order matches it exactly: presence, double match,
existence, then permission.

`MirrorDestinationResolution` and `MirrorDestinationError` are names in the
internal submodule `ops_engine.modules.mirror` and are therefore unpromised by
this contract, exactly like the other submodule names. The promised surface is
the two methods on `MirrorHandler`; the exception a layover must handle is
`ops_engine.modules.mirror.MirrorDestinationError`.

## Destination model (DST-001)

`Destination` (a `contract` name above) is the canonical form a repository
publishes its destinations in. The forge is a **value**, not a key name:

```yaml
destinations:
  - forge: github        # github | forgejo | gitlab | local
    repo: LangeVC/ops-engine
    role: mirror         # mirror | release | replica
    visibility: public
```

`Destination` fields: `forge` (the forge, default ``"github"``), `repo` (the
``owner/name`` or forge-specific destination string, required), `role`
(``"mirror"`` | ``"release"`` | ``"replica"``, default ``"mirror"``), and
`visibility` (``"public"`` | ``"private"`` | ``""``). `RepoConfig.destinations`
holds the list, and `RepoConfig.resolve_destinations()` returns it with the
deprecated mirror aliases folded in.

The three measured mirror shapes migrate as follows:

- **`mirror.github` + `mirror.visibility`** (lvc-ops) — resolves to one
  `Destination(forge="github", repo=<github>, role="mirror", visibility=<visibility>)`.
- **`mirror_url` + `primary_forge`** (elementeer-ops, skillweave-ops) — resolves
  to one `Destination(forge=<primary_forge>, repo=<mirror_url>, role="mirror")`.
- **absent `mirror` section** (capacium-ops, fusionaize-ops) — resolves to an
  empty list: the deliberate "unmirrored" case, not an error.

The deprecated aliases `mirror.github`, `mirror.visibility`, `mirror_url` and
`mirror.primary_forge` remain on `MirrorConfig` only as aliases. Resolving any
non-empty alias through `resolve_destinations()` emits a `DeprecationWarning`
naming the removal version (4.0.0, DEC-003). `resolve_destinations` is an
instance method on `RepoConfig`; it is not a network call and holds no
organisation knowledge, deferring to DST-003's forge-neutral `resolve_destinations`
entry point for the pure resolver (see "Destination resolver (DST-003)" below).

## Layer 3 — `.ops.yaml` (DST-002)

Layer 3 is a per-repository override file named `.ops.yaml`, living at the
repository root. It carries a `RepoConfig`-shaped mapping — the same shape as
one `repositories.<repo>` entry of the Layer-2 org `config.yml`.

`load_ops_yaml(repo_dir)` reads it. The loader and `OpsYamlError` live in the
unpromised submodule `ops_engine.config_loader`; neither is added to the public
surface above, so neither is a `contract` name in the machine-readable
declaration.

**Precedence — Layer 3 overrides Layer 2, field by field.** For each top-level
`RepoConfig` field the `.ops.yaml` explicitly sets, the Layer-3 value wins; a
field it leaves unset keeps the Layer-2 value.

**A Layer-3 list REPLACES the Layer-2 list, never extends it.** This is true
for `destinations`, `workflow_dispatches` and `dependency_triggers`. The reason
is that a list field is a source of truth for a *set* the repo has, not an
accumulator: extension would make the resolved set the union of two files, which
a reader cannot compute without holding both files in hand, and would silently
carry a Layer-2 destination the repo author believed they had overridden away.
Replacement keeps every field equal to exactly what its most-local declaration
stated. This decision is sealed by
`tests/test_layer3_overrides.py::test_layer3_list_replaces_layer2`, which fails
if the replace-vs-extend behaviour changes.

**An absent `.ops.yaml` is the normal case.** `load_ops_yaml` returns `None`;
the caller keeps the Layer-2 config unchanged. Most repositories carry no
Layer-3 file.

**A malformed `.ops.yaml` is a named refusal, never a silent fallback.**
`load_ops_yaml` raises `OpsYamlError` naming the exact file. A silent fallback
to Layer 2 is forbidden because an author who wrote a broken override must be
told, not left believing the override is in force.

`RepoConfig.merge_layer3(layer3)` applies a loaded Layer-3 `RepoConfig` over a
Layer-2 one, implementing the precedence above.

### Release destination as a committed file (ADP-008)

`load_ops_yaml` has exactly one consumer and that consumer is the release
workflow: `.forgejo/workflows/forgejo-release.yml` reads the committed `.ops.yaml`
at the repository root and resolves **both** the canonical Forgejo destination
and the mirror from it. No destination, forge repository, or API host is a
literal in the workflow layer, and no `vars.*` Actions variable is read. This
reverses the `vars.RELEASE_DESTINATIONS` regression (ADP-004), which moved the
destination out of the config layer into one CI system's variable store, against
the standing operator decision LVC-247/248 exists to implement.

The dangerous half of that regression — an unset variable resolving to `[]` and
a release publishing to the canonical forge only while reporting success — is
closed by named refusal in the workflow: a **missing** `.ops.yaml` is refused as
`MissingOpsYamlError`, an **empty** destinations list as
`MissingReleaseDestinationsError`, and a **malformed** file already refuses as
`OpsYamlError` from `load_ops_yaml` itself. None of these exits zero. The names
are workflow-layer strings, not new public surface: `load_ops_yaml`,
`OpsYamlError`, and `RepoConfig` remain the unpromised-but-documented names of
`ops_engine.config_loader` described above.

The **git mirror** is the other consumer of that same destination list, and it
was the next place to bypass the config layer. A mirror's push remote is a
destination like any release target, so it is read from the committed `.ops.yaml`
and never restated as a literal in the workflow layer. `.forgejo/workflows/mirror.yml`
resolves the github destination (`destinations` entries whose `forge` is
`github`) out of `.ops.yaml` and constructs its push remote from that value plus
the `GH_MIRROR_TOKEN` secret; a missing github destination is a named refusal
(`MirrorDestinationBoundaryError`), never a silent Forgejo-only mirror. The
resolver is a strict line-scan that reads only the rigid `destinations` list the
committed `.ops.yaml` declares; it does not parse YAML (REL-006/REL-010 keep
yaml and pydantic off this bare runner). It strips scalar quoting around a value
— `repo: "org/repo"` resolves to `org/repo` exactly as `load_ops_yaml` does —
and refuses by name any value still carrying syntax it cannot parse (an inline
comment), rather than emit raw bytes (quotes, a comment) into a push remote.
That refusal-first property is what keeps a file the real loader accepts AND
this scanner does not misread from silently choosing a remote a reviewer never
saw.

### The mirror tag is pushed, not invented (REL-020)

The GitHub release API's `POST /repos/{repo}/releases` accepts a `tag_name` and,
when that tag does not yet exist on the mirror, **creates it at the mirror's
default-branch head at that moment** — the mirror tag then points at a commit
this repository never tagged. The bug is a race, not a wrong tag: `mirror.yml`
already pushes the canonical tag ref, but it runs on its own schedule and
the release step can publish first. v3.4.0's mirror tag landed on the commit
whose `pyproject` read 3.3.0; a real `pip install` from that tag delivered
3.4.0's release name and 3.3.0's code.

The never-moved rule of `push_canonical_tag` (see "Mirror tag identity") and of
the engine's mirror pushes does **not** cover the two workflow files of this
repository: the step below and `mirror.yml` still push the tag with `--force`,
so they can move an existing mirror tag.

The release workflow closes the race itself, in the `Create Release` step of
`.forgejo/workflows/forgejo-release.yml`, with two real-git operations (run via
`subprocess`, so no forge API decides where the tag points):

1. **Push first.** Before the engine publishes, the canonical tag object is
   fetched from the canonical forge (the checkout stores an annotated tag as a
   lightweight ref) and pushed onto the mirror under a lease, never with
   `--force` — the same object the mirror workflow pushes. The API's `create_release` then finds the tag already
   present and uses its real target; it never gets the chance to invent one.
   The tag follows the rule of `push_canonical_tag`: an absent mirror tag is
   created, a mirror tag on the same commit is replaced under
   `--force-with-lease` on the object read (a lightweight copy by the annotated
   object), and a mirror tag on another commit is never moved. The step also
   refuses, before any push, when the fetch of the tag fails or when the tag no
   longer resolves to the commit that triggered the run. Every refusal exits
   non-zero and prints one `mirror-refused ref=… dest=… sha=… mirror=…
   reason=tag-exists|tag-fetch-failed|tag-source-moved|destination-unreadable`
   line.
2. **Verify after.** Once publication completes, the tag is peeled to its commit
   on *both* forges — `git rev-parse refs/tags/<tag>^{}` on the canonical side,
   and `git ls-remote <mirror> refs/tags/<tag>` plus `refs/tags/<tag>^{}` on the
   mirror (the peeled form names the commit for an annotated tag; for a
   lightweight tag the bare ref already is the commit). A mismatch is refused by
   name as `MirrorTagDriftError` with a non-zero exit, so a mirror tag that does
   not target the canonical commit fails the run instead of shipping a release
   whose tag resolves to different code than its version claims.

The mirror destination the push and verify reach is the `github` entry of the
committed `.ops.yaml`, resolved through `load_ops_yaml` — the same config layer
ADP-008 moved the release destination into. `github.com` appears only as the
forge host; the repository value never recurs as a literal, so the destination
boundary (ADP-009) still refuses nothing and still passes.

### Destination boundary (ADP-009)

The destination must come from the config layer; this section fixes *where a
workflow under `.forgejo/` may and may not take it from*. These two shapes are
refused, because each took a destination out of the config layer and back into a
place a person edits without a review or a single source of truth:

- **a user-defined CI variable as a destination.** `vars.<NAME>` is the CI
  system's repo-/org-level *variable store* — user-managed, unreviewed data. A
  destination rendered into `vars.RELEASE_DESTINATIONS` and read back out (the
  pre-ADP-008 regression, ADP-004) carried the destination exactly there.
- **a hardcoded repository or API host.** A destination a release or mirror
  reaches is named by value instead of read from `.ops.yaml`. The gate refuses
  the forged-destination literal shapes the workflows carry:
  - `HOST/OWNER/REPO[.git]` in an `http(s)://` remote or URL;
  - the scp git remote `git@HOST:OWNER/REPO[.git]`;
  - a forge API host (`api.github.com`, `uploads.github.com`) named by value —
    the forge identity half of a split destination, which the pre-ADP-004
    release workflow set as `GH_API` and concatenated with `GH_REPO` into its
    request. The register is refused at its host, because the OWNER/REPO half
    travels beside it and no single line carries both.
  The pre-ADP-008 release workflow reached for the Actions variable; the mirror
  workflow hardcoded `github.com/LangeVC/ops-engine` as its push remote; the
  pre-ADP-004 workflow hardcoded `api.github.com` + `LangeVC/ops-engine`. All
  are the shape refused here.

What is **not** refused, because it is not in either shape:

- **Secrets are not destinations.** `secrets.<NAME>` carries a *credential* (a
  token), never the repository it authenticates to. The token stays in the
  credential store; only the repository it pushes to moves into the config
  layer. Refusing `secrets.GH_MIRROR_TOKEN` would be refusing nothing to do with
  a destination and would be switched off within a fortnight.
- **Forgejo-provided event context is not a user variable store.**
  `github.repository`, `github.ref_name`, `github.server_url` identify the run
  the runner was given; they are the *event*, not user-managed variables, and a
  destination workflow is allowed to read them. The distinction this line draws
  is deliberately between `secrets.*`/`github.*` (permitted inputs) and
  `vars.*` (the user variable store a destination must not ride in).
- **tool-fetch suppliers.** A destination workflow still downloads tool bytes
  — `actions/checkout` fetches a released action, `google/osv-scanner` fetches a
  released binary. Those suppliers are not a release or mirror the workflow
  produces, and the handful are whitelisted as committed tuples in the gate.
- **comment text is documentation, not a destination.** A forge host or
  repository that appears only in a YAML comment is a note *about* the
  workflow, never a reach the workflow executes, so the gate skips the comment
  portion of each line (everything from a `#` that is outside a `${{ }}`
  expression or a quoted scalar and sits at the start of the line or after
  whitespace) before any rule runs. `mirror.yml`'s resolver already skips `#`
  comment lines the same way; two readers of one tree must agree on what a
  comment is, and a gate that failed on documentation text would be switched
  off within a fortnight. Skipping a comment cannot hide a live destination:
  a destination inside `${{ }}`, inside a quoted URL, or as an unquoted
  literal is still scanned even on a line that also carries a comment, because
  only the comment portion is removed.

`scripts/ci_variable_boundary_gate.py` enforces the boundary. It is **stdlib-only**
and never imports `ops_engine` (REL-006). It scans every workflow under
`.forgejo/` and refuses any file naming either refused shape, reporting the
file, the 1-based line, and the offending token. It is wired into
`.forgejo/workflows/release-gate.yml`, which runs it over the tree before the
version gate, so a workflow that reintroduces a destination by value fails the
release gate build at tag time — before `forgejo-release.yml`'s release step can
publish to a destination nobody reviewed. `mirror.yml` both reads its destination
from the config layer and is covered by the same gate.

The destination-host register the gate refuses against ships only its
**universal** set — `github.com`, `www.github.com`, `gitlab.com`, `codeberg.org`,
`git.sr.ht`, the public forges any adopter recognises. A self-hosted instance is
not in that set: an organisation's own forge host is organisation knowledge and
arrives from the config layer via the `--dest-hosts` file, exactly as the
organisation names arrive via `--org-vocab` and the CI variable names via
`--ci-env`. The organisation's forge host is declared as `forge_hosts` in
`.ops.yaml` — the config layer where every other piece of organisation
vocabulary lives — not derived from `github.server_url`, which names the
runner's own internal container address (`http://forgejo:3000`), not the
organisation's forge. A `forge_hosts` entry that carries **no dot** is refused
by name at the register boundary, before any scan runs: a dotless label is a
forge type, a header prefix or a package name before it is anybody's hostname,
and an internal address must never silently become an organisation's forge.
With no `--dest-hosts` file the gate refuses only the universal five; an
organisation that declares no forge host gets no check for one.

## Layer-1 boundary (ADP-010)

Layer 1 — the engine's own `src/` tree — knows no organisation and no CI
system. Two shapes are refused wherever they appear as a **live value in
executing Python**, each a form of Layer-1 knowledge that belongs in the calling
layer instead:

- **an organisation name as a literal.** A string constant whose value equals an
  organisation term the caller declares. The historical case is the rate-limit
  decorator `@track_rate_limit(namespace="capacium-ops")` in
  `ops_engine.modules.health_monitor`: the namespace was an organisation name
  baked into executing code. It must arrive as configuration or an argument —
  `HealthMonitor.run` now takes `repo`, `token` and `namespace` as caller-supplied
  arguments, and the CLI carries `--repo`, `--token` and `--rate-limit-namespace`.
  The module reads no CI environment variable and names no organisation by value.

- **a direct CI-environment read.** `os.environ.get("NAME")` (or
  `os.getenv("NAME")`) with a literal variable name the caller declares. The
  historical case is `os.environ.get("GITHUB_REPOSITORY")` (and `GITHUB_TOKEN`)
  in `health_monitor.py`: the engine reaching into one CI system's variable
  store. The value must instead arrive from the workflow that invokes the
  engine; a read whose variable name comes from configuration
  (`os.environ.get(cfg.var_name)`) is not a literal and is not refused.

- **an organisation forge host as a live value** (ADP-014). A string constant
  whose value *contains* an organisation forge host the caller declares via
  `--dest-hosts` — the same file the destination boundary (ADP-009) uses. The
  historical case is `FORGEJO_API_DEFAULT = "https://git.langevc.com/api/v1"` in
  `scripts/mirror-destination-propose.py`: the operator's own forge base URL
  baked into executing code. A public forge's API host (`api.github.com`,
  `uploads.github.com`) is *not* refused here: a template that ships adapters for
  a public forge legitimately knows that forge's endpoints. An organisation's own
  instance is organisation knowledge, and the line is precise: the public forge
  is shared vocabulary; the private instance is a named dependency. The check is
  a substring test, so a port or path on the same host still refuses.

  This shape is scoped to production source (`src/`) and operator tools
  (`scripts/`), never the test tree: a file under a `tests/` directory
  legitimately names the organisation's own forge to assert the gate's own
  behaviour (and the adapter surface it guards), so those fixtures are not
  refused. An operator tool must still receive the organisation's forge base URL
  as input, never default it (the ADP-014 defect lived in
  `scripts/mirror-destination-propose.py`), so the org-host check is enforced on
  both `src/` and `scripts/` and carved out only for `tests/`.

The boundary is enforced by `scripts/ci_variable_boundary_gate.py`, the same
stdlib-only script that guards the destination boundary (REL-006; it imports
only the standard library, `ast` included, and never imports `ops_engine`).
Given `--py-dir`, it parses every `.py` file with `ast` and refuses any of
the three shapes, naming the file and the 1-based line. The distinction between
a documentation mention and a live value is made by **parsing, not pattern**: a
docstring is a node in the parse tree (the first `Expr` holding a `Constant`
string of a module, class, or function body) and its value is skipped, and a
comment never reaches the AST. The same organisation name, host, or variable
therefore passes inside a docstring or comment and is refused as a live value.

The three shapes do not all reach the same tree. Layer 1 is the engine's own
`src/` tree, so the **org-name** and **ci-env-read** shapes are enforced over
`src/` only, and are deliberately carved out for the operator tools
(`scripts/`) and the test tree (`tests/`). An operator tool is the calling
layer, not the engine: it legitimately names the organisation it operates on and
reads a CI environment variable the workflow hands it, which is exactly what a
template may not do. The **org-host** shape is different and is enforced one
tree wider: an operator tool must still receive the organisation's forge base
URL as input and never default it (ADP-014), so the org-host check runs over
`src/` **and** `scripts/`, and is carved out only for `tests/` (whose fixtures
name the organisation's own forge to assert the gate itself). The release gate
(`.forgejo/workflows/release-gate.yml`) wires exactly this: it scans `src/` and
`scripts/`, and does not scan `tests/` — the carve-outs in the gate record that
tree decision rather than leaving an unscanned tree to drift.

The vocabulary is supplied from outside, never shipped in the gate
(REL-011's principle applied to the engine). `--org-vocab` is a file of
organisation names (one per line), `--ci-env` a file of CI environment variable
names, and `--dest-hosts` a file of organisation forge hosts; with none of them,
the scan refuses nothing — an adopting engine supplies the vocabulary that
matches its own ecosystem. The release gate
(`.forgejo/workflows/release-gate.yml`) supplies all three for LangeVC, so this
engine's `src/` and `scripts/` stay gated the way this repository's release notes
stay gated:
the vocabulary arrives from the workflow (the config layer), never from the
engine. The organisation forge host is read from `.ops.yaml`'s `forge_hosts` in
the workflow — the same config-layer value the destination gate reads — so the
Layer-1 gate and the destination gate share one vocabulary file shape and one
source, and no organisation host is derived from a runner-internal address.

## Release gate and release relationship (REL-023)

A red release gate blocks the release. `forgejo-release.yml` runs the same
boundary and version gate as `.forgejo/workflows/release-gate.yml` **before** its
`release` job, and the `release` job declares `needs: gate`, so a gate that fails
skips publication instead of running beside it. Before REL-023 the two were
independent workflows on overlapping tag filters: the `gate` job and the
`release` job could disagree unnoticed, and both v3.4.0 and v3.4.1 shipped with
the release-gate red while the release job succeeded. That ambiguity is the
defect; the decision is that a red gate is not a warning — it is the release
not happening.

## Layover pin drift (ADP-015)

`scripts/pin-drift-check.py` is a stdlib-only check that reports, for each
layover an organisation declares, whether the pin that layover holds agrees
with the engine's own current release version. It reads a **layover register**
from a path supplied on the command line (`--layovers PATH`), never from a file
shipped in this template.

The register is the calling organisation's data. It lives in that
organisation's own repository and names that organisation's layovers:
`docs/layover-consumption.md` and `docs/org-identifier-sweep.md` — which once
carried the LangeVC register and identifier sweep as machine-readable JSON
inside this template — are gone. They were configuration wearing a document's
clothes: one organisation's repositories declared inside an Apache-2.0 template
an adopter has no use for, load-bearing because the engine's own script and
tests read them. The register now arrives as a `--layovers` path, exactly as the
Layer-1 boundary supplies its org vocabulary via `--org-vocab` and the
destination gate supplies its org hosts via `--dest-hosts`.

Two shapes, deliberately not collapsed (the same distinction ADP-008 drew for a
missing release destination and ADP-010 for an absent vocabulary) — plus a
third for a present-but-malformed register:

- **No register supplied** is *nothing to check*, not an error: the check
  reports by name that it has nothing to check and exits zero.
- **A register that contradicts the engine version** *is* an error: the check
  exits non-zero and names both the layover's declared pin and the engine
  version.
- **A present but malformed register** is a named refusal, not a raw traceback:
  a register that is not a schema-1 object (a top-level list or scalar), a
  wrong schema or package, an empty layovers list, an entry missing name or pin,
  or JSON that does not parse is refused as `pin-drift-check: ERROR: <path>:
  <reason>` and exits non-zero — the same named-refusal shape as
  `mirror-destination-propose.py` and ADP-008's `OpsYamlError`.

The check compares each layover's declared pin to the engine's `pyproject.toml`
version (semver, a leading `v` tolerated on either side). This is the check that,
on 2026-09-07, caught four layover pins moved to `v3.4.0` while the register
still declared `3.0.0` — a live inconsistency introduced and not noticed until
the check ran. The mechanism stays; its input moved to the organisation's
repository and its reach (which once read each layover's `pyproject.toml` by
sibling path under the operator's checkout) is bounded to this repository and
the register the caller supplies.

## Destination resolver (DST-003)

`resolve_destinations(config, repo, *, repo_dir=None)` is the Layer-1
destinations entry point: the pure resolver that lets a cross-org operator tool
resolve a repository's destinations without a layer break. It lives in the
unpromised submodule `ops_engine.modules.mirror` and is **not** a `contract`
name (it is absent from the exports table above, exactly like the adjacent
`MirrorDestinationResolution` and `MirrorDestinationError` names); it is
documented here as the promised behaviour the operator tools rely on.

- `config` is a typed `OpsEngineConfig` (Layer 2, already loaded). The org set
  and the config object arrive at the call site; the function walks nothing and
  holds no org-to-config mapping.
- `repo` is the `org/repo` selector, split verbatim (case-sensitive, `/` split
  once) into the org key and repo name.
- The function performs **zero network calls** and imports no forge adapter. It
  only reads the caller-supplied config object, the `repo` selector, and — when
  `repo_dir` is supplied — a Layer-3 `.ops.yaml` at that directory.

Resolution order, delegating to the config layer so the DST-002 precedence is
implemented once:

1. `config.get_repo_config(org, repo_name)` resolves the Layer-2 `RepoConfig`.
2. If `repo_dir` is supplied, `load_ops_yaml(repo_dir)` is consulted and, when a
   `.ops.yaml` is present, merged over the Layer-2 config via `merge_layer3`
   (field-by-field override; lists replace). An absent `.ops.yaml` is the normal
   case and changes nothing.
3. `RepoConfig.resolve_destinations()` folds the destination list together with
   the deprecated mirror aliases into the final `Destination` list.

The v3.1.0 double match still applies to any destination whose forge declares
an owner form. That equivalence lives in `MirrorHandler.resolve_destination`
(`ops_engine.modules.mirror`) — the forge-neutral resolver whose case-sensitive
double match (config path and the deprecated two-variable path) is unchanged and
simply takes its inputs from whatever supplies them. `resolve_destinations` does
not re-implement that check; it returns `Destination` objects whose
`forge`/`repo` values are the inputs `resolve_destination` then verifies
verbatim, case-sensitively, before any network call.

## Adapter factory (ADP-002)

The adapter factory lives in the unpromised submodule `ops_engine.adapters.factory`
and is **not** a `contract` name (it is absent from the exports table above,
exactly like the `resolve_destinations` entry point it completes). It is the
second half of the Layer-1 destinations seam: `resolve_destinations` turns a
config object into a `Destination` list; the factory turns that list into
constructed adapters.

- `adapter_for(destination, *, token="", webhook_secret="", base_url="")` maps
  one `Destination` to the matching `ForgeAdapter` by the `forge` value:
  `"github"` yields `GithubAdapter`, `"forgejo"` yields `ForgejoAdapter`.
  `token` and `webhook_secret` are caller-supplied credentials; `base_url` is the
  Forgejo instance address and is caller input (unused for GitHub). The factory
  holds a forge-name-to-adapter mapping and nothing else: no organisation name is
  held and no network call is made — nothing is fetched, discovered, or hardcoded.

- An unrecognised `forge` value raises `UnknownForgeError` naming the value and
  the supported set. This is a refusal, never a fallback: the factory will not
  silently produce a GitHub adapter for a destination that named another forge.

- `adapters_for(destinations, *, ...)` maps a destination list to an adapter
  list. An empty destination list is the normal, deliberate "unmirrored" case and
  maps to an empty adapter list — never a crash.

`UnknownForgeError` is a name in the internal submodule `ops_engine.adapters.factory`
and is therefore unpromised by this contract, like the other submodule names; the
behaviour above is documented as the promised semantics the release module
(ADP-003) relies on.

### Webhook secret boundary (ADP-006)

The `webhook_secret` is a credential read in exactly one place per adapter — the
HMAC check inside `parse_webhook` — never in the constructor. An adapter therefore
constructs with an empty `webhook_secret` (the factory's and release module's own
default) and can run the publication path, which never parses a webhook, without a
secret. The ingress guard is NOT weakened: `parse_webhook` on an adapter whose
`webhook_secret` is empty raises `ValueError` naming the missing secret, so an
unsigned ingress still refuses every payload. That refusal lives where the secret
is used, not where it is not.

### A credential per destination (ADP-011)

The factory also serves a credential **per destination**, keyed by forge value,
so a consumer with two destinations carrying two distinct credentials no longer
has to bypass the factory and hand-build adapters inline. The release workflow's
only real shape is two destinations with two *different* tokens — the Forgejo
runner token and the GitHub mirror token — which the single-token form ADP-002
shipped could not express.

- `Credential` (in `ops_engine.adapters.factory`) is an immutable value holding
  one forge's `token` and an optional `webhook_secret`. Both are caller input.
  The factory forwards them to the matching adapter and retains nothing: a
  `Credential` is passed into the call, not state the factory stores or logs.
  A credential is **not** a destination — the token stays in the caller's secret
  store; the factory learns only that a destination's forge HAS a credential in
  the mapping, never anything about the token's value beyond forwarding it.

- `adapters_for(destinations, *, credentials=...)` accepts a mapping from forge
  value (`"github"` / `"forgejo"`) to a `Credential`. Each destination is served
  only its own forge's credential, so two destinations with two distinct tokens
  are constructed in one call. When `credentials` is omitted, the legacy shared
  `token`/`webhook_secret` keywords still apply — every destination receives the
  same credential, exactly as before, so the previous form is unchanged.

- A destination whose forge has **no** entry in the `credentials` mapping raises
  `MissingCredentialError` naming the destination — a named refusal, never a
  silent unauthenticated call that would construct an adapter with an empty
  token. An unrecognised forge value still raises `UnknownForgeError` exactly as
  before, whichever credential shape supplies it.

`Credential` and `MissingCredentialError` are names in the internal submodule
`ops_engine.adapters.factory` and are therefore unpromised by this contract,
like the other submodule names; the behaviour above is documented as the
promised semantics the release workflow relies on. The release workflow
(`.forgejo/workflows/forgejo-release.yml`) is the consumer that exercised only
its two-different-token shape, which is why it previously hand-built each
adapter; it now delegates adapter construction to the factory's
credential-per-destination form.

## Release publication to every destination (ADP-003)

`ReleaseHandler.publish_release(...)` is the release module's publication entry
point: it turns a tag, release notes and a directory of built artifacts into a
release, created and asset-attached on **every** destination resolved from
config. It is an async `staticmethod` on the public `ReleaseHandler` class; the
method itself is additive and is not listed in the `methods` array above, which
covers only the mirror-destination methods whose semantics are signature-guarded.

One build, published outward; nothing re-downloaded (REL-010). The inputs are a
tag, release notes, and a directory of built artifacts on disk. The destinations
come from the config layer via `resolve_destinations` (DST-003), each destination
is turned into an adapter via the factory `adapters_for` (ADP-002), and for each
destination the release is created (with the name rendered from the configured
`name_template`) and every artifact in the directory is attached via
`upload_release_asset` (ADP-001). The artifacts' bytes are read from the given
directory — nothing is downloaded.

A destination that fails mid-publication is recorded, and the remaining
destinations still run: a partial publication is a **reported state**, not an
exception that vanishes and not a silent success. The return value is a
`PublicationReport` (`ops_engine.modules.release`) whose `published` /
`failed` lists name each destination as `forge:repo`, and whose `to_dict()`
serializes that state to a plain dict so a cockpit (or an operator) can see
that a mirror is behind without parsing log lines.

`PublicationReport` also carries three additive fields for the one-publisher
contract (P36-003, as amended by decision D1):

- `up_to_date` — destinations whose existing release for the tag already **is**
  the intended state, so nothing was written. That includes a release from
  **another** publisher (its `author.login` does not name the engine's own
  account): under D1 such an object is judged and converged like any other (see
  below), so only one that is already complete lands here. These destinations
  are recorded, never edited and never duplicated.
- `publishers` — a `dict[str, str]` mapping each destination label to `"engine"`
  (the release names the engine's own account) or `"other"`.
- `publisher` — a convenience property returning `dict(self.publishers)`: the
  same per-destination mapping described above, and `{}` when no attribution
  was possible (no release was found, or no `publisher_login` was supplied).

The engine's own login is `publisher_login`, a keyword-only parameter of
`publish_release` and a field of `ReleaseContext` (default `""`). It is either
one plain `str` used for every destination, or a `dict[str, str]` mapping
credential-variable names to logins — the per-destination shape (P36-003 design
C1). In the dict shape each destination is attributed from its own credential;
a missing or empty entry fails that destination by name, and nothing there is
supplemented, edited or duplicated. Attribution is a report fact, not a write
gate: under D1 a release authored by another account is converged like any
other — the intended title, the CHANGELOG body and any missing files are
written, the old and new value are audited, and the object is never deleted or
re-created — while `publishers` still names the publisher. When
`publisher_login` is absent (the empty string), the engine cannot attribute a
release and simply never fills `publishers`; the judgement of a pre-existing
release is unchanged. The production workflow
derives one login per destination credential, each from its own forge's
identity endpoint: `GET /api/v1/user` for the Forgejo token and `GET /user` for
the GitHub token. No operator-provisioned secret is required. The derivation is
not part of the engine's Python surface; it lives in the workflow that consumes
it.

### Release body (P36-017)

**Measurement at 2f5c255 (REA-018).** The P36-017 writer **exists** at
`2f5c25588dfd3bcad304438d6df5d1e7bb32dae7`: it is fully implemented there and
`tests/test_release_body_writer.py` is green (15 passed) against a clean
`git archive` of that commit. file:line at 2f5c255:

- `src/ops_engine/modules/release.py:226-227` — `ReleaseContext`
  `release_body_install_block` / `release_body_assets_line`.
- `src/ops_engine/modules/release.py:1188-1198` — the per-repository
  declaration read through `load_ops_yaml` at the tag.
- `src/ops_engine/modules/release.py:1230-1248` — the five-part composition and
  `check_release_notes_audience(body, ...)` on the final body.
- `src/ops_engine/config_loader.py:470-471` — the two `RepoConfig` fields;
  `:848-849` — their merge into the resolved repo config.
- `.forgejo/workflows/forgejo-release.yml:941-983` — the workflow composing the
  same body itself and passing it as `release_body`.

The writer was therefore not the gap; at 2f5c255 the composition lived in the
**callers** (`_release_tag` in the webhook path and the shipped workflow), not
in `publish_release`, so a caller that passed raw notes without a composed
`release_body` — for example the attach path (`release_attach.run_attach`) —
still produced a body without the declared install block. **REA-018 moved the
composition into the engine** (`compose_release_body`, called from
`publish_release`), so every caller and every destination gets it: the author
writes the change once in the CHANGELOG and does not repeat the install
instructions there.

`publish_release` composes the body itself from the parts the repository
declares, in this order:

1. **Product heading** — rendered from the configured `name_template`.
2. **Release notes** — the CHANGELOG section extracted by the gate.
3. **Install block** — when the per-repository declaration
   `release_body_install_block` is non-empty, a `### Install` heading followed
   by its value.
4. **Assets line** — when the per-repository declaration
   `release_body_assets_line` is non-empty, appended verbatim.
5. **CHANGELOG link** — when the caller supplies `changelog_url`, a markdown
   link to the tag's CHANGELOG.md. The engine holds no canonical host, so it
   omits the link rather than inventing one.

The install block and assets line are **business data**, never engine defaults:
both come from the per-repository declaration (Layer 2 merged with the
repository's `.ops.yaml`, read by `_declared_release_body_parts`). An empty
install block produces no `### Install` heading; an empty assets line produces
no line.

**When the engine composes.** Composition runs when the repository declares an
install block or an assets line, or the caller supplies a `changelog_url`. With
nothing declared and no link, `effective_body` stays `None` and the historical
path stands: the body is the raw release notes and the supplement check keys on
them — a repository that declares nothing sees no change.

**Override.** `release_body` remains a keyword-only, optional override: when
given, it is written verbatim instead of the composed body (a caller that has
already composed and wants exactly that one).

**Audience gate.** `check_release_notes_audience` runs per destination on the
**final** body this call writes — the composed body or the caller's override,
after the install block and assets line are in — so a tracker reference
introduced only by the install block (not by the raw notes) is refused before
any write on that destination. The gate vocabulary is the explicit
`ticket_prefixes` argument when given, otherwise the repository's declared
`tracker_prefixes` (Layer 2 + Layer 3); an empty declaration refuses nothing.
The shipped console script delivers that distinction: `--ticket-prefix`
defaults to `None` when absent (`src/ops_engine/release_attach.py:306`) and
`request_from_args` keeps it `None` (`:140`), so an operator who passes no flag
gets the repository's declared vocabulary instead of an empty list. `_release_tag`
still raises from its own gate on the same composed body before any destination
is considered.

**Effect on existing releases.** An existing release on a destination is judged
against the body this call writes, not the raw notes:

- A destination release that does not exist is created with that body.
- One that already exists with an empty body gets the body supplemented (patched
  in, not re-created), and its title is set to the intended title.
- An existing release missing files declared for the tag gets them uploaded;
  nothing is deleted or re-created.
- An existing release whose body does not contain the tag's CHANGELOG section
  is left untouched and fails that destination with a named error that names the
  difference — the same rule as the title and notes handling.
- An existing release whose body already matches (the tag's CHANGELOG section is
  present) is left alone.
- A run that supplies **no notes source** (no notes, no body and no CHANGELOG
  link — see *No notes source leaves an existing body alone* above) does not
  compare the body at all: the existing body is left untouched while the title
  and the declared files are still judged and the missing files uploaded. With a
  notes source the CHANGELOG-section rule above stands and a differing body
  fails the destination with nothing written.
- Attribution does not change those outcomes (D1): a release authored by
  another account is judged and converged the same way, while `publishers`
  still names the publisher. The only outcome specific to a foreign release is
  a complete one, which is recorded `up_to_date` without a write.

The `release_body` parameter is keyword-only and optional. Omitting it does not
mean "raw notes": the engine composes the body from the repository's
declaration (above). The raw-notes path survives only for a repository that
declares no install block or assets line and passes no `changelog_url`, so a
caller that omits the parameter on such a repository sees no change. This keeps
the extension backwards-compatible without leaving the declared install block
out of the body.

**Implementation (REA-018).** `compose_release_body` is the one composer
(`src/ops_engine/modules/release.py:103`); `publish_release` calls it from the
prologue (`:585`) after `_declared_release_body_parts` (`:1736`) has read the
declaration, and the per-destination gate (`:788`) judges the result.
`_declared_tracker_prefixes` (`:1766`) supplies the declared vocabulary.
`_release_tag` calls the same composer instead of building the string itself.
The shipped workflow (`.forgejo/workflows/forgejo-release.yml`) now only carries
the declaration into its `OpsEngineConfig` (`:776`) and supplies the CHANGELOG
link (`:959`), passing `changelog_url` to `publish_release` (`:979`); it no
longer composes. The RED proof is in `tests/test_release_body_writer.py`: the
attach-path call shape (`release_attach.run_attach` passes notes and no body)
writes the declared block on both destinations
(`test_attach_path_composes_declared_install_block`, `:614`), a repository that
declares nothing keeps the raw notes
(`test_attach_path_without_declaration_keeps_raw_notes`, `:643`), and the
declared-vocabulary gate refuses a body only the engine composed
(`test_declared_gate_refuses_engine_composed_body`, `:657`). Against a clean
`git archive` of 2f5c255 three tests are red — the attach-path composition
(`:614`, the created body is the raw notes), the declared-vocabulary gate
(`:657`, the destination is written), and the pre-existing
`test_audience_gate_runs_through_publish_release_call_shape` (`:569`, which
raises out of `publish_release` instead of recording a failed destination) —
for `3 failed, 15 passed`. `test_attach_path_without_declaration_keeps_raw_notes`
is green in both (the scoping control), and the file is `15 passed` at 2f5c255
and `18 passed` here. The seven release files listed in the attempt report move
`115 -> 120`; adding `tests/test_release_webhook_path.py` gives `140 -> 145`.

The shipped console script is covered on its own path in
`tests/test_release_attach_cli.py`: with no `--ticket-prefix` the declared
`tracker_prefixes` arm the gate against the engine-composed block and nothing is
written (`test_the_cli_arms_the_gate_from_the_declared_prefixes`, `:467`,
**red** against the pre-change `release_attach.py`, whose empty-list default
disarmed the gate — the run exited 0 and wrote); an explicit `--ticket-prefix`
wins while the declared block still composes on both destinations
(`test_an_explicit_prefix_wins_and_the_declared_block_still_composes`, `:501`).

**Write surface.** The release body is written on every release destination,
GitHub included. `ForgeAdapter.update_release_body(repo, release_id, body)` is an
async method on the internal adapter base class, implemented by
`ForgejoAdapter` (PATCH `/repos/{repo}/releases/{id}`) and `GithubAdapter`
(PATCH `/repos/{repo}/releases/{id}`). Both adapters use their respective
forge's API to update the body field of an existing release; neither re-creates
or deletes the release object.

### Release asset attachment (REA-013)

Each file of the build is attached to the release on every destination, by
name, idempotently. `ForgeAdapter.list_release_assets(repo_full_name,
release_id)` is an async method on the internal adapter base class that returns
the release's assets, **every page**: each item is the forge's own asset
object, `{"name": ..., "size": ...}` and, where the forge exposes it, a
`"digest"`. It is **not abstract** and its default answers `[]` ("no asset
details known"), so an adapter — or a test fake — that cannot list assets keeps
working for every other call and a caller never invents a mismatch from a
missing list. `ForgejoAdapter` and `GithubAdapter` both implement it as
`GET /repos/{repo}/releases/{id}/assets` through the shared page walker (a page
limit never truncates the list).

The comparison against the build's own bytes, which are on disk and never
downloaded (REL-010), comes from a SHA-256 computed locally:

- **GitHub** asset objects expose `digest` as `sha256:<hex>`; a name present
  with a different digest is a **conflict**.
- **Forgejo** asset objects report `digest: null` (measured 2026-07-28) but
  expose `size`; the comparison falls back to `size`, and a different size is a
  conflict.
- An asset that carries neither a digest nor a size (the bare `{"name": ...}`
  shape of older fixtures) cannot be proven different and stays a **no-op**.

The outcomes per destination:

- A name absent from the release is uploaded once — on a freshly created
  release, on an empty-body supplement, on a title correction, and on a rerun
  that finds only some names attached.
- A name present with the same digest (or the same size where no digest is
  exposed) is a no-op: attaching twice leaves one asset per name and writes
  nothing on the second run.
- A name present with **another** digest fails that destination **by name**,
  and the existing asset is unchanged: no upload, no patch, no delete. The
  failure detail names the file and both the recorded and the expected digest
  (or size), beside any title or body difference.

The change is **additive**: `list_release_assets` is a new, non-abstract read
method; `upload_release_asset` keeps its shape; and the existing upload path
(create then attach) now uploads only the names the release lacks.

### Release asset verification after publishing (REA-014)

After create/converge/attach, `publish_release` reads each destination's
release back with `find_release(repo, tag)` and `list_release_assets(repo,
release_id)` and compares it to the files the repo declares in
`release.assets` (REA-010) and to the build's own bytes on disk. Nothing is
downloaded (REL-010): the expected digest is computed locally.

The declarations to verify are resolved through the same Layer 2 +
Layer-3 `.ops.yaml` merge the destinations come from (`repo_dir` at the tag),
and their `<version>`/`<tag>` placeholders are rendered from the tag
(`<version>` is the tag without a leading `v`). Only declarations whose type
is an asset of the release object are verified — `github_release_zip` and
`github_release_tarball`. `ghcr_image` and `capacium_exchange` are published
elsewhere (REA-016 owns their fan-out) and are never read back. With no
declaration, `assets: none`, or only non-release-object declarations there is
nothing to verify and the run is unchanged.

The comparison is the same one the attachment path uses (REA-013): GitHub's
`digest` where the forge exposes it, otherwise Forgejo's `size`. Per declared
file:

- **Present and equal** — the destination carries the file with the build's
  digest (or size). The destination is recorded in
  `PublicationReport.verified: dict[str, list[str]]` as
  `"<name> sha256:<hex>"` per file, and its audit line is
  `release-publish tag=<tag> dest=<forge:repo> result=verified <entries>`.
- **Present, not equal** — another digest or size fails the destination, and
  the failure detail names the file with both values.
- **Absent** — the destination lacks the declared file (never attached, or
  absent from the build so it could not be): the destination fails, and the
  detail names the file.
- **Attached but not part of this run's build** — there is no local truth to
  compare, so the file cannot be proven wrong and is recorded present.

A destination that published or converged and then fails verification is
**moved** out of `published`/`skipped`/`supplemented`/`up_to_date` and into
`failed` (the destination label stays the `forge:repo` form), with its detail
in `failure_details` and its audit line
`result=verify-failed verification failed: <detail>`. Another destination's
outcome is unaffected: verification is per destination and a read error is
recorded, not raised. The exit code is not part of this surface — REA-015
derives it from `report.failed`.

The change is **additive**: `PublicationReport` gains an optional
`verified` field defaulting to `{}`; `to_dict()` keeps its existing keys; and
a run with no declaration emits exactly the audit lines it did before.

### Release manifest: producer and destination per piece (REA-016)

`release.manifest` (`ReleaseConfig.manifest`, an optional key, default absent)
is the **additive extension** of the REA-010 `release.assets` declaration. It
names, per piece, the forge that produces it and the destinations that must
hold it:

```yaml
release:
  manifest:
    deadline_minutes: 60          # optional, default 60, overridable per repo
    assets:
      - type: github_release_tarball      # github_release_zip | github_release_tarball
        name: ops-engine-tool-<version>-linux-amd64.tar.gz
        producer: github                  # forgejo | github (default forgejo)
        destinations: ['github:langevc/ops-engine']   # default: <producer>:<repo>
    channels:
      - channel: pypi                     # pypi | ghcr | homebrew | winget
        name: ops-engine
        producer: github
```

An **absent block** means every asset is forgejo-produced and required at once
— exactly the REA-014 behaviour, unchanged. A piece's `name` takes the same
`<version>`/`<tag>` placeholders as `release.assets`, rendered from the tag.
`producer` is one of `forgejo`/`github`; an unknown producer, a channel that
is not one of the four, or a non-release-object type (e.g. `ghcr_image`) under
`manifest.assets` is refused, naming `release.manifest`. A `ghcr_image` is a
*channel*, declared under `manifest.channels`, not a release-object asset.

Per destination, after create/converge/attach:

- **Forgejo-produced piece absent** — required at once. The destination fails
  and the detail names the piece and the producer. This holds for a channel
  too: a forgejo-published PyPI package, image or tap is red on absence, with
  no grace.
- **GitHub-produced piece absent, deadline not passed** — *pending*, not an
  error. The destination stays in `published`; `PublicationReport.pending`
  records `"<name> producer=github since=<iso>"` for it and the audit line is
  `release-publish tag=<tag> dest=<forge:repo> result=pending <pieces>`.
- **GitHub-produced piece absent, deadline passed** — red. The destination is
  moved to `failed`, and `failure_details` names the piece, its producer and
  the destination label; the audit line is
  `result=manifest-failed manifest not satisfied on <label>: <pieces>`.
- **Piece present** — verified like any declared file: `PublicationReport.verified`
  gains `"<name> sha256:<hex>"` and the destination's line is `result=verified`.

The deadline is `manifest.deadline_minutes` (default 60) and runs from the
release object's own `created_at` on the destination that carries the run's
release; a destination without a timestamp starts the clock at the run. A
manifest destination this run does not publish to (D4: a GitHub-built binary on
a GitHub destination another workflow owns) is still named, but this run never
reads it and therefore holds no evidence against any piece there: its pieces
are recorded as `pending`, never red, and never on another destination's clock.

The channels are read **read-only**, the way capacium's `verify-channels` step
reads them (`ops_engine.modules.asset_manifest.evaluate_channels`): a present
channel is satisfied; an absent `github`-produced channel is pending within the
deadline and failed after it, while an absent `forgejo`-produced channel is
failed at once (the producer rule of the release-object pieces); an unprobeable
one (`winget`, or any read error) is `manual` and is never a failure — unknown
is not a verdict. A channel is labelled `<channel>:<name>`; a satisfied one is
audited as `result=channel-satisfied` and a manual one as
`result=channel-manual`, while a pending or failed one uses the same
`result=pending`/`result=manifest-failed` lines and report buckets as a
release-object piece. `HttpxChannelReader` issues `GET` only; a caller may
inject its own reader through the `channel_reader` keyword of
`publish_release` (and `ReleaseContext.channel_reader`).

The change is **additive**: `PublicationReport` gains an optional `pending`
field defaulting to `{}`; `to_dict()` keeps its existing keys; and a run with
no manifest (or with only forgejo-produced pieces) emits exactly the audit
lines it did before.

### Pulling a GitHub-built asset and reading the Forgejo host (REA-017)

`release.forgejo_assets` (an optional key, default `off`) decides whether a
`github`-produced piece is pulled into the Forgejo release:

```yaml
release:
  forgejo_assets: pull          # off (default) | pull; anything else is refused
  forgejo_free_space_url: https://forge.example/metrics/free.json
```

D4 keeps a GitHub-built binary on GitHub. With `pull`, once the piece is
present on the GitHub release the engine downloads it with its own GitHub
credential (`HttpxAssetDownloader`, `GET` only, redirects followed), checks its
SHA-256 against the digest the GitHub API reports, attaches it to the Forgejo
release and re-downloads it from Forgejo to check the bytes again — Forgejo
reports no digest of its own, only a size.

- **Switch off** (the default for every repository) — nothing is downloaded and
  the Forgejo release carries only forgejo-produced assets.
- **Digest matches** — the file is attached; `PublicationReport.pulled` gains
  `"<name> sha256:<hex>"` and the audit line is
  `result=pulled <name> sha256:<hex>`.
- **Digest mismatch, or the read-back differs** — the destination fails by
  name, attaches or keeps nothing it cannot prove, and the audit line is
  `result=pull-failed pull not satisfied on <label>: <detail>`; the detail
  names the file and both digests where they differ.
- **Not yet on GitHub inside the manifest deadline** — the piece stays pending
  (REA-016); past the deadline it is red by name.

`release.forgejo_free_space_url` is the **declared HTTP source** of the Forgejo
host's free-space reading. The engine reads it unauthenticated — the source is
a host endpoint, not a forge, so no credential is sent — with a timeout. The
answer is a plain-text integer byte count or JSON carrying `free_bytes`, `free`
or `available_bytes` (`HttpxFreeSpaceReader`). An undeclared source and a
failed read (`no source declared`, `read failed: ...`, `unreadable answer:
...`) raise `FreeSpaceUnavailable`; the engine turns that into the report's
`free_space: "unavailable: <reason>"`. The engine never reaches the host any
other way: no ssh, no docker. Host capacity is an operator decision, and the
reading is evidence, never a gate — no reading fails a release.

The reading is recorded for the Forgejo destination of every run that reached
it, and audited:
`release-publish tag=<tag> dest=<forge:repo> result=free-space free_bytes=<n>`
(or `... result=free-space unavailable: <reason>`).

Both readers are injectable collaborators, like the REA-016 channel reader: a
caller may pass `asset_downloader=` and `free_space_reader=` to
`publish_release`, to the CLI helper `run_attach`, or to the CLI's `main` as
test seams; the shipped `HttpxAssetDownloader`/`HttpxFreeSpaceReader` take an
optional `httpx.AsyncClient`. None of them changes what is resolved or
published.

The change is **additive**: `PublicationReport` gains optional `pulled` and
`free_space` fields defaulting to `{}`; `to_dict()` keeps its existing keys
(the CLI report adds `pulled`, `free_space` and `pending` per destination);
`release.forgejo_assets` and `release.forgejo_free_space_url` are extras that
stay out of `model_fields`, so a release block that never sets them is
unchanged; and a run with the switch off and no source declared behaves
exactly as before, with one extra `result=free-space` audit line naming that
no source was declared.

**Known limitation.** Layer 3 overrides Layer 2 field by field on the
`release` object: a `.ops.yaml` that sets any `release` key replaces the
Layer-2 `release` object, so the Layer-2 `forgejo_assets`/`forgejo_free_space_url`
must be repeated in `.ops.yaml` when that file declares other release keys.
This is the existing `merge_layer3` semantics, named here rather than changed.

`RepoConfig.release_body_install_block: str = ""`
`RepoConfig.release_body_assets_line: str = ""`

These two fields are forwarded through `get_repo_config` (lines 834-835 of
`config_loader.py`). They are per-repository declarations, not engine defaults:
the engine carries no default install block or assets line. The fields are
declared in the `fields` array of the machine-readable declaration above.

**RC tag guard.** A tag matching `vX.Y.Z-rc.N` (lowercase `rc`, at least one
digit) is not created, written or mirrored on any public destination. The
destination is skipped with one named log line, and `PublicationReport` lists it
in `rc_skipped_destinations` (serialised as `rc_skipped_destinations` in
`to_dict()`). The guard runs per-destination in `publish_release` before any
create or supplement call. A private destination is not skipped.

### Run summary body state (P36-018)

`PublicationReport.body_states` is a `dict[str, str]` mapping each destination
label to one of five body-state values produced during publication:

- `"written"` — the release was created with the full body.
- `"supplemented"` — the release existed with an empty body; the body was
  patched in. The same value records a foreign release that was converged
  (title, body or missing files) under D1.
- `"already_equal"` — the release existed and its body already contained the
  tag's CHANGELOG section.
- `"up_to_date"` — the existing release already was the intended state; nothing
  was written. This is the only outcome a complete foreign release can have.
- `"failed: <detail>"` — the body lacked the CHANGELOG section; the destination
  is failed and the detail names the difference.

`to_dict()` serialises it as `"body_states": dict(self.body_states)`.

### Read-only release body drift check (P36-018)

`ReconcileHandler.check_release_body` is an async static method that reports a
release object on any destination whose body is empty or lacks the CHANGELOG
section, without writing:

```python
ReconcileHandler.check_release_body(adapter, repo, tag_name, *, release_notes="") -> ReleaseBodyDrift | None
```

It looks up the release for `tag_name`, and returns a `ReleaseBodyDrift` when
the body is empty (`empty=True`) or lacks the `release_notes` content
(`missing_changelog=True`). Returns `None` when the release is absent or the
body is correct. The check never writes — the report is for a cockpit or
monitoring check.

`ReleaseBodyDrift` is a dataclass with fields `repo`, `tag_name`, `release_id`,
`empty`, and `missing_changelog`, and a `to_dict()` method. It lives in the
unpromised submodule `ops_engine.modules.reconcile`.

## What the published artifacts carry (ADP-005 / ADP-012)

The source distribution is governed by an explicit allowlist
(`[tool.hatch.build.targets.sdist] only-include = ["src/ops_engine"]` in
`pyproject.toml`), not by hatchling's default whole-tree VCS sweep — the sweep
ships `.forgejo/` in every release and, through the same gap, once shipped
roughly seven hundred virtual-environment files (REL-008). The allowlist is a
**holdover of a deliberate decision**, not an accident. What follows sets down,
as decisions, the three exclusions the allowlist produces as a side effect, so
`tests/test_sdist_contents.py` guards what was *decided* and not merely what the
allowlist happens to admit.

The **shipped top-level set is fixed** and asserted exactly two ways (extra and
missing both fail the contents suite):

- the package tree, `src/ops_engine/` — the source a consumer rebuilds a wheel
  from;
- the four core metadata files hatchling force-includes with it: `pyproject.toml`,
  `README.md`, `LICENSE` and — admitted by hatchling's VCS-force-include, not by
  the allowlist's rule — `.gitignore` (plus `PKG-INFO`, generated at build time).

The wheel target carries exactly the same one package
(`[tool.hatch.build.targets.wheel] packages = ["src/ops_engine"]`), so the sdist
and the wheel package the same tree; the sdist is the *source* form of that same
wheel, not a second product.

### Decision 1 — the test suite and developer tooling do not ship (setup is a checkout step)

`tests/`, `scripts/`, `docs/`, `examples/` and the repository's CI under `.forgejo/`
are **deliberately absent** from the source distribution. The sdist is a
source distribution of one Python package: it carries nothing a consumer of that
package does not need to rebuild it. The test suite that verifies an Apache-2.0
distribution is **repository** content, consumed by running `python3 -m pytest`
against a **source checkout** — the place `[project.optional-dependencies] dev`
(pytest, pytest-asyncio, respx, ruff) targets. A maintainer of a distribution
therefore runs the suite in CI over the checkout that built the artifact — the
release gate at `.forgejo/workflows/release-gate.yml` and the engine's own strict
contents tests (`tests/test_sdist_contents.py`) are that check — not from within
an unpacked sdist. Because the sdist ships neither the tests nor those fixtures,
the `dev` extra is scoped to a checkout and is documented as such in `pyproject.toml`;
installing `ops-engine[dev]` from the published artifact gives the tooling but not
the tests, which is why no prose here or in the README suggests the artifact can
self-verify. Verification of the published artifact happens over the git tree the
artifact was built from.

### Decision 2 — `constraints.txt` does not travel, so reproducibility is **from the checkout**

`constraints.txt` pins the *build* resolution (`uv pip compile pyproject.toml`).
It is a repository commit that the release workflow installs into its isolated
build venv **before** building, together with a fixed `SOURCE_DATE_EPOCH`. It does
**not** ship in the sdist (the allowlist admits only `src/ops_engine` and the
force-included metadata). Consequently the byte-identical reproducibility the
release workflow produces — two builds of one tag, identical resolution, identical
archives — holds **of the checkout**, never **of the artifact**: a consumer who
unpacks the sdist does not receive the file that pins the build set, so two
rebuilds of that sdist by two people at two different times are byte-identical
only if they happen to install the same build dependencies. Building a wheel
*from the sdist alone* is guaranteed and reproduces the wheel exactly **for the
same hatchling and build inputs**; what is **not** guaranteed from the sdist alone
is the cross-environment byte identity the release's committed `constraints.txt`
provides. Every statement of reproducibility in this file and in `README.md`
therefore carries the **from the source checkout** qualifier, and no statement
claims reproducible-from-artifact.

### Decision 3 — `.gitignore` ships, admitted by hatchling, not by any allowlist rule

`.gitignore` is present in the sdist because hatchling force-includes the VCS
exclusion file alongside `pyproject.toml`, `README.md`, `LICENSE` and `PKG-INFO`
regardless of the allowlist — it is not a member any `only-include` rule admits.
It is harmless (it excludes nothing a consumer wants) and it is **kept**: encoding
an `exclude` to strip it would fight hatchling's force-include for no consumer
benefit. The contents test names it in the decided set alongside the other
force-included metadata, so its presence is asserted, not assumed.

## Variable-name constants — deprecated

`MIRROR_OWNER_VARIABLE` and `MIRROR_REPO_VARIABLE` live in the unpromised
submodule `ops_engine.modules.mirror`. They hold the strings `GH_REPO_OWNER` and
`GH_REPO`, the single declaration of the variable names. As of DST-004 no
operator tool imports them: `scripts/mirror-destination-audit.py` and
`scripts/mirror-destination-propose.py` take their org set as repeated `--config`
paths and resolve each repository's mirror destination from the config layer via
`resolve_destinations`, so the audit no longer restates the strings. They are
**unpromised-but-internally-consumed**: they are not part of the public surface
this contract guarantees, and a consumer outside this repository must not rely
on them. Where the public methods above name a variable in their error text,
that text is the human-facing contract; the constants are the implementation
detail that keeps those method refusal messages truthful.

**Deprecated in 3.2.0, removed in 4.0.0 (DEC-003).** The two-variable path these
constants name is replaced by the config path: the Layer-2 `MirrorConfig.github`
field declared by CFG-001 and resolved by `MirrorHandler.resolve_destination`
(see "Mirror destination resolution" above). The variables remain only as a
*deprecated override*. **Until removal in 4.0.0, the variable path requires a
Forgejo Actions variable store:** `GH_REPO_OWNER` (ORG scope) and `GH_REPO`
(REPO scope) are Forgejo Actions variables, and that path has no config-only
equivalent. A consumer that still resolves a destination through these variables
therefore depends on a Forgejo Actions variable store; the config path carries
no such dependency. The constants may change or move in a minor bump, and the
public methods' error text moves with them; at 4.0.0 the constants are removed.

## Release notes address an external reader (REL-011)

The release description a tag posts (the CHANGELOG entry for that version,
sliced out by the notes step of `.forgejo/workflows/forgejo-release.yml`) is a
document addressed at an **external** reader: operators of other repositories,
not the team that wrote the release. `scripts/release_notes_audience_gate.py`
enforces that audience. It reads the extracted notes and refuses, with a named
error that quotes each offending token and the line it appears on, any note
that carries an internal ticket reference whose prefix the caller has declared
via `--ticket-prefixes`. The refusal exits non-zero and the workflow runs the
gate on the extracted notes **before** any release object is created, so a
failing gate fails the release run.

**The engine classifies no prefix by itself.** The code-and-number shape
`[A-Z]{2,5}-[0-9]+` is shared by an internal ticket reference and by
identifiers the external reader legitimately needs — a CVE advisory id, an RFC
or ISO number, PEP-8, gRPC, and ordinary technical prose (`UTF-8`, `SHA-256`,
`TLS-1.3`, `HTTP-2`, `AES-256`). The shape alone cannot tell an internal project
code from an external identifier, and no deny-list of universal prefixes is
ever sound, because that set is open-ended (`UTF`, `SHA`, `TLS`, `HTTP`, `SSL`,
`AES`, `RSA`, `IEEE`, `PNG`, `JPEG`, ...). So the gate does not attempt the
classification: a shape match is refused only when its prefix is among the
prefixes the caller supplies as `--ticket-prefixes`.

`--ticket-prefixes` is optional and supplies the organisation's own tracker
prefixes, one per line, each an uppercase `[A-Z]{2,5}` token. ops-engine is the
template and ships **no** organisation vocabulary, so with no `--ticket-prefixes`
and no `--forbid-file` the gate refuses **nothing** — an organisation that
supplies no vocabulary gets no vocabulary check. That is the correct default,
not a hole. This repository's own release workflow *does* supply it (REL-021):
because ops-engine is a LangeVC repository, `.forgejo/workflows/forgejo-release.yml`
reads LangeVC's tracker prefixes (`LVC`, `OME`, `CORE`, `LNF`, `DST`, `REL`,
`CFG`, `FFR`) from the committed `.ops.yaml` and this repository's own notes
therefore stay gated. A layover declares its own prefixes in its own `.ops.yaml`
(`tracker_prefixes: [ ... ]`) and never edits this workflow; the vocabulary
always arrives from the config layer, never from the template. A
`--ticket-prefixes` file that is NAMED but missing or malformed (a line that is
not one uppercase 2-5 letter token) is a named refusal, never a silent skip that
would release without the tracker prefixes the organisation chose.

`--forbid-file` is optional and supplies organisation-supplied *withheld*
vocabulary terms, one per line — product names and project codenames that must
not reach an external reader — alongside the prefix set. ops-engine ships no
such terms, so the release workflow never passes the flag. `--forbid-file` and
`--ticket-prefixes` are independent: an organisation may run either alone, both
together, or neither. A forbid file that is present but malformed (a line that
is not a single whitespace-free term, or a path that does not resolve) is a
named refusal (`ForbiddenVocabularyError`), never a silent skip that would
release without the vocabulary the organisation chose.

The gate is **stdlib-only** and never imports `ops_engine` (REL-006): the bare
release runner carries neither yaml nor pydantic, so nothing outside the
standard library may execute there, and the gate's own tests likewise import
nothing outside the standard library.

## Tracker prefixes are organisation vocabulary (REL-021)

A tracker prefix (`LVC`, `OME`, `CORE`, `LNF`, `DST`, `REL`, `CFG`, `FFR` for
LangeVC) is organisation knowledge: a template cannot know one adopter's
tracker, exactly as ADP-010 established for organisation names and ADP-014 for
forge hosts. The release workflow once wrote LangeVC's prefix list as a literal
— `printf '%s\n' LVC OME CORE LNF DST REL CFG FFR > "$PREFIXES_FILE"` — into the
file every adopter inherits. That is the same Layer-1 violation the other
categories were externalised to fix, and it is now closed two ways:

- **The workflow reads the config layer.** `.forgejo/workflows/forgejo-release.yml`
  no longer names any prefix. Its audience-gate step reads a `tracker_prefixes`
  list from the committed `.ops.yaml` (the same Layer-3 file ADP-008 moved the
  release destinations into) and writes it one-prefix-per-line for the audience
  gate. With no `tracker_prefixes` declared — the correct template default, and
  the audience gate's own "refuse nothing" case — the file is empty and nothing
  is refused. A layover declares its own prefixes in its own `.ops.yaml`.
- **The boundary gate refuses a reintroduction.** `scripts/ci_variable_boundary_gate.py`
  gains `--ticket-prefixes PATH`, the same `--flag PATH` file route that supplies
  `--org-vocab`, `--ci-env` and `--dest-hosts` — no fourth vocabulary channel was
  invented. Armed with the organisation's prefixes, the workflow scan refuses a
  bare literal prefix token as `TrackerPrefixBoundaryError`, naming the file,
  the line, and the token. A prefix that is part of a ticket reference
  (`REL-021`), a variable (`$REL`, `${REL}`), or member access is not a literal
  and is not refused. With no `--ticket-prefixes` file the gate refuses nothing,
  unchanged.

The route is one and the default is unchanged: the vocabulary arrives from the
config layer, never shipped in the template, and an absent vocabulary is the
proven "refuse nothing" case — not a hole.

## Release titles and pre-releases (REL-022)

The release-title gate enforced in `.forgejo/workflows/forgejo-release.yml`
knew only the stable form, `Ops Engine vX.Y.Z`, and therefore refused an rc
title it did not understand. This section is the decision underneath the wider
pattern: what a pre-release means for publication, for how the forge marks it,
and for whether a layover pin may point at one. Widening the title pattern
without answering these questions would leave the gate honest about titles and
silent about everything else, so each of the three questions carries an answer:

**Does a pre-release publish to both forges, or only the canonical one?**

A pre-release publishes to both. The release job is a single build published to
every destination resolved from the committed `.ops.yaml` — Forgejo first, then
the GitHub mirror (release-gate.yml's destination boundary names both) — and a
prerelease title that passes this workflow's gates reaches that same
single-build path, so it is published to every configured destination, the
mirror included. The GitHub mirror release is a byte-for-byte derivative of the
canonical release produced in the same job, and a pre-release is not exempt:
no step in this repository restricts a prerelease to the canonical forge alone,
and none should, because a mirror consumer deserves the same pinned artefact as
a Forgejo consumer.

**Is it marked prerelease on the forge, and does anything downstream read that?**

Not supported. The engine model and both adapters expose a `prerelease` flag
and forward it to each forge's create-release API, but the release workflow
never turns that flag on for a prerelease tag: `publish_release` is invoked
with `prerelease` at its default of `False`, and no code derives `True` from a
`-rcN` tag. Nothing downstream reads a pre-release flag either. Recording the
wish that an rc title is visually marked as a pre-release on each forge would
claim a behaviour the wiring does not yet perform, so this answer is: prerelease
flagging is not supported today, and nothing downstream reads it. Making the
flag true for the taught `-rcN` form is a future, separate change — this task
only taught the title gate the form.

**May a layover pin ever point at one?**

Not supported. A layover's pin is compared against the engine's own declared
stable version (pin-drift-check reads `version = "d.d.d"` from pyproject.toml)
by numeric triplet only. A prerelease pin like `@v3.5.0-rc.1` does not parse to
a numeric triplet in that check, so no current path expresses a rule about
whether a layover may pin one — the check neither refuses it cleanly nor accepts
it. The decided policy is that a layover pins a stable release only, so a
prerelease pin is drift; but putting that policy into the numeric-only drift
check is not implemented, and is out of scope of this task, which changed only
the title gate.

## Test enforcement

`tests/test_public_surface.py` asserts, at CI time, that this declaration and
`ops_engine.__all__` agree: the set of names is identical and every name is
classified `contract`. It also derives, for each entry in the `methods` array,
the ordered positional-parameter names, the ordered keyword-only-parameter
names, which parameters are required versus defaulted, and the method kind
(instance/`classmethod`/`staticmethod`, sync/async) from the class in source
via `ast`, and compares them to this array — so a stale declaration that
disagrees with the code on any of those specific facts fails the suite before
any release. Signature dimensions **not** compared this way — defaults' values,
type annotations, `*args`/`**kwargs`, and the method body — can change without
this test noticing, and the semantic promises in prose above (case-sensitivity,
check order, "no network call before the double match") are likewise **not
machine-checked** anywhere.

## Compatibility note

The `MirrorHandler` resolution contract was corrected in this revision. The
previous wording (an `override`-wins precedence model with a `gated fallback`)
described a retired design and never shipped: neither `resolve_destination` nor
`prove_destination` is present in `v3.0.0`
(`git show v3.0.0:src/ops_engine/modules/mirror.py | grep -c resolve_destination`
is `0`, and the same for `CONTRACT.md`). This is the correction of an
unreleased declaration, not a compatibility event: no layover can pin either
method against a released version.
