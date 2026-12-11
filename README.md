<h1 align="center">Ops Engine</h1>

<p align="center">
  <em>Event-driven multi-org release orchestration for GitHub and Forgejo.</em>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-3.8.3-blue.svg" alt="Version 3.8.3">
  <img src="https://img.shields.io/badge/python-3.10+-blue.svg" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/License-Apache%202.0-green.svg" alt="License: Apache 2.0">
  <img src="https://img.shields.io/badge/architecture-config--driven-orange.svg" alt="Architecture: Config-Driven">
</p>

---

> [!NOTE]
> **Public mirror.** The canonical repository is hosted on our self-hosted git.
> This GitHub copy is a read-only mirror kept in sync for visibility and
> installation. Bug reports are welcome via Issues; pull requests are applied
> upstream and synced back here.

## The Problem

When managing multiple organizations and repositories, relying purely on GitHub Actions for organizational hygiene quickly drains runner capacity and exhausts API rate limits. Beyond that, release automation, auto-merge, and cross-forge mirror verification require custom glue code scattered across repos.

## The Solution

`ops-engine` is a pure-infrastructure Python framework that captures incoming webhooks from git forges, places them in a bounded async queue, and processes them through configurable handler modules. Zero business logic — all behavior is driven by YAML config.

### Modules

| Module | Description | Trigger |
|--------|-------------|---------|
| **Rate Limit Queue** | Bounded async queue with backpressure, retry, dead letter, and metrics | Always |
| **Triage & Auto-Labeling** | Labels PRs and issues based on title keywords | Webhook |
| **Stale Cleanup** | Marks and closes old issues across all orgs | Cron |
| **Dependency Triggers** | Fires `repository_dispatch` on downstream repos when upstream releases | Webhook |
| **Cron Dispatcher** | Centralized sequential cron (CodeQL, etc.) | Cron |
| **Release Automation** | Creates GitHub/Forgejo releases on tag push with CHANGELOG parsing | Webhook |
| **Auto-Merge** | Merges PRs when CI passes and trigger label is present | Webhook |
| **Mirror Verification** | Verifies cross-forge mirror sync (Forgejo ↔ GitHub) | Webhook |
| **Notifications** | Multi-channel alerts (webhook, Slack, Discord) with event filtering | Event |
| **Event Deduplication** | In-memory webhook dedup for GitHub, Forgejo, and Gitea delivery IDs | Always |
| **Health Monitor** | Scheduled HTTP probes with pluggable sinks (stdout / file / webhook / GitHub Issue). Replaces the anti-pattern of committing health logs back to the source repo. | Cron |
| **Migration Runner** | Forward-only SQL migration tracker with `schema_migrations` table, drift checks, lock-timeout backoff, and `CREATE INDEX CONCURRENTLY` handling. Optional `[postgres]` extra. | Cron + Manual |

---

## Architecture: The 3-Layer Model

```
Layer 1: ops-engine (this package — pip install)
  QueueManager, ForgeAdapter, Handler Modules, Config Models

Layer 2: xyz-ops (your org layover — private repo per org)
  FastAPI app, config.yml, webhook endpoints, cron loop

Layer 3: .ops.yaml (per-repo overrides — optional)
  Repo-specific config that overrides org defaults
```

`ops-engine` has **no dependency** on any specific CI system, AI tool, or orchestration framework. The interface is the webhook. A `git push --tags` produces the same result regardless of what triggered it.

**Exception — mirror destination.** As of 3.2.0 the mirror
destination is resolved from the config layer (`MirrorConfig.github` →
`Destination`, `resolve_destinations`), so on its primary path the mirror
feature requires no CI-specific mechanism. The cross-org operator
tools (`scripts/mirror-destination-audit.py`, `scripts/mirror-destination-
propose.py`) take the org set as repeated `--config` paths and resolve each
repository's destination from that config — no Forgejo Actions variable is read
on their primary path, which removed the last in-repo consumer of the two
variable constants.

The remaining, named exception is the deprecated **override** that a consumer of
the library can still trigger, plus the live `.forgejo/workflows/mirror.yml`
files, which still read `vars.*`: the two Actions variables `GH_REPO_OWNER` /
`GH_REPO` are Forgejo Actions variables, so a consumer that resolves a
destination through that legacy path depends on a Forgejo Actions variable
store. Both are Forgejo-Actions-specific and are removed — the override at
4.0.0, the workflow reads by migrating onto the config destination —
which returns the sentence fully true.

---

## Quickstart

```bash
pip install git+https://github.com/LangeVC/ops-engine.git
```

### Layover Example

```python
import asyncio
from fastapi import FastAPI, Request
from ops_engine import (
    QueueManager, QueueMetrics, EventDeduplicator,
    TriageHandler, ReleaseHandler, MergeHandler,
    OpsEngineConfig,
)
from ops_engine.adapters.github_adapter import GithubAdapter

app = FastAPI()
queue = QueueManager(rate_limit_delay_seconds=1.0, max_queue_size=1000)
dedup = EventDeduplicator()
adapter = GithubAdapter(token="...", webhook_secret="...")

config = OpsEngineConfig(...)  # loaded from config.yml

@app.post("/webhooks/github")
async def github_webhook(request: Request):
    headers = dict(request.headers)
    payload = await request.body()

    # Dedup
    delivery_id = dedup.extract_delivery_id(headers)
    if dedup.is_duplicate(delivery_id):
        return {"status": "duplicate"}

    # Verify signature
    if not adapter.verify_signature(payload, headers):
        return {"status": "invalid"}, 401

    event = await adapter.parse_webhook(headers, payload)
    repo_config = config.get_repo_config(org, repo)

    # Enqueue handlers
    if repo_config.release and repo_config.release.enabled:
        await queue.enqueue(adapter, event,
            lambda a, e: ReleaseHandler.process_event(a, e, repo_config.release))

    if repo_config.auto_merge and repo_config.auto_merge.enabled:
        await queue.enqueue(adapter, event,
            lambda a, e: MergeHandler.process_event(a, e, repo_config.auto_merge))

    return {"status": "queued"}
```

---

## Config Reference

All modules are configured via YAML in your org layover's `config.yml`:

### Release

```yaml
release:
  enabled: true
  trigger: "tag_push"         # tag_push | merge_label | both
  tag_pattern: "v*"           # fnmatch pattern
  changelog_path: "CHANGELOG.md"
  draft: false
```

### Release Attach CLI

`ops-engine-release-attach` is the one command a repository workflow calls after
its build. It finds or creates the release, converges it on every destination,
attaches the built files and verifies the declared asset set:

```bash
ops-engine-release-attach --repo org/name --tag vX.Y.Z --artifacts dist/ \
  --notes-file notes.md [--destination FORGE:REPO ...]
```

Each destination supplies its own credential from the environment variable it
declares (`credential_variable`); the runner populates only the variables it
holds. Use `--destination FORGE:REPO` (repeatable) to narrow a run to the named
declared destinations — for example `--destination github:org/name`. Only the
selected destinations are resolved, credentialed, published to and verified. A
selector that names no declared destination is a usage error that exits `2` and
names both the selector and the declared labels. Without the option every
declared destination is used.

On a GitHub runner the built-in token is enough for a GitHub destination: pass
`secrets.GITHUB_TOKEN` as `GH_MIRROR_TOKEN`, grant `contents: write` on the
job and select the destination. No Forgejo credential is set or read:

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

The composed release body carries a CHANGELOG link. That link is derived from
the forge host the repository declares in its `.ops.yaml` (`forge_hosts[0]`),
never from `FORGEJO_BASE_URL` — on a runner that variable is the internal
container address (for example `http://forgejo:3000`) and a link built from it
would not match the body the layover wrote. Two flags take precedence over the
derived link:

- `--changelog-url` names the CHANGELOG link explicitly and overrides the value
  derived from `forge_hosts`.
- `--body-file` publishes a composed body verbatim, so neither the derived link
  nor `--changelog-url` reaches it.

With neither a declared `forge_hosts` entry nor `--changelog-url`, the command
composes no link.

A run with **no notes source** — no `--notes-file`, no `--body-file`, no
`--changelog-url` and no `forge_hosts` — has nothing to compare an existing
release's body against, so it does not compare it; the existing body is
left untouched, byte-identical to the body a layover composed, while the
declared files still missing are uploaded and the run exits `0`. An absent
release is still created. With a notes source the body comparison stands: a
body that differs from the supplied notes fails the destination and nothing
is written.

### Auto-Merge

```yaml
auto_merge:
  enabled: true
  trigger_label: "auto-merge"
  merge_method: "squash"      # squash | merge | rebase
  required_checks: ["test", "lint"]
  delete_branch: true
```

### Mirror Verification

```yaml
mirror:
  enabled: true
  primary_forge: "forgejo"    # forgejo | github
  mirror_url: "github.com/org/repo"
  verify_on_push: true
  max_drift_seconds: 300
```

### Notifications

```yaml
notifications:
  enabled: true
  channels:
    - type: "slack"           # webhook | slack | discord
      url: "${SLACK_WEBHOOK_URL}"
      events: ["release", "mirror_drift"]
```

### Migration Runner

Forward-only SQL migration tracker. Install the optional Postgres driver
(`pip install 'ops-engine[postgres]'`) on layovers that use this module. One
target per service; the layover wires `check_pending()` to its cron loop and
`apply_pending()` to an admin endpoint.

```yaml
migrations:
  <service-name>:
    db_url_env: SERVICE_DB_URL
    source:
      type: git              # git | local
      url: https://github.com/Org/service.git
      ref: main
      subpath: migrations
      token_env_var: GITHUB_APP_TOKEN
    table_name: schema_migrations
    lock_timeout: 5s
    max_retries: 5
    check_interval_seconds: 900
    mode: manual_apply       # manual_apply (safe) | auto_apply (ephemeral only)
```

The runner stores `(version, applied_at, checksum, applied_by)` in the
configured table, detects file drift via sha256 checksums, retries on
`lock_timeout` with backoff `[2, 5, 10, 20, 30]s`, and automatically pulls
`CREATE INDEX CONCURRENTLY` out of the per-file transaction (Postgres
requirement). The siblings `lvc-ops` and `fusionaize-ops` layovers can opt in
by adding the same `migrations:` block — only `capacium-ops` wires it today.

### Config Inheritance

Org-level defaults are inherited by all repos. Repo-level config overrides org defaults. Mirror config is repo-specific only (no org inheritance).

```yaml
MyOrg:
  # Org defaults — inherited by all repos
  auto_triage:
    add_needs_triage_label: true
  stale_management:
    days_until_stale: 60

  repositories:
    my-repo:
      release:
        enabled: true
        trigger: "tag_push"
      # Inherits org-level auto_triage and stale_management
```

---

## Development

```bash
git clone https://github.com/LangeVC/ops-engine.git
cd ops-engine
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest tests/ -v
```

The `dev` extra (pytest, pytest-asyncio, respx, ruff) is for developing this
source checkout, which carries `tests/`. `pip install -e ".[dev]"` targets a
checkout; the published source distribution does not ship the test suite or
toolchain fixtures, so run the suite against a checkout, not an unpacked
distribution.

## Distribution

The published source distribution (`.tar.gz`) carries exactly one thing: the
`src/ops_engine` package tree, `pyproject.toml`, `README.md`, `LICENSE`, and
`.gitignore` (admitted by the build backend, not by an allowlist rule). It does
**not** carry `tests/`, `scripts/`, `docs/`, or `.forgejo/` — those are this
repository's development and CI content, verified in CI over the checkout that
made the artifact. It also does not carry `constraints.txt`, the committed file
that pins the release build's dependency resolution. Reproducibility therefore
holds **from the source checkout**: two builds of one tag from a checkout that
installs and pins the committed build set produce byte-identical archives.
Reproducible-from-artifact is not claimed, because the file that makes the build
deterministic does not ship with the artifact — building a wheel from the unpacked
sdist reproduces the wheel for the same build inputs, nothing more. The full
decision set is recorded in [CONTRACT.md](CONTRACT.md).

---

## Community & Support

- **Contributing:** See [CONTRIBUTING.md](CONTRIBUTING.md)
- **Security:** See [SECURITY.md](SECURITY.md)
- **Code of Conduct:** See [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

## License

Licensed under the Apache License 2.0. See [LICENSE](LICENSE) for details.

The canonical repository is maintained on self-hosted infrastructure. The GitHub repository serves as the public release and distribution mirror. Pull requests and issues submitted via GitHub are welcomed and synchronized automatically.
