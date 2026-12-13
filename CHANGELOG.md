# Changelog

## 3.8.4

Found in the first runs on 3.8.3 and already present on 3.7.4: a tag whose push event and create event start two runs in the same second (elementeer-mcp v2.5.2 and v2.5.7). The loser's upload to `uploads.github.com/.../releases/<id>/assets` answered 404, the destination was reported `failed`, and the report's `failure` was `null`, although the other run ended with every file stored.

- A 404 from an asset upload is retried once: the release is read again by tag, its current id is resolved, and its assets are listed. A file a concurrent run already stored is converged (same size and digest) or fails by name (other bytes); otherwise the file is uploaded to the current release. A second 404 stays `failed`. The release is never deleted or recreated.
- **Known limit:** the retry writes into whatever release the tag resolves to now. The title, notes and state of that release are not compared with this run's, on the create path and on every supplement path (where the decision to supplement was made about the release seen before the 404). A supplement that moved says so: `files landed on release_id=<id> after a 404 retry (that release's title and notes were not judged)`; a conflict after the retry names the release it was judged on. The 404 behaviour is measured on GitHub only; Forgejo's is not.
- `failure` in `ops-engine-release-attach-report/v1` is filled for every failed destination: `http=<status> path=<url path without query> release_id=<id> attempt=<n>` for an HTTP error, the error class and message otherwise. The schema stays v1; the key keeps its meaning and was already a string or `null`.
- Each upload attempt logs one line, `attach-attempt destination=<forge:repo> release_id=<id> attempt=<n> status=<http status|ok> duration_ms=<ms>`, so the next first runs can be read without the forge's UI.

Measured on a throwaway Forgejo 17.0.2 with two writers (the layover's `publish_release` and `release-attach`, both `skip_existing=True`) starting right after a `git push` of the tag, 400 paired runs:

- **Fixed:** a Forgejo create that answers `500` while no release is visible afterwards (by tag and in the list) is sent exactly once more. The create had raced the push handler that inserts the hidden tag row; by the second call the row exists and the create converts it (in the large test repository 8 of 50 tags otherwise ended with no release and both writers failed). Only a `500`, only when the lookup shows nothing, exactly one extra `POST` outside the generic request retry; the tag is never deleted or recreated. A `201` continues the create path, a `409` (or a `5xx` with the release now visible) is judged as a duplicate as before. A second `500` with nothing visible stays `failed`, and the failure says so: `http=500 path=... create_attempt=2 after_http=500 no release visible (tag row probably wedged)`.
- **Fixed, narrowed only:** Forgejo stores the same asset name twice. Before each upload, on the create path and on every supplement path, the release's files are listed again: a name already stored with the same size (digest where the forge exposes one) is not uploaded; other bytes fail the destination by name (`asset <name> differs (...)`), nothing is written next to it. A listing that fails leaves the upload as before. This **narrows the window and cannot close it**: two writers that both list before either uploads still both upload, because Forgejo has no unique asset name (measured on a local Forgejo with both writers starting together: the listing prevented 4 of 20 duplicates). The complete fix is one uploader per destination, a separate decision. A skipped upload logs `attach-skip destination=<forge:repo> release_id=<id> asset=<name> reason=already-stored`.
- **Fixed:** two creates can both answer `201` on the same Forgejo release (each converts the tag row); the last writer's title and notes stayed and both audits said `published`. After the uploads the release is now read back by tag; when its title or notes are no longer the ones this create wrote, it is judged like a duplicate answer (supplemented, or incomplete/failed naming the difference), and the audit line carries `http=201 existing_release_id=<id> changed_by_another_writer`. A fresh create reads its own text back and stays `published` (one extra `GET`); a read-back that fails or finds nothing keeps the outcome. The window stays open for an overwrite after the read-back.
- Measured and unchanged (LVC-326): the release list does not lose a release when more releases than one page share `created_unix`. In the measurement Forgejo 17.0.2 returned the list ordered by creation time and then `id`, both descending, identical on every walk (130 releases, 117 sharing one timestamp, three pages: 20 full walks and 390 lookups through the list fallback missed none, nor did 79 lookups during 60 concurrent tag-row conversions).

## 3.8.3

The six layovers each decided for themselves which destination a push mirrors; the rule differed from one bot to the next. The engine now carries the one rule: `mirror_push_destinations(repo_config)` returns exactly the `role: mirror` destinations declared `visibility: private` (empty means nothing to sync, so a layover knows when to sync), and `push_repo_event(repo_config, event, ...)` pushes the triggering ref to exactly those destinations. A repository with no `mirror` block is enabled; `mirror.enabled: false` pushes nothing; a public or undeclared destination is never pushed by this path (public destinations keep their mirror workflow); branch and tag pushes are treated alike. This rule does not change `MirrorHandler.process_event` or `MirrorHandler.push_event`.

The event push and the full state sync forced their refspecs, so a commit made directly on a destination could be overwritten. Neither path forces any more.

- A destination branch is replaced only if its tip is an ancestor of the new tip, or, on a push event, if it is exactly the previous source tip (the webhook's `before`). That second case, a rebased source branch, is pushed with `--force-with-lease` on that tip, so a commit that lands in the meantime survives too.
- An existing tag with another SHA is never moved by either path.
- A refused ref produces one audit line naming ref, destination and both SHAs: `mirror-refused ... sha=<new> mirror=<destination> reason=not-fast-forward|tag-exists nothing-pushed`. A full sync keeps its `mirror-ahead-kept` line for a head that contains the canonical tip. The other refs of a full sync are still pushed.
- **Changed behaviour:** a diverged destination branch is no longer overwritten by `sync_state` or `push_event`. A full sync knows no previous source tip, so a rebased branch whose push event was missed stays refused until someone resolves it on the destination.
- **Removed:** `Destination.overwrite_ahead`. No mirror push rewinds a destination. A configuration that still carries the key loads, warns (`FutureWarning`) and ignores it.
- The release path (`push_canonical_tag`) no longer force pushes a tag. A mirror tag on another commit is refused (`MirrorTagExistsError`); a tag on the same commit still gets the canonical object, under a lease. The repository's own `mirror.yml` and release workflow are not changed by this.
- `mirror_push_destinations` resolves destinations with `RepoConfig.resolve_destinations()`, so a repository that declares its mirror only through the deprecated `mirror.github` or `mirror.mirror_url` aliases is mirrored by the push rule too.
- A repository declared more than once (the same remote host and path, whatever the forge is called and however it is spelled; any role) is judged by its strictest declaration: undeclared beats `public`, which beats `private`. A `private` duplicate no longer pushes past the public gate in the push rule, `push_event` or `sync_state`. A `release` or `replica` entry without `visibility` therefore stops the push to a `private` mirror entry of the same repository.
- A push event reads the destination before it pushes; a destination that cannot be read is refused with `reason=destination-unreadable`.
- **Fixed:** two creators racing for the same tag on Forgejo (the layover and the release workflow) left the loser with `500 Internal Server Error` instead of `409`, and the engine reported `release-partial`. A `5xx` answer to the create call now counts as a duplicate when a lookup then shows the release; the existing release is judged like any other duplicate. A `5xx` with no release behind it stays a failure. If the winner is still uploading, the loser reports the release as incomplete (still `release-partial`), never as published.

Two new pieces prepare the scanner-check ring. Neither the gate nor the facade is called by any release, mirror or reconcile path in this version. Only configuration loading changes: the new `checks:` key is validated, and a configuration the rules below refuse fails to load, which a configuration that loaded under 3.8.2 can now do.

- **Check gate, not wired.** `ops_engine.modules.check_gate` reads named check verdicts (schema version 1) from the commit statuses of one designated identity and decides, per direction (`inbound`, `outbound`), whether the required checks are met for an exact commit SHA or `sha256:` file digest. A new optional `checks:` block in a repository's entry of the org configuration (Layer 2) declares the identity, the required checks per gate with mode `observe` (default; reports `would_block`, never blocks) or `enforce`, and time-boxed waivers (check, rule, subject, reason, expiry). In `enforce` mode a missing, failed, errored, foreign-identity or unreadable verdict blocks; a waiver excuses only a failing verdict whose listed rules are all waived, and lapses at its expiry. The block is accepted only there: `checks:` at org level and `checks:` in the repository's `.ops.yaml` (Layer 3) are refused at load, naming the key, so a repository cannot replace or loosen its own gate. An invalid block is refused too: an unknown key, a required check without an `identity`, a blank check name, a waiver whose `subject` is not a full lower-case SHA or `sha256:<64 hex>`, or an `expires` without a time zone. With no `checks:` block nothing is checked, as before. Nothing in the engine calls the gate yet and it fetches no statuses; a caller must supply them, so declaring `checks:` in `enforce` mode does not block anything in this version.
- **Scanner adapter facade.** The package `ops_engine.checks` offers one entry point, `scan(subject, profile)`, for a check workflow. It returns a versioned report (schema version 1) with the verdict `pass`, `fail` or `error`, through adapters for `betterleaks` and `osv-scanner`. An unknown tool, an unreadable output or a scanner warning about skipped content yields `error`, never `pass`. The scanner reads a throwaway copy of the subject, and the tool binary and its config are pinned by digest, so files in the subject cannot configure or silence the scan. No engine module imports the package, and it is not part of the promised public surface.

A repository can now declare which other endpoints may contribute to it. Nothing reads the declaration yet: no import path exists in this version, so declaring `sources:` changes no behaviour except what configuration loading accepts.

- **Optional `sources` block.** A list in a repository's entry of the org configuration (Layer 2). Each entry names a `forge` (`github` or `gitlab`; `forgejo` is canonical and refused as a source), a `repo` as exactly `owner/name`, and `accepts`, a list of `branches` and/or `pull_requests`. `accepts: [branches]` needs a non-empty `branches` list, and `branches` without `branches` in `accepts` is refused. A branch entry is a plain branch name (git ref-name rules; `HEAD` and `refs/...` refused) in one glob dialect: `*` matches any run of characters within one path segment and never crosses `/`; `**`, a bare `*`, `?` and `[` are refused. The same endpoint declared twice is refused.
- **Nothing is imported without a declaration.** A repository without `sources:` accepts no branch and no pull request from any other endpoint. The block declares an allowance, never an instruction.
- **Accepted only in one layer.** `sources:` at org level and `sources:` in the repository's `.ops.yaml` (Layer 3) are refused at load, naming the key.
- **Compatibility:** a configuration without `sources:` loads unchanged. An invalid block (unknown key, unknown forge, a `repo` that is not `owner/name`, unknown `accepts` kind, an invalid branch pattern, a duplicate endpoint) now fails configuration loading, which a configuration that loaded under 3.8.2 could not hit before.

## 3.8.2

A tag push has two publishers: the engine creates the release object, and the repository's release workflow builds the declared files and attaches them afterwards. The engine read the release back at once, found none of them and logged `partial publication ... missing` and `release-partial ... published=[]` for a release that was complete seconds later.

- On the tag-push path, a declared or manifest file that is absent and was not built by that run is `pending`, not failed, until the deadline (`release.manifest.deadline_minutes`, 60 by default), counted from the release's `published_at`. `ops-engine-release-attach` still requires every file at once.
- The release reconcile now checks releases that already exist: a declared file still absent after the deadline is logged as an error and listed in `failed_releases` on every cycle until it is attached. This applies to every tag since `reconcile.since`, so an older incomplete release shows up too. A repository with `release.reconcile: false` gets no later report from the engine.
- The release reconcile tolerates a tag cut before the repository had a `.ops.yaml`. Reading `.ops.yaml` at such a tag answered `404`, and the reconcile logged `release reconcile: <tag> ... failed` and listed the tag in `failed_releases` on every cycle. A missing file at the tag now means the organisation (Layer-2) configuration applies: a release that exists on those destinations is up to date, and nothing is published. Any other HTTP error reading the file is still an error.

The mirror's only fleet call site, `MirrorHandler.process_event`, was verify-only: it returned at the `mirror_url` check and never pushed, so a planning repository whose push was processed there never reached GitHub. `process_event` now pushes the mirror from the `destinations` configuration when there is no `mirror_url`, with the visibility gate keyed on each destination's declared visibility. A private destination receives the branch; a public destination refuses a branch whose reachable history touches a candidate planning path, naming each offence; and a destination whose visibility is not declared is refused before any push (fail closed) while the private destinations in the same list still receive it.

## 3.8.1

The manifest check read an existing multi-arch container image as absent. The ghcr probe sent `Accept: application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json`, and the registry answers `404 MANIFEST_UNKNOWN` to that header for an image whose tag points at an index. A repository that publishes a multi-arch image therefore showed a false pending inside `deadline_minutes` and a false red ghcr line after it, on every release; the same three versions of `ghcr.io/capacium/cap` (1.1.9, 1.1.10, 1.1.11) answered 404 to the old header and 200 to the new one.

- The ghcr probe's `Accept` header also lists `application/vnd.oci.image.index.v1+json` and `application/vnd.docker.distribution.manifest.list.v2+json`, so an index-only image is read as present. A `404` stays absent and any other non-200 answer stays unknown (`None`), unchanged from 3.8.0.
- `asset_manifest.py` no longer carries the eleven lint findings it had on its own (`Optional[X]` becomes `X | None`, one import order, `removeprefix`); no behaviour changes.

## 3.8.0

`ops-engine-release-attach` published only a subset of a repository's declared destinations, and only when it was asked to narrow a run. A workflow that selected a destination with `--destination FORGE:REPO` could publish to one forge alone, but a run without the flag always tried every declared destination and needed every credential. A repository whose release lives on GitHub alone therefore could not publish from a GitHub runner without also having, and partly setting up, a Forgejo destination.

- `--destination FORGE:REPO` selects the destinations a run resolves, credentials, publishes to and verifies, and is repeatable. Only the named declared destinations take part; the others are left untouched, so a run can carry one destination without any other. A selector that names no declared destination is a usage error that exits `2`, naming both the selector and the declared labels; without the option every declared destination is used.
- Every destination supplies its own credential from the environment variable it declares (`credential_variable`), and the runner populates only the variables it holds. A GitHub runner needs no Forgejo credential for a GitHub release: passing `secrets.GITHUB_TOKEN` as `GH_MIRROR_TOKEN` with `contents: write` on the job is enough to publish to a GitHub destination, and selecting it with `--destination github:org/name` keeps Forgejo out of the run entirely.
- An attach with **no notes source** (no `--notes-file`, no `--body-file`, no `--changelog-url` and no `forge_hosts`) no longer refuses a release the layover created. With nothing to compare the existing body against it does not compare: the body is **left untouched** (byte-identical to the layover's composed body, CHANGELOG link included), the declared files still missing are uploaded and the run exits `0`. An absent release is still created. With a notes source the body comparison and the refusal for a differing body stand.
- A `--destination` run is judged only for the `release.manifest` pieces that manifest assigns to the selected destination. `_judge_manifest_pieces` (`modules/release.py`) also read back every `release.assets` file that was not a manifest piece of the current label, so a GitHub-alone run demanded a ZIP the manifest assigns to `forgejo:...` and failed with "`...zip missing`" although the GitHub work built only the wheel. A declared file the manifest does not name keeps its REA-014 read-back rule. The narrowing is applied only to a run that carries `--destination`; without it every declared destination is judged exactly as before, and the report schema is unchanged.
- An asset upload that races a concurrent attacher converges instead of failing the destination. The supplement path listed a release's assets, planned the missing ones and uploaded them; a second attacher that stored the same file in between made GitHub answer the upload with its duplicate status (`422`, `already_exists`), which failed the destination although the release already held exactly that file. Every asset upload in `modules/release.py` now goes through one helper, `_upload_asset_converging`: on a `409`/`422` answer it re-lists the release and treats the same name with the same digest — or the same size where the forge exposes no digest (Forgejo) — as converged, so nothing is written twice and the file is present once. A different digest or size, or a name the re-listing does not show, still fails the destination naming the file; a stored file is never overwritten or deleted.

## 3.7.4

The Forgejo pull skipped a GitHub destination whose repository name differed from the Forgejo one only in letter case. The pull paired the two destinations by an exact string comparison, so `capacium/capacium` on Forgejo never matched `Capacium/capacium` on GitHub, and it then asked GitHub for the Forgejo spelling. A repository spelled differently on the two forges therefore mirrored nothing, silently.

- Destinations that differ only in case are now paired by the Forgejo pull. `capacium/capacium` pairs with `Capacium/capacium`, and `langevc/release-e2e` pairs with `LangeVC/release-e2e`; the comparison is on the repository path alone, ignoring case. Names that differ beyond case still do not pair, so an unrelated destination is never selected.
- The GitHub adapter is called with the GitHub destination's own repository spelling for the release lookup, the asset listing and the download, instead of the Forgejo spelling it was given.
- The pull reads a Forgejo asset back through its `browser_download_url`. A Forgejo asset carries no `url`, so the post-upload read-back failed with `KeyError: 'url'` and the destination ended failed although the file was there. The downloader now reads an asset without a `url` from its `browser_download_url` with the adapter's own credential, resolving relative URLs against the adapter's host and never sending the credential to a different host after a redirect; a GitHub asset keeps using its API `url` with the octet-stream header, and an asset with neither URL fails naming the asset.

## 3.7.3

`ops-engine-release-attach` retitled an existing release when a workflow called it without `--name-template`, even when the repository declares its own `release.name_template`. The command passed the derived default `{repo_name} {tag_name}` in place of an absent flag, so an attach that should keep a declared title rewrote it to the default — measured on the first elementeer-pro backfill, where both release titles were replaced and had to be restored by hand.

- An absent `--name-template` now follows the declared template, resolved in the order the layover uses: the flag, then the Layer-3 `release.name_template` from the repository's `.ops.yaml`, then the Layer-2 `release.name_template`, then the default. The two `release` blocks are read separately, never merged: a Layer-3 `release:` block that omits `name_template` leaves the Layer-2 template in force. A caller that passes the flag is unchanged; a caller that omits it and declares a template keeps the declared title instead of the derived default.
- A declaration that cannot be read is a usage error naming the failure, never a silent default, so a broken `.ops.yaml` cannot leave the author believing the declared template is in force.

## 3.7.2

`ops-engine-release-attach` now composes the release body itself when a workflow passes only the tag's notes. A release the layover created first carries the composed body — heading, CHANGELOG section, an optional install block and assets line, and a CHANGELOG link — while the command sent raw notes, so the existing release was refused with "notes differ" and a workflow-shaped release could not supplement it on either forge.

- The CHANGELOG link is derived from the forge host the repository declares in `.ops.yaml` (`forge_hosts`), never from `FORGEJO_BASE_URL`: on a runner that variable is the internal container address, and a link built from it would not match the body the layover wrote. `--changelog-url` overrides the derived link, and `--body-file` is still published verbatim. With neither a declared host nor a flag the command composes no link, and a body mismatch names both inputs that would settle it.
- The release gate reads the end-to-end verdict for the candidate commit from the default branch (PR 52), so a verdict committed after the tag still gates the release.

## 3.7.1

`ops-engine-release-attach` never told the engine which Forgejo instance to call. A destination on Forgejo was built with an empty address, and every request ended with "Request URL is missing an 'http://' or 'https://' protocol", so a repository whose release workflow calls the command could not publish to Forgejo. The command now reads the address from `FORGEJO_BASE_URL`, the variable the release workflows already export, and hands it to the engine.

## 3.7.0

One release chain across the canonical Forgejo and its GitHub mirror, assets included. A repository declares the files its release carries; the engine converges one release object per destination and verifies that every declared file is on it.

- A release block may declare `assets`. The repository builds the files, the engine attaches the ones a destination lacks and verifies the declared set on every destination.
- A duplicate create answer no longer ends the run: the engine continues with the release that exists. An existing release object, including one another publisher wrote, is converged to the intended state and is never deleted.
- `ops-engine-release-attach` is the one entry point for repository workflows: it attaches and verifies, writes a report (schema v1) and ends with documented exit codes. Without `--config` the destinations resolve from the repository's `.ops.yaml`.
- A release manifest names each asset's producer and deadline. A destination that has not been read yet is judged on the run's own clock and never turns red; a release stays pending until its deadline.
- Optionally, files built on GitHub can be pulled onto the Forgejo release (`forgejo_assets: pull`, off by default). The report carries `pulled`, `free_space` and `pending`.
- The engine composes the release body itself: the title, the CHANGELOG section and a link to the CHANGELOG, and the final body is gated.
- The release workflow has a `gate` job. A release object is created only when the repository carries a green end-to-end verdict (`e2e-verdict.json`) for the commit the tag peels to.
- The Forgejo asset listing ended in an endless loop when the forge ignored the `page` parameter. The page walk now ends when a page adds nothing new.

## 3.6.3

No change to the engine's behaviour. Release tooling of this repository only.

- The repository's own release workflows no longer write a release object; the release handler of the engine writes it on every destination.
- A durable check over the workflow trees of both forges fails when a workflow writes a release object, and the releasing workflow keeps its version gate.

## 3.6.2

A `name_template` declared in a release block was ignored. Neither `RepoConfig` nor `ReleaseConfig` declared the field, so pydantic dropped it, and a release was titled by the derived default instead of the product title the release title policy requires. The field is now declared on the model that both a layover `config.yml` release block and a repository `.ops.yaml` release block populate, and the webhook path resolves and gates it for each repository.

### The title form comes from the configuration

- **A `release.name_template` in a layover `config.yml` or a repository `.ops.yaml` is loaded** and reaches the rendered release name and the title gate. A repository that declares none keeps the derived default `{repo_name} {tag_name}`.
- **A template that does not render to the gated title form fails that repository by name** before any release object exists, and the other repositories of the same run keep running.

## 3.6.1

The `credential_variable` field on a release destination is now optional. The 3.6.0 loader refused a release destination without it, which broke the `.ops.yaml` of three public repositories whose release blocks declare no credential variable. The adapter factory already falls back from the variable name to the forge key, so the mandatory rule was stricter than the contract needs. A destination without `credential_variable` now resolves its credential by forge name, while a destination that declares the variable still uses it.

### The credential variable is optional

- **A release destination without `credential_variable` loads** from a repository `.ops.yaml` and from a layover `config.yml`, and resolves its credential by the forge key.
- **The P36-002 behaviour is unchanged.** A declared variable still wins, two destinations of one forge with different variables still receive different tokens, and a missing credential still fails that destination by name.

## 3.6.0

A release could reach a public mirror with a credential that was not the mirror's own, two publishers could race on one repository, and the release body was written on Forgejo only. The engine now refuses by path and blob, keeps one credential per destination off the command line, and writes the body on every release destination.

### The public mirror refuses by name

- **A visibility exception names one path and one blob.** Every other blob at that path is still refused.
- **A readiness report lists what a repository would refuse before it goes public.** `python -m ops_engine.modules.visibility_report` prints each path, blob and count, read-only, in pasteable form.

### One credential and one publisher per destination

- **Each destination uses its own credential, and no token appears in `git` argv.** The credential travels in the environment of the call.
- **A repository has one publisher.** The step reports `up_to_date` with `publishers` and `publisher_login` instead of racing a second one.

### The release body on every destination

- **Every release destination gets the body**, the GitHub mirror included; an RC tag never publishes as a final release.
- **The run summary names the body state per destination** — written, supplemented, already equal, or failed with the named difference — and a read-only drift check reports a release whose body is empty or lacks the CHANGELOG section, without writing.

## 3.5.2

A release created beforehand by the layover's ops bot made the release step fail, because its title and its files did not match what the build produces. The step now completes such a release instead of failing on it.

### An existing release is supplemented

- **A release made beforehand gets its title corrected and its missing files supplemented.** When its notes equal this build's notes and its title equals the release title after lowercasing and removing spaces, hyphens and underscores, the title is set to the release title and exactly the files it lacks are uploaded. Nothing is overwritten, re-created or deleted.
- **The same applies when the create call answers 409 or 422**, because the bot created the release a moment earlier.

### Differences stay errors

- **A release whose notes differ is left untouched and fails the destination**, and the notification names the difference. A title that differs by more than case, spaces, hyphens and underscores is treated the same way.
- **The step lists every destination** as published, supplemented or failed.

## 3.5.1

A release that already existed on a destination could be reported as a failure, and the dependency scan could stop a release over a finding that was not serious. Both now behave as intended.

### Existing releases are recognised

- **A destination that already holds the release is left alone.** A create call answered with 409 (Forgejo) or 422 (GitHub) means the release exists, whether it is published, a draft or a pre-release, so a second run changes nothing there.
- **An incomplete existing release is reported.** One with a different title or without this build's assets fails the run and the notification names what differs, with the HTTP status and the release id.

### The dependency scan decides by severity

- **A finding below CVSS 7.0 is listed and no longer stops the release.** A finding at 7.0 or above stops it, and a scanner failure stops it with its own message and exit status. The scanner's output is printed before the decision.

## 3.5.0

A release could be published without the checks that were meant to stand in front of it, a mirror could receive more than it should or lose commits it should have kept, and nothing could tell you which engine a layover was really running. The release path is now one path with its gates inside the engine, and the mirror paths refuse by name instead of failing quietly.

### One release path

- **The gates live in the engine.** `check_release_title`, `extract_changelog_section` and `check_release_notes_audience` are public functions with their own errors, and the release workflow loads them instead of carrying copies. A tag whose CHANGELOG has no section is refused rather than released with commit subjects as its notes.
- **A pushed tag publishes through the same gates** on every release destination, and the mirror tag must be the same object as the canonical tag (an annotated tag against a lightweight one is refused). A redelivered event is a no-op; a partial publication is audited and notified once.
- **Missing releases can be reconciled.** `ReconcileHandler.reconcile_release_tags` publishes the releases missing for existing tags. It considers only tags at or after `reconcile.since` and refuses to run without it.

### Mirrors refuse by name

- **A push event sends exactly the ref it names**, with the object it names. Nothing else moves or is deleted.
- **The visibility gate judges the whole reachable history** on every push path (event, state sync, reconcile). It never trusts the payload's `before` value, pushes the object it judged, and refuses unreadable history or a destination that declares no visibility.
- **A failed sync is reported as failed**, and a mirror that is ahead keeps its commits unless `overwrite_ahead: true` is set. The sweep never deletes the canonical default branch.
- **The engine ships no default paths for the visibility gate.** A public mirror destination without `visibility_candidate_globs` is refused when the configuration loads.

### The running version is visible

- **`get_runtime_identity()`** returns the version the process is running and the SHA-256 of the `config.yml` it loaded (`unknown` when it cannot be determined). The pin drift check reads `version` from a register entry's `health_url` and compares it with the pin; an unreachable or unusable answer is inconclusive and exits 3.

### Upgrading

- Exit code **3** of the drift check is new; a job that tells only success from drift must handle it.
- Tag pushes passed to `ReleaseHandler.process_event` need a `ReleaseContext`.
- `ReconcileHandler.reconcile_releases` is removed; use `reconcile_release_tags`.
- A repository that mirrors to a public destination must declare `visibility_candidate_globs`; a mirror destination on a forge other than GitHub or GitLab must declare `host`.

## 3.4.2

The check that guards a release could fail while the release published anyway, and the
host it compared against was never the one it was meant to compare against.

### A failing gate now stops the release

The gate and the publication ran as separate workflows on overlapping triggers, so they
could reach opposite conclusions without anything noticing. Two releases went out while
the gate that was supposed to guard them had failed. Publication now depends on the gate:
if it fails, nothing is published.

### The forge host comes from configuration, not from the runner

The gate refuses a canonical forge address written into a workflow instead of taken from
configuration. To do that it needs to know which host is yours — and it derived that from
the CI system's own server address, which on a self-hosted runner is an internal container
name rather than your forge.

The effect was worse than useless: a single-label name such as `forgejo` matches ordinary
code — a forge type, an HTTP header prefix, a package name — so the check refused the
project's own source while never once comparing against the real host. It now reads
`forge_hosts` from the repository's configuration, alongside the destinations and tracker
prefixes already declared there. Declare none and the check reports that it has nothing to
compare, which is the correct default rather than a hole.

A host register entry without a dot is refused by name. An internal address is not a
forge, and silently treating one as a forge is how this defect survived two releases.

## 3.4.1

A release tag on a mirror could point at the wrong commit, and the release notes gate
carried one organisation's tracker vocabulary inside the template.

### The mirror tag follows the release, not the branch

Publishing created the mirror's tag through the forge API. When that tag did not yet exist
on the mirror, the forge created it at whatever the mirror's default branch happened to
point at — so the tag could name a version whose source said something else. Installing
from such a tag delivered the older code under the newer name.

The canonical tag is now pushed to the mirror before the release is created, so the forge
finds it and uses its real target. After publishing, both tags are resolved to their
commits and compared; a mismatch refuses the release by name and reports both.

**If you install this package by tag from a mirror, re-resolve your pin.** A tag fetched
before this version may not point where its name suggests.

### The release notes gate learns your tracker, not ours

The gate that keeps internal ticket references out of a published release read its list of
tracker prefixes from a line written into the workflow itself. Those prefixes belonged to
one organisation, so an adopter inherited a gate tuned to somebody else's issue tracker.

The prefixes now come from the repository's own configuration, the same place the
publication destinations already come from. Declare `tracker_prefixes` to have your
references refused; declare nothing and nothing is refused, which is the right default for
a project that does not use ticket prefixes at all.

### Pre-release tags are understood, and what they mean is written down

The release title check knew only `vX.Y.Z`, so a release candidate tag was refused by a
gate that could not read it. It now accepts `vX.Y.Z-rcN` and still refuses a marker
without a number, a trailing hyphen, an uppercase variant and anything else that only
looks like one.

What a pre-release means is answered rather than left to the reader. It publishes to every
configured destination, mirrors included, because a mirror consumer deserves the same
pinned artefact. It is **not** flagged as a pre-release on the forge — the capability
exists in the adapters but nothing sets or reads it — and a pinned dependency should not
point at one.

## 3.4.0

Publishing a release to several forges no longer requires one credential to serve them
all, and a credential no longer prints itself.

### A credential per destination

The adapter factory can be given a different credential for each destination, keyed by
forge. A release that publishes to two forges holding two distinct tokens no longer has to
construct its adapters by hand. A destination whose forge has no credential in the mapping
is refused by name rather than attempted unauthenticated.

### Credentials no longer render their secrets

A credential value used to render its token and its webhook secret in clear text through
every standard string form: an f-string, `str()`, `repr()` and `%s` formatting. Any log
line or traceback that touched one exposed both. All four forms are redacted now.

If you hold logs from an earlier version that touched a credential, treat the secrets in
them as exposed.

### The package holds no organisation knowledge

Resolving destinations, publishing and mirroring take their targets from configuration.
The package names no organisation and reads no continuous-integration environment of its
own, and a check refuses the reintroduction of either — in the package and in the
command-line tools alike — while leaving the public forge hosts an adapter legitimately
needs.

### What the source distribution carries is now stated

The published source archive ships the package and the metadata needed to build it. Tests
and the pinned dependency set are deliberately not part of it: verification happens from
the repository, and the byte-identical build guarantee holds for a checkout rather than
for the archive. The archive's contents are asserted by a test, so an unintended addition
fails the build.

## 3.3.0

The adapter factory no longer rejects the default, so publishing a release needs no webhook
secret it would never read. The release workflow now publishes through that same path, and the
source distribution ships exactly the package.

### Constructing an adapter no longer needs a webhook secret

The two forge adapters guarded the webhook secret in their constructor, so building an adapter —
for publication, which never parses a webhook — refused to run without a secret it would never
use. The guard now lives in the signature check, the one place per adapter that actually reads
the secret: an adapter constructs without one, while an unsigned incoming webhook is still
refused.

### The release workflow calls the engine to publish

The release workflow no longer reimplements publication with a sequence of API calls. It hands
the built release and its assets to the engine's release handler, which creates the release and
attaches every artifact to each configured destination. The mirror API host and repository are
no longer written as fixed values in the workflow; destinations are resolved from configuration.

### The source distribution ships exactly the package

A tagged release's source archive previously swept in the repository's neighbouring directories.
It now lists precisely which files it publishes, and a regression test fails the build if a stray
top-level entry is added back.

### Housekeeping

The release module's factory maps a destination's forge to its adapter, and refuses an unknown
forge with a named error instead of guessing.

## 3.2.0

The mirror destination is now declared in your configuration as a list, and every release ships
files that can be verified.

### Mirror destinations are now a list

A mirror destination is expressed as a `destinations` list whose entries carry a `forge`, `repo`,
`role`, and `visibility`. The forge is a value inside each entry instead of part of the key name,
so a configuration that mirrors only to GitHub (or only to GitLab) can express a destination for
the first time.

```yaml
destinations:
  - forge: github          # github | forgejo | gitlab | local
    repo: your-org/your-repo
    role: mirror
    visibility: public
```

Nothing promised in 3.1.0 is removed: the earlier forms still resolve into this list, but each is
deprecated and will be removed in 4.0.0.

- `mirror.github` (with `mirror.visibility`)
- `mirror_url` (with `mirror.primary_forge`)
- a `mirror` section that sets neither

Resolving any of them, or importing the `MIRROR_OWNER_VARIABLE` / `MIRROR_REPO_VARIABLE`
constants, emits a `DeprecationWarning` naming 4.0.0 as the removal version. The earlier
variable-based override keeps working until then.

### Per-repository overrides now load

The `.ops.yaml` per-repository override file is now read. It takes precedence over the
organisation-level configuration; an absent file is the normal case, and a malformed one is
refused with a named error instead of being ignored.

### Resolution is pure, and the tools read configuration

Resolving a destination reads your configuration and makes no network request, and it carries no
built-in assumptions about any particular organisation. The command-line tools that audit and
propose mirror destinations now read their targets from configuration files, so they no longer
depend on any CI provider's variable store.

### Configuration fields are no longer silently dropped

Mirror fields you write that were previously ignored are now declared and respected during
loading, rather than being discarded.

### Releases ship verifiable files

Every tagged release now publishes four files to the primary forge and to its GitHub mirror, from
one build:

```
ops_engine-X.Y.Z-py3-none-any.whl
ops_engine-X.Y.Z.tar.gz
SHA256SUMS
sbom.cdx.json        (CycloneDX SBOM)
```

The build is reproducible against a committed constraints file: two builds of one tag produce
byte-identical artifacts. The SBOM is scanned against a vulnerability database, and the release
fails above a stated severity threshold. Consumer-side dependency resolution is unchanged.

## 3.1.0

The mirror destination is now a contract of two variables instead of one, and
the tooling can create it rather than only update it. `GH_REPO_OWNER` at
organisation scope names the GitHub owner; `GH_REPO` at repository scope names
the full `owner/repo` destination. Both are required, neither wins over the
other, and their agreement is checked first: `GH_REPO`'s owner prefix must
equal `GH_REPO_OWNER` in a case-sensitive comparison, evaluated before any
GitHub request. Only then is the destination proven to exist and proven to be
owned by the configured owner.

Why a minor bump: the Python surface grew only by addition. `MirrorHandler`
gains two methods that did not ship in 3.0.0, so no consumer is pinned to the
retired single-variable shape. Consumers act only when they choose to call the
new methods.

### The owner is not derivable, so it is declared

Across mirrored organisations the GitHub owner cannot be computed from the
Forgejo organisation name: some stay lowercase, some capitalise a letter, some
change casing entirely. No casing rule produces all of them, and because the
double match is case-sensitive, a normalised owner fails the very preflight it
was written to satisfy. Owner and destination are therefore carried verbatim,
with whitespace stripping as the only permitted change.

`MirrorHandler.resolve_destination(*, gh_repo_owner, gh_repo)` refuses an unset
owner, then an unset repo, then a double-match disagreement — each naming the
variable, its scope, and the value it expected. There is no fallback: an
unresolvable destination is a refusal, never a computed candidate.
`prove_destination` is unchanged in behaviour, still proving existence and
ownership as two independent questions, because reachability is not ownership.

### The tooling can create the variable, not only overwrite it

The mirror-destination proposal tool reads the organisation-scope
`GH_REPO_OWNER`, proposes `<owner>/<name>` per repository, and on
`--apply --confirm` writes the repository-scope `GH_REPO`: it creates the
variable where absent, updates it where present, and makes no request at all
where the stored value already equals the target. The absent case is the one
that matters — across the destinations measured, almost all repositories lacked
the variable and needed it created.

Where two organisations resolve to one GitHub owner, a shared destination is
settled first-come-first-served: a repository that already carries `GH_REPO`
wins, and among unconfigured ones a stated stable order decides. The loser is
never written and is reported with its competitor and the shared destination,
so its mirror refuses loudly on an unset variable rather than two repositories
pushing over each other.

### The audit reports the world as it is

The mirror-destination audit tool classifies every repository against the live
GitHub organisation. A repository whose `GH_REPO` disagrees with its
organisation's `GH_REPO_OWNER` is its own outcome — not "reachable" and not
"unreachable", because the workflow refuses it before asking GitHub at all.
Both tools take the full destination verbatim; the earlier recomposition that
duplicated the owner prefix is gone, so the correctly configured repositories
are no longer reported as broken.

### The public declaration is machine-checked

The contract document moves to schema 2 and carries a `methods` array for the
mirror methods it promises. A test derives the ordered positional and
keyword-only parameter names, which parameters are required versus defaulted,
and the method kind from the source and compares them to that array, so a
stale declaration fails CI. What the check does **not** cover is named in the
document itself: default values, type annotations, other decorators,
`*args`/`**kwargs`, and the method body — including the semantic promises about
case sensitivity, check order and no network call before the double match.
Those remain prose, and the text says so rather than implying a guarantee it
cannot carry.

### Housekeeping

The default branch is `main`; the old default branch name no longer exists on
either forge. A webhook ingress test that asserted a refusal from the retired
`lower_name` design is rewritten to assert the refusal that exists — neither an
org-form `full_name` nor `owner.username` yielding an org — so the guard
survives while the stale assertion does not.

## 3.0.0

**Breaking.** Organisation keys in `config.yml` are now canonical Forgejo
`lower_name` values. An organisation keyed with display casing (for example a
mixed or capitalised spelling) no longer resolves; it must be the lowercase form,
with the display spelling kept as an attribute. Run the migration script before
upgrading: it lowercases existing keys, preserves the old spelling as
`github.login`, and fails loudly on a collision rather than letting one key
silently win. It reads the org keys from the top-level layout every production
deployment uses (as well as an explicit `orgs:` mapping), so `check` reports
the real key count instead of `0`, and a config from which no org keys can be
read is a named, non-zero read failure — never a result the operator is meant
to trust.

Why a major bump: the Python contract surface changed additively only, but
`config.yml` is the contract that deployments actually consume, and they have
to act. A migration script is the admission that consumers must act, so the
version says so.

### Organisation identity is data, not string interpolation

- The webhook ingress derives the canonical org key from `repository.full_name`
  (the `org/repo` form Forgejo actually sends, already lowercase) and falls back
  to `owner.username`. Previously a case mismatch made `get_repo_config` return
  nothing, so the `ReleaseHandler` never ran.
- **Correction:** the original 3.0.0 entry claimed the key was derived from
  `lower_name` and "measured on a release payload". That measurement did not
  take place — `lower_name` is a column of Forgejo's database schema
  (`user.lower_name`), not a field of the webhook payload, and the claim was
  written against the schema, not against a captured payload. The corrected
  derivation is verified against a captured push payload.
- `forgejo.display_name` and `github.login` are attributes under the canonical
  key, never lookup keys.
- Release names come from a configured `name_template`, not from
  `repo.split('/')[-1]`. The convention renders identically on Forgejo and
  GitHub. The generic template ships `orgs: {}` and carries no product name.
- Every repo reference resolves through the canonical key path; a configured
  target that does not resolve fails the config load rather than the dispatch.

### Configuration is typed at the boundary

- `mirror` and `notifications` are returned as `MirrorConfig` and
  `NotificationConfig`, never as raw dicts. The previous behaviour raised
  `'dict' object has no attribute 'enabled'` on every push and sent the event to
  the dead-letter queue.
- A section that cannot be typed fails with a named `ConfigSectionError`
  identifying the section, instead of surfacing as an `AttributeError` later.

### Release reconciliation

- A tag that exists without a release is detectable and repairable without
  deleting or recreating the tag.
- Release and mirror state are queryable as records.

### Release gate

- `check-tag` strips the `v` prefix, as its docstring always claimed and its code
  did not: `check-tag v2.4.3` against source of truth `2.4.3` now passes.
- A prerelease tag can be gated when the caller allows it, and is refused with a
  named error when it does not — previously any `-rc.N` was rejected as "not
  semver" before the tag was ever compared.

### Public surface

- The contract document declares which exported names are contract and which
  are internal, and what a minor versus a major bump may change. A name absent
  from the declaration is not promised. A test asserts the declaration and
  `__all__` agree at CI time.

### Template purity

- The release-name gate reads its expected pattern from configuration; the
  product name no longer sits hard-coded in the generic template.


## 2.2.0

### `version-sync.py` — declare where a repo keeps its version

Generic tooling, moved here from `langevc/lvc-ops` because it belongs to the
open base rather than behind one org's privacy boundary. It carries no
organisation, host or product name — 266 lines, zero references to any of
them — and anyone can use it unchanged.

A repository declares its version locations in `.version.yaml`:

```yaml
schema: 1
source_of_truth: pyproject.toml
locations:
  - path: pyproject.toml
    pattern: '^version\s*=\s*"(\d+\.\d+\.\d+)"'
    required: true
```

- `check` — every required location agrees with the source of truth
- `check-tag TAG` — the same, plus the tag equals the source of truth
- `bump VERSION` — write the new version to every declared location

The declaration stays in the consuming repository: the tool is generic, the
version locations are not. That split is the point.

### Why it moved

It lived in a private ops repository and was fetched at runtime by release
gates in other organisations. Those fetches got an HTML login page with HTTP
200 and reported success — a release gate then died on
`SyntaxError: <!DOCTYPE html>` three steps later. Here it is reachable from
the public mirror without a credential, which removes the cross-organisation
dependency instead of papering over it.


All notable changes to ops-engine are documented in this file.

## [2.1.2] — 2026-06-04

### Fixed

- **HealthMonitor**: actually declare `pyyaml>=6.0` as a runtime dependency.
  v2.1.1 claimed to fix this in the CHANGELOG but the corresponding edit to
  `pyproject.toml` never landed (silent Edit-call failure during release).
  This release is the real fix. Symptom on consumers without transitive
  pyyaml: `ModuleNotFoundError: No module named 'yaml'` at first module run.

## [2.1.1] — 2026-06-04

### Fixed

- **HealthMonitor**: declare `pyyaml>=6.0` as a runtime dependency. The
  module imports `yaml` to parse the consumer's `config.yml` but the
  package only listed `pydantic` + `httpx` in `dependencies`. Triggered
  `ModuleNotFoundError: No module named 'yaml'` on first run for any
  consumer that didn't already have pyyaml installed transitively.

  (Note: the CHANGELOG entry above was correct but the corresponding
  `pyproject.toml` edit did not land — see 2.1.2.)

## [2.1.0] — 2026-06-04

### Added

- **HealthMonitor**: Scheduled HTTP probes with pluggable sinks
  - Probe targets defined in consumer's `config.yml` (URL, expected status, optional JSON-field assertion)
  - Sinks: `stdout` (CI log), `file` (per-run log file), `webhook` (POST JSON), `github_issue` (label-targeted)
  - Replaces the anti-pattern of writing health-check log entries back to the source repo via auto-commit
  - Module entry point: `python -m ops_engine.modules.health_monitor --config <cfg> --org <name>`
- **MigrationRunner**: Forward-only SQL migration runner
  - Discovers `*.sql` files in a directory, ordered lexicographically
  - Tracks applied migrations + checksums in `schema_migrations` table
  - Detects checksum drift (file edited after apply) → hard fail
  - Safely handles `CREATE INDEX CONCURRENTLY` (each statement outside the migration transaction)
  - Pluggable adapter (`[postgres]` extra ships psycopg2 fakeable adapter; SQLite trivially addable)
  - Test suite: apply-pending, checksum-mismatch, concurrent-index, idempotent, lock-timeout
- **Module-side config loader** (`ops_engine.config_loader`): validates per-module section in consumer's `config.yml`

### Changed

- `README.md`: lists both new modules in the Modules table

## [2.0.0] — 2026-05-25

### Added

- **ReleaseHandler**: Automated release creation on tag push with CHANGELOG.md parsing, tag pattern matching (`fnmatch`), and idempotency via `release_exists()` check
- **MergeHandler**: Auto-merge PRs when CI passes and trigger label is present, supports `check_suite`, `check_run`, `status`, and `pull_request` labeled events
- **MirrorHandler**: Cross-forge mirror drift verification comparing HEAD SHA between primary and mirror forges with configurable drift timeout
- **NotificationHandler**: Multi-channel notification dispatch (webhook, Slack, Discord) with event filtering, built-in templates, and delivery deduplication
- **ChangelogParser**: Extracts version-specific release notes from CHANGELOG.md files, supports multiple header formats
- **QueueManager v2**: Bounded async queue with backpressure (`max_queue_size`), retry with configurable `max_retries`, dead letter queue, `QueueMetrics` tracking, and graceful shutdown with 30s drain timeout
- **EventDeduplicator**: In-memory webhook dedup cache supporting GitHub (`x-github-delivery`), Forgejo (`x-forgejo-delivery`), and Gitea (`x-gitea-delivery`) delivery headers
- **Config models**: `ReleaseConfig`, `MergeConfig`, `MirrorConfig`, `NotificationConfig`, `NotificationChannel` — all Pydantic v2 with org-level inheritance (mirror is repo-specific only)
- **ForgeAdapter v2 methods**: `create_release()`, `create_tag()`, `merge_pull_request()`, `get_pull_request()`, `get_ci_status()`, `get_file_content()`, `get_latest_commit_sha()`, `release_exists()`

### Changed

- **GithubAdapter**: Rewritten with real `httpx` async HTTP, lazy client init, exponential backoff retry (3 attempts on 429/502/503), HMAC-SHA256 webhook verification
- **ForgejoAdapter**: Rewritten with real `httpx` async HTTP for Gitea-compatible API, label-name-to-ID resolution, configurable base URL for self-hosted instances
- **QueueManager**: Complete rewrite from simple queue to production-grade bounded queue with metrics, retries, and dead letter handling

## [0.1.0] — 2025-05-18

### Added

- Initial release: QueueManager, ForgeAdapter (GitHub + Forgejo), TriageHandler, StaleHandler, DispatchHandler
- 3-Layer architecture (OSS Core, Org Layover, Repo Override)
- Pydantic config loader with YAML support
