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
    OpsYamlError,
    RepoConfig,
    load_config_file,
    load_ops_yaml,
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
    nrules=None,
    version=1,
    created_at="2026-12-09T10:00:00Z",
    url="https://forge.example/checks/1",
):
    desc = f"ops-check/{version} subject={subject} direction={direction}"
    if rules is not None:
        desc += " rules=" + ",".join(rules)
        desc += f" nrules={len(rules) if nrules is None else nrules}"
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


OLD = "2026-12-09T09:00:00Z"
NEW = "2026-12-09T11:00:00Z"


class TestNewestStatusDecides:
    """A newer status the gate cannot read must not let an older pass decide."""

    def older_pass(self):
        return status("secrets", created_at=OLD)

    def check(self, newer):
        d = gate(repo(inbound={"mode": "enforce", "required": ["secrets"]}),
                 [self.older_pass(), newer])
        assert not d.allowed
        assert reasons(d) == {"secrets": "unreadable"}

    def test_newer_unknown_version_failure(self):
        self.check(status("secrets", state="failure", version=2, created_at=NEW))

    def test_newer_error_with_plain_text(self):
        s = status("secrets", state="error", created_at=NEW)
        s["description"] = "scanner crashed"
        self.check(s)

    def test_newer_pending_without_the_marker(self):
        s = status("secrets", state="pending", created_at=NEW)
        s["description"] = "running"
        self.check(s)

    def test_newer_failure_truncated_before_direction(self):
        s = status("secrets", state="failure", created_at=NEW)
        s["description"] = f"ops-check/1 subject={SHA}"
        self.check(s)

    def test_newer_failure_with_created_at_without_zone(self):
        self.check(status("secrets", state="failure", created_at="2026-12-09T11:00:00"))

    def test_newer_unreadable_state_value(self):
        self.check(status("secrets", state="weird", created_at=NEW))

    def test_newest_unreadable_wins_regardless_of_list_order(self):
        bad = status("secrets", state="failure", version=2, created_at=NEW)
        d = gate(repo(), [bad, self.older_pass(), status("deps")])
        assert reasons(d) == {"secrets": "unreadable"}

    def test_same_instant_conflict_takes_the_worse(self):
        for order in ([status("secrets", state="failure"), status("secrets")],
                      [status("secrets"), status("secrets", state="failure")]):
            d = gate(repo(), order + [status("deps")])
            assert reasons(d) == {"secrets": "failed"}

    def test_older_unreadable_does_not_shadow_a_newer_readable_pass(self):
        bad = status("secrets", state="failure", version=2, created_at=OLD)
        good = status("secrets", created_at=NEW)
        assert gate(repo(), [bad, good, status("deps")]).allowed

    def test_newer_readable_verdict_for_another_subject_is_skipped(self):
        other = status("secrets", state="failure", subject=OTHER_SHA, created_at=NEW)
        assert gate(repo(), [self.older_pass(), other, status("deps")]).allowed

    def test_duplicate_key_in_description_is_unreadable(self):
        s = status("secrets")
        s["description"] += f" subject={OTHER_SHA}"
        d = gate(repo(), [s, status("deps")])
        assert reasons(d) == {"secrets": "unreadable"}

    def test_token_without_equals_is_unreadable(self):
        s = status("secrets")
        s["description"] += " stray"
        d = gate(repo(), [s, status("deps")])
        assert reasons(d) == {"secrets": "unreadable"}


class TestLayer3CannotTouchChecks:
    """.ops.yaml belongs to the repository under check; it must not edit its own gate."""

    def l2(self):
        return repo()

    def l3(self, raw):
        return RepoConfig.model_validate(raw, context={"defer_candidate_globs": True})

    @pytest.mark.parametrize(
        "raw",
        [
            {"checks": None},
            {"checks": checks_cfg(outbound={"mode": "observe", "required": ["secrets"]})},
            {"checks": checks_cfg(waivers=[{
                "check": "secrets", "rule": "r", "subject": SHA,
                "reason": "self granted", "expires": "9999-01-01T00:00:00Z"}])},
        ],
        ids=["null", "observe", "self-waiver"],
    )
    def test_merge_refuses_checks_from_layer3(self, raw):
        with pytest.raises(OpsYamlError):
            self.l2().merge_layer3(self.l3(raw))

    @pytest.mark.parametrize("body", ["checks: null\n", "checks:\n  identity: x\n"])
    def test_loading_ops_yaml_refuses_checks(self, tmp_path, body):
        (tmp_path / ".ops.yaml").write_text(body)
        with pytest.raises(OpsYamlError):
            load_ops_yaml(tmp_path)

    def test_layer3_without_checks_keeps_layer2_gate(self):
        merged = self.l2().merge_layer3(RepoConfig(github_name="x"))
        assert merged.checks is not None and merged.checks.identity == BOT


class TestRuleCount:
    def w(self, rule):
        return {"check": "secrets", "rule": rule, "subject": SHA,
                "reason": "r", "expires": "2026-12-31T00:00:00Z"}

    def test_truncated_rules_list_is_not_waived(self):
        s = status("secrets", state="failure", rules=["a", "b"], nrules=3)
        d = gate(repo(waivers=[self.w("a"), self.w("b")]), [s, status("deps")])
        assert reasons(d) == {"secrets": "failed"}

    def test_complete_rules_list_with_count_is_waived(self):
        s = status("secrets", state="failure", rules=["a", "b"])
        d = gate(repo(waivers=[self.w("a"), self.w("b")]), [s, status("deps")])
        assert d.allowed

    def test_rules_without_a_count_are_not_waived(self):
        s = status("secrets", state="failure")
        s["description"] += " rules=a"
        d = gate(repo(waivers=[self.w("a")]), [s, status("deps")])
        assert reasons(d) == {"secrets": "failed"}

    def test_count_more_than_listed_with_no_rules_is_not_waived(self):
        s = status("secrets", state="failure")
        s["description"] += " nrules=2"
        d = gate(repo(waivers=[self.w("a")]), [s, status("deps")])
        assert reasons(d) == {"secrets": "failed"}

    def test_count_fewer_than_listed_is_unreadable(self):
        s = status("secrets", state="failure", rules=["a", "b"], nrules=1)
        d = gate(repo(waivers=[self.w("a")]), [s, status("deps")])
        assert reasons(d) == {"secrets": "unreadable"}

    def test_rule_id_with_a_space_makes_the_verdict_unreadable(self):
        s = status("secrets", state="failure")
        s["description"] += " rules=a b,c nrules=2"
        d = gate(repo(waivers=[self.w("a")]), [s, status("deps")])
        assert reasons(d) == {"secrets": "unreadable"}

    def test_non_numeric_count_is_unreadable(self):
        s = status("secrets", state="failure")
        s["description"] += " rules=a nrules=x"
        d = gate(repo(waivers=[self.w("a")]), [s, status("deps")])
        assert reasons(d) == {"secrets": "unreadable"}


class TestRound3:
    def w(self, rule):
        return {"check": "secrets", "rule": rule, "subject": SHA,
                "reason": "r", "expires": "2026-12-31T00:00:00Z"}

    def test_repeated_rule_entry_is_unreadable_not_waivable(self):
        s = status("secrets", state="failure")
        s["description"] += " rules=a,a nrules=2"
        d = gate(repo(waivers=[self.w("a")]), [s, status("deps")])
        assert not d.allowed and reasons(d) == {"secrets": "unreadable"}

    def test_huge_nrules_is_unreadable_and_never_raises(self):
        s = status("secrets", state="failure")
        s["description"] += " rules=a nrules=" + "9" * 5000
        d = gate(repo(waivers=[self.w("a")]), [s, status("deps")])
        assert not d.allowed and reasons(d) == {"secrets": "unreadable"}

    def test_parser_returns_none_for_huge_count(self):
        assert cg.parse_verdict_description(
            f"ops-check/1 subject={SHA} direction=inbound nrules=" + "1" * 10000
        ) is None

    def test_huge_version_is_unreadable_and_never_raises(self):
        s = status("secrets")
        s["description"] = f"ops-check/{'9' * 5000} subject={SHA} direction=inbound"
        d = gate(repo(), [s, status("deps")])
        assert reasons(d) == {"secrets": "unreadable"}

    def test_org_level_checks_block_is_refused_loudly(self):
        with pytest.raises((ValueError, TypeError), match="checks"):
            OpsEngineConfig.load({"orgs": {"Org": {"checks": checks_cfg(), "repositories": {}}}})

    def test_org_level_checks_null_is_refused_too(self):
        with pytest.raises((ValueError, TypeError), match="checks"):
            OpsEngineConfig.load({"orgs": {"Org": {"checks": None}}})


class TestRound4:
    @pytest.mark.parametrize("bad", [["success"], {"x": 1}, 5, None])
    def test_unhashable_or_odd_state_blocks_without_raising(self, bad):
        s = status("secrets")
        s["state"] = bad
        d = gate(repo(), [s, status("deps")])
        assert not d.allowed

    def test_status_key_unhashable_blocks(self):
        s = status("secrets")
        s["state"] = None
        s["status"] = ["x"]
        assert not gate(repo(), [s, status("deps")]).allowed

    @pytest.mark.parametrize("junk", [None, "x", ["x"], 5, b"x"])
    def test_non_mapping_item_blocks(self, junk):
        d = gate(repo(), both_pass() + [junk])
        assert not d.allowed
        assert all(o.reason == "unreadable" for o in d.outcomes)

    @pytest.mark.parametrize("bad", [None, 5, "abc"])
    def test_non_list_statuses_block(self, bad):
        assert not gate(repo(), bad).allowed

    def test_observe_mode_still_never_blocks_on_junk(self):
        cfg = repo(inbound={"mode": "observe", "required": ["secrets"]})
        assert gate(cfg, [None]).allowed

    def test_absent_config_ignores_junk(self):
        assert gate(RepoConfig(), None).allowed

    def test_odd_field_types_never_raise(self):
        for key, val in [("created_at", {"a": 1}), ("created_at", 1.5),
                         ("created_at", "99999-01-01T00:00:00Z"),
                         ("context", ["s"]), ("creator", ["bot"]),
                         ("description", b"x"), ("target_url", 5)]:
            s = status("secrets")
            s[key] = val
            gate(repo(), [s, status("deps")])

    @pytest.mark.parametrize("version", ["\u0661", "1_0", "+1", " 1", "", "\u00b9"])
    def test_version_accepts_ascii_digits_only(self, version):
        s = status("secrets")
        s["description"] = f"ops-check/{version} subject={SHA} direction=inbound"
        assert cg.parse_verdict_description(s["description"]) is None

    @pytest.mark.parametrize("key", ["Checks", "CHECKS", "checks ", " checks", "chEcks"])
    def test_org_level_checks_key_in_any_spelling_is_refused(self, key):
        from ops_engine.config_loader import ConfigSectionError

        with pytest.raises(ConfigSectionError) as exc:
            OpsEngineConfig.load({"orgs": {"Org": {key: {}, "repositories": {}}}})
        assert exc.value.section == "checks"

    def test_org_level_checks_error_names_the_section(self):
        from ops_engine.config_loader import ConfigSectionError

        with pytest.raises(ConfigSectionError) as exc:
            OpsEngineConfig.load({"orgs": {"Org": {"checks": None}}})
        assert exc.value.section == "checks"


class TestConfigHardening:
    def test_blank_required_check_is_refused(self):
        for bad in ("", "  "):
            with pytest.raises(ValidationError):
                repo(inbound={"mode": "enforce", "required": [bad]})

    def test_checks_is_a_declared_section(self):
        from ops_engine.config_loader import _DECLARED_SECTIONS, ChecksConfig

        assert _DECLARED_SECTIONS["checks"] is ChecksConfig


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
