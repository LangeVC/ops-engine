"""SR-011 - the engine gate over named check verdicts.

The engine knows no scanner. It reads commit statuses of ONE designated check
identity and decides, per gate (inbound, outbound), whether the checks the
configuration requires are met for an exact subject (a commit SHA or a file
digest).

Verdict carried by a commit status (schema version 1):

    context      the check name                      -> ``check``
    state        success | failure | error           -> ``result`` pass | fail | error
                 (pending is no verdict yet)
    description  ``ops-check/1 subject=<id> direction=<inbound|outbound> [rules=a,b]``
    target_url   the findings link
    creator      the identity that posted it

Acceptance criteria and where each is proven:

1. config declares required checks per gate with mode observe or enforce, and
   absent config behaves as today -> ``TestConfig``
2. in enforce mode a missing, failed, errored or foreign-identity verdict blocks,
   each with a test; a verdict for another SHA or digest never counts
   -> ``TestEnforceBlocks``
3. a waiver names check, rule, SHA, reason and expiry; an expired waiver blocks
   again -> ``TestWaivers``

RED at base 667e4ad: ``ops_engine.modules.check_gate`` does not exist and
``RepoConfig`` has no ``checks`` section, so every test here fails.
"""

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from ops_engine.config_loader import (
    OpsEngineConfig,
    RepoConfig,
    load_config_file,
)
from ops_engine.modules import check_gate as cg

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures"

SHA = "a" * 40
OTHER_SHA = "b" * 40
DIGEST = "sha256:" + "c" * 64
OTHER_DIGEST = "sha256:" + "d" * 64
BOT = "check-bot"
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def checks_cfg(**over):
    cfg = {
        "identity": BOT,
        "inbound": {"mode": "enforce", "required": ["secrets", "deps"]},
        "outbound": {"mode": "enforce", "required": ["secrets"]},
    }
    cfg.update(over)
    return cfg


def repo(**over) -> RepoConfig:
    return RepoConfig(checks=checks_cfg(**over))


def status(
    check="secrets",
    state="success",
    subject=SHA,
    direction="inbound",
    creator=BOT,
    rules=None,
    version=1,
    created_at="2026-12-09T10:00:00Z",
    url="https://forge.example/checks/1",
):
    desc = f"ops-check/{version} subject={subject} direction={direction}"
    if rules is not None:
        desc += " rules=" + ",".join(rules)
    return {
        "context": check,
        "state": state,
        "description": desc,
        "target_url": url,
        "creator": {"login": creator},
        "created_at": created_at,
    }


def gate(cfg, statuses, subject=SHA, direction="inbound", now=NOW):
    return cg.evaluate_gate(
        cfg.checks, direction, subject, statuses, now=now
    )


def both_pass(direction="inbound", subject=SHA):
    return [
        status("secrets", subject=subject, direction=direction),
        status("deps", subject=subject, direction=direction),
    ]


def reasons(decision):
    return {o.check: o.reason for o in decision.outcomes if not o.satisfied}


class TestConfig:
    def test_declares_required_checks_per_gate_with_mode(self):
        cfg = repo(
            inbound={"mode": "observe", "required": ["secrets"]},
            outbound={"mode": "enforce", "required": ["secrets", "deps"]},
        )
        assert cfg.checks.identity == BOT
        assert cfg.checks.inbound.mode == "observe"
        assert cfg.checks.inbound.required == ["secrets"]
        assert cfg.checks.outbound.mode == "enforce"
        assert cfg.checks.outbound.required == ["secrets", "deps"]

    def test_unknown_mode_is_refused(self):
        with pytest.raises(ValidationError):
            repo(inbound={"mode": "warn", "required": ["secrets"]})

    def test_required_checks_without_identity_are_refused(self):
        with pytest.raises(ValidationError):
            RepoConfig(
                checks={"inbound": {"mode": "enforce", "required": ["secrets"]}}
            )

    def test_absent_config_declares_nothing_and_allows(self):
        cfg = RepoConfig()
        assert cfg.checks is None
        d = gate(cfg, [])
        assert d.allowed and d.mode == "off" and d.outcomes == ()

    def test_absent_config_ignores_even_failing_statuses(self):
        d = gate(RepoConfig(), [status(state="failure")])
        assert d.allowed

    def test_undeclared_gate_allows(self):
        cfg = RepoConfig(
            checks={
                "identity": BOT,
                "inbound": {"mode": "enforce", "required": ["secrets"]},
            }
        )
        assert gate(cfg, [], direction="outbound").allowed
        assert not gate(cfg, [], direction="inbound").allowed

    def test_resolved_repo_config_without_checks_is_unchanged(self):
        cfg = OpsEngineConfig(orgs={"Org": {"repositories": {"r": {}}}})
        resolved = cfg.get_repo_config("Org", "r")
        assert resolved.checks is None
        assert gate(resolved, []).allowed

    def test_resolved_repo_config_carries_declared_checks(self):
        cfg = OpsEngineConfig(
            orgs={"Org": {"repositories": {"r": {"checks": checks_cfg()}}}}
        )
        assert cfg.get_repo_config("Org", "r").checks.identity == BOT

    def test_existing_fixture_configs_declare_no_checks(self):
        seen = 0
        for path in sorted(FIXTURES.glob("*.yml")):
            try:
                loaded = load_config_file(path)
            except Exception:
                continue
            for org, org_cfg in loaded.orgs.items():
                for name in org_cfg.repositories:
                    resolved = loaded.get_repo_config(org, name)
                    assert resolved.checks is None, (path.name, org, name)
                    assert gate(resolved, []).allowed
                    seen += 1
        assert seen >= 3

    def test_observe_mode_never_blocks_but_reports(self):
        cfg = repo(inbound={"mode": "observe", "required": ["secrets"]})
        d = gate(cfg, [])
        assert d.allowed and d.mode == "observe"
        assert d.would_block
        assert reasons(d) == {"secrets": "missing"}


class TestEnforceBlocks:
    def test_all_required_pass_allows(self):
        d = gate(repo(), both_pass())
        assert d.allowed and not d.would_block and d.mode == "enforce"
        assert all(o.satisfied for o in d.outcomes)
        assert {o.findings_url for o in d.outcomes} == {"https://forge.example/checks/1"}

    def test_missing_verdict_blocks(self):
        d = gate(repo(), [status("secrets")])
        assert not d.allowed
        assert reasons(d) == {"deps": "missing"}

    def test_no_statuses_at_all_blocks(self):
        assert not gate(repo(), []).allowed

    def test_pending_is_not_a_verdict(self):
        d = gate(repo(), [status("secrets"), status("deps", state="pending")])
        assert not d.allowed and reasons(d) == {"deps": "missing"}

    def test_failed_verdict_blocks(self):
        d = gate(repo(), [status("secrets", state="failure"), status("deps")])
        assert not d.allowed and reasons(d) == {"secrets": "failed"}

    def test_errored_verdict_blocks(self):
        d = gate(repo(), [status("secrets", state="error"), status("deps")])
        assert not d.allowed and reasons(d) == {"secrets": "errored"}

    def test_foreign_identity_verdict_blocks(self):
        d = gate(
            repo(),
            [status("secrets", creator="mallory"), status("deps")],
        )
        assert not d.allowed and reasons(d) == {"secrets": "foreign_identity"}

    def test_foreign_success_does_not_override_designated_failure(self):
        d = gate(
            repo(),
            [
                status("secrets", state="failure"),
                status("secrets", creator="mallory"),
                status("deps"),
            ],
        )
        assert reasons(d) == {"secrets": "failed"}

    def test_designated_verdict_beats_foreign_noise(self):
        d = gate(
            repo(),
            both_pass() + [status("secrets", state="failure", creator="mallory")],
        )
        assert d.allowed

    def test_identity_comparison_is_exact(self):
        d = gate(
            repo(),
            [status("secrets", creator=BOT.upper()), status("deps")],
        )
        assert reasons(d) == {"secrets": "foreign_identity"}

    def test_verdict_for_another_sha_never_counts(self):
        stale = [status("secrets", subject=OTHER_SHA), status("deps", subject=OTHER_SHA)]
        d = gate(repo(), stale)
        assert not d.allowed
        assert reasons(d) == {"secrets": "missing", "deps": "missing"}

    def test_verdict_for_another_digest_never_counts(self):
        cfg = repo()
        sts = [status("secrets", subject=OTHER_DIGEST), status("deps", subject=OTHER_DIGEST)]
        d = gate(cfg, sts, subject=DIGEST)
        assert not d.allowed

    def test_digest_subject_matches_exactly(self):
        d = gate(repo(), both_pass(subject=DIGEST), subject=DIGEST)
        assert d.allowed

    def test_abbreviated_or_upper_case_subject_does_not_match(self):
        d = gate(repo(), both_pass(subject=SHA[:12]))
        assert not d.allowed
        d = gate(repo(), both_pass(subject=SHA.upper()))
        assert not d.allowed

    def test_verdict_for_the_other_direction_never_counts(self):
        d = gate(repo(), both_pass(direction="outbound"), direction="inbound")
        assert not d.allowed

    def test_unknown_schema_version_is_refused_and_blocks(self):
        d = gate(repo(), [status("secrets", version=2), status("deps")])
        assert not d.allowed and reasons(d) == {"secrets": "unreadable"}

    def test_unreadable_description_blocks(self):
        bad = status("secrets")
        bad["description"] = "all good, trust me"
        d = gate(repo(), [bad, status("deps")])
        assert reasons(d) == {"secrets": "unreadable"}

    def test_new_optional_fields_are_ignored(self):
        s = status("secrets")
        s["description"] += " future=1"
        assert gate(repo(), [s, status("deps")]).allowed

    def test_newest_verdict_of_the_designated_identity_decides(self):
        old_pass = status("secrets", created_at="2026-12-09T09:00:00Z")
        new_fail = status("secrets", state="failure", created_at="2026-12-09T11:00:00Z")
        d = gate(repo(), [new_fail, old_pass, status("deps")])
        assert reasons(d) == {"secrets": "failed"}
        old_fail = status("secrets", state="failure", created_at="2026-12-09T09:00:00Z")
        new_pass = status("secrets", created_at="2026-12-09T11:00:00Z")
        assert gate(repo(), [old_fail, new_pass, status("deps")]).allowed

    def test_newer_pending_rerun_blocks_as_missing(self):
        old = status("secrets", created_at="2026-12-09T09:00:00Z")
        rerun = status("secrets", state="pending", created_at="2026-12-09T11:00:00Z")
        d = gate(repo(), [old, rerun, status("deps")])
        assert reasons(d) == {"secrets": "missing"}

    def test_forge_status_key_is_read_as_state(self):
        s = status("secrets")
        s["status"] = s.pop("state")
        assert gate(repo(), [s, status("deps")]).allowed

    def test_a_subject_that_is_not_a_full_id_is_a_caller_error(self):
        with pytest.raises(ValueError):
            gate(repo(), both_pass(), subject=SHA[:7])

    def test_blocks_apply_per_gate(self):
        cfg = repo()
        assert gate(cfg, [status("secrets", direction="outbound")], direction="outbound").allowed
        assert not gate(cfg, [status("secrets", direction="outbound")], direction="inbound").allowed


class TestWaivers:
    def waiver(self, **over):
        w = {
            "check": "secrets",
            "rule": "generic-api-key",
            "subject": SHA,
            "reason": "test fixture, not a credential",
            "expires": "2026-12-31T00:00:00Z",
        }
        w.update(over)
        return w

    def failing(self, rules=("generic-api-key",)):
        return [status("secrets", state="failure", rules=rules), status("deps")]

    def test_waiver_requires_all_five_fields(self):
        for missing in ("check", "rule", "subject", "reason", "expires"):
            w = self.waiver()
            del w[missing]
            with pytest.raises(ValidationError):
                repo(waivers=[w])

    def test_waiver_reason_must_not_be_blank(self):
        with pytest.raises(ValidationError):
            repo(waivers=[self.waiver(reason="  ")])

    def test_waiver_subject_must_be_a_full_id(self):
        with pytest.raises(ValidationError):
            repo(waivers=[self.waiver(subject=SHA[:8])])

    def test_waiver_expiry_must_be_a_timestamp_with_zone(self):
        with pytest.raises(ValidationError):
            repo(waivers=[self.waiver(expires="2026-12-31T00:00:00")])
        with pytest.raises(ValidationError):
            repo(waivers=[self.waiver(expires="soon")])

    def test_live_waiver_allows_the_waived_rule(self):
        d = gate(repo(waivers=[self.waiver()]), self.failing())
        assert d.allowed
        out = {o.check: o for o in d.outcomes}["secrets"]
        assert out.satisfied and out.reason == "waived"
        assert out.waived_rules == ("generic-api-key",)

    def test_expired_waiver_blocks_again(self):
        cfg = repo(waivers=[self.waiver(expires="2026-12-09T11:59:59Z")])
        d = gate(cfg, self.failing())
        assert not d.allowed and reasons(d) == {"secrets": "failed"}
        assert d.outcomes[0].expired_waivers == ("generic-api-key",)

    def test_waiver_expires_exactly_at_its_expiry(self):
        cfg = repo(waivers=[self.waiver(expires="2026-12-09T12:00:00Z")])
        assert not gate(cfg, self.failing(), now=NOW).allowed
        assert gate(cfg, self.failing(), now=NOW - timedelta(seconds=1)).allowed

    def test_same_waiver_lapses_with_time(self):
        cfg = repo(waivers=[self.waiver(expires="2026-12-10T00:00:00Z")])
        assert gate(cfg, self.failing(), now=NOW).allowed
        assert not gate(cfg, self.failing(), now=NOW + timedelta(days=2)).allowed

    def test_waiver_for_another_sha_does_not_apply(self):
        cfg = repo(waivers=[self.waiver(subject=OTHER_SHA)])
        assert not gate(cfg, self.failing()).allowed

    def test_waiver_for_another_check_does_not_apply(self):
        cfg = repo(waivers=[self.waiver(check="deps")])
        assert not gate(cfg, self.failing()).allowed

    def test_waiver_for_another_rule_does_not_apply(self):
        cfg = repo(waivers=[self.waiver(rule="aws-access-key")])
        assert not gate(cfg, self.failing()).allowed

    def test_every_failing_rule_needs_its_own_waiver(self):
        sts = self.failing(rules=("generic-api-key", "aws-access-key"))
        cfg = repo(waivers=[self.waiver()])
        assert not gate(cfg, sts).allowed
        cfg = repo(waivers=[self.waiver(), self.waiver(rule="aws-access-key")])
        assert gate(cfg, sts).allowed

    def test_verdict_without_rules_cannot_be_waived(self):
        cfg = repo(waivers=[self.waiver()])
        sts = [status("secrets", state="failure"), status("deps")]
        assert not gate(cfg, sts).allowed

    def test_waiver_never_covers_error_missing_or_foreign(self):
        cfg = repo(waivers=[self.waiver()])
        err = [status("secrets", state="error", rules=["generic-api-key"]), status("deps")]
        assert not gate(cfg, err).allowed
        assert not gate(cfg, [status("deps")]).allowed
        foreign = [
            status("secrets", state="failure", rules=["generic-api-key"], creator="mallory"),
            status("deps"),
        ]
        assert not gate(cfg, foreign).allowed

    def test_waiver_binds_a_digest_subject(self):
        cfg = repo(waivers=[self.waiver(subject=DIGEST)])
        sts = [
            status("secrets", state="failure", subject=DIGEST, rules=["generic-api-key"]),
            status("deps", subject=DIGEST),
        ]
        assert gate(cfg, sts, subject=DIGEST).allowed
        assert not gate(cfg, self.failing()).allowed

    def test_observe_mode_reports_expired_waiver_without_blocking(self):
        cfg = repo(
            inbound={"mode": "observe", "required": ["secrets"]},
            waivers=[self.waiver(expires="2026-12-01T00:00:00Z")],
        )
        d = gate(cfg, self.failing())
        assert d.allowed and d.would_block


class TestBoundary:
    def test_gate_module_imports_no_scanner_and_no_third_party(self):
        src = (REPO / "src/ops_engine/modules/check_gate.py").read_text()
        for node in ast.walk(ast.parse(src)):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [("." * node.level) + (node.module or "")]
            for n in names:
                assert "checks" not in n.split("."), n
                assert n.split(".")[0] not in {"pydantic", "yaml", "httpx"}, n
