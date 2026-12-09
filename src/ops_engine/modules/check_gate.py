"""SR-011 - the engine gate over named check verdicts.

The engine knows no scanner. A check workflow (the producer) posts a commit
status; this module (the consumer) reads those statuses and decides whether the
checks a repository requires are met for an exact subject. It imports no
scanner, no ``ops_engine.checks`` and nothing third party, so a workflow can load
it by path like ``release_gates``.

Verdict, schema version 1, carried by one commit status:

    context      the check name                          -> ``check``
    state        success | failure | error               -> ``result``
                 (pending is not a verdict yet)           pass | fail | error
    description  ``ops-check/1 subject=<id> direction=<inbound|outbound>``
                 optionally ``rules=<a,b> nrules=<count>`` (the failing rules
                 and how many failed, for waivers)
    target_url   the findings link
    creator      the identity that posted it

``subject`` is a full 40 or 64 hex commit SHA, or ``sha256:<64 hex>`` for a file
digest. Compatibility: new optional ``key=value`` pairs may be added and are
ignored; an unknown version is refused (``unreadable``).

Rules of the gate:

* only statuses of the ONE designated identity count; a status for a required
  check by anyone else is ``foreign_identity`` unless the designated identity
  also posted one, which then decides alone;
* a verdict for another subject or another direction never counts, it is as
  if absent (this holds for foreign statuses too);
* the newest status of the designated identity for a check decides, readable or
  not: a newer status the gate cannot read (unknown version, plain text,
  truncated, bad state, timestamp without a zone) makes the outcome
  ``unreadable`` and an older pass never decides. A readable verdict for another
  subject or direction is skipped. At the same instant the worse state wins. A
  newer ``pending`` rerun reads as ``missing``;
* an unreadable description is: no marker, a token without ``=``, a repeated key,
  a bad or over-long ``nrules``, a repeated rule, or more ``rules`` listed than ``nrules`` states (fewer is a
  truncated list: readable, never waived);
* ``enforce`` blocks on missing, failed, errored, foreign-identity and
  unreadable verdicts; ``observe`` never blocks and reports ``would_block``;
* a waiver names check, rule, subject, reason and expiry. It excuses only a
  ``fail`` verdict that states ``nrules`` equal to the listed ``rules`` and whose
  rules are ALL waived (a truncated list is never waived); it never excuses error,
  missing, foreign or unreadable, and it lapses at its expiry instant;
* no configuration (or no section for the direction) behaves as before: allowed.

Fetching the statuses is the caller's job. Nothing here touches the network.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

__all__ = [
    "SCHEMA_VERSION",
    "CheckOutcome",
    "GateDecision",
    "evaluate_gate",
    "parse_verdict_description",
    "parse_timestamp",
    "is_subject_id",
]

SCHEMA_VERSION = 1
_MARKER = "ops-check/"
_MAX_COUNT_DIGITS = 6  # int() of longer digit runs can raise; no verdict has this many rules
_SUBJECT_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64}|sha256:[0-9a-f]{64})")
_STATE_RESULT = {"success": "pass", "failure": "fail", "error": "error"}
_DIRECTIONS = ("inbound", "outbound")


def is_subject_id(value: str) -> bool:
    """A full commit SHA (40 or 64 hex) or ``sha256:<64 hex>``, lower case."""
    return isinstance(value, str) and _SUBJECT_RE.fullmatch(value) is not None


def parse_timestamp(value: str) -> datetime:
    """An ISO-8601 timestamp WITH a zone. A naive time is refused."""
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"timestamp {value!r} carries no time zone")
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class CheckOutcome:
    check: str
    satisfied: bool
    # pass | waived | missing | failed | errored | foreign_identity | unreadable
    reason: str
    findings_url: Optional[str] = None
    waived_rules: tuple[str, ...] = ()
    expired_waivers: tuple[str, ...] = ()


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    # off (nothing configured) | observe | enforce
    mode: str
    direction: str
    subject: str
    outcomes: tuple[CheckOutcome, ...] = ()

    @property
    def would_block(self) -> bool:
        """Some required check is unmet, whether or not the mode blocks."""
        return any(not o.satisfied for o in self.outcomes)


_MAX_STAMP = datetime.max.replace(tzinfo=timezone.utc)
_MIN_STAMP = datetime.min.replace(tzinfo=timezone.utc)
# Tie-break at the same instant: the worse state decides.
_SEVERITY = {"pass": 1, None: 2, "fail": 3, "error": 4, "unreadable": 5}


@dataclass(frozen=True)
class _Verdict:
    readable: bool
    result: Optional[str]  # pass | fail | error | None (pending)
    subject: Optional[str]
    direction: Optional[str]
    rules: Optional[tuple[str, ...]]
    nrules: Optional[int]
    url: Optional[str]
    login: Optional[str]
    stamp: datetime  # sort key; an unusable timestamp sorts as newest


def parse_verdict_description(description: Any) -> Optional[dict[str, Any]]:
    """``ops-check/<version> k=v ...`` into a dict, or None when unreadable.

    Unreadable: no marker, a token after the marker without ``=``, a repeated
    key, a non-numeric ``nrules``, or more ``rules`` than ``nrules`` states. The result holds ``version`` (int), ``subject``, ``direction``
    and, when present, ``rules`` (tuple) and ``nrules`` (int). Unknown keys are
    ignored.
    """
    if not isinstance(description, str):
        return None
    parts = description.split()
    if not parts or not parts[0].startswith(_MARKER):
        return None
    try:
        version_text = parts[0][len(_MARKER):]
        if (not version_text.isascii() or not version_text.isdigit()
                or len(version_text) > _MAX_COUNT_DIGITS):
            return None
        version = int(version_text)
    except ValueError:
        return None
    pairs: dict[str, str] = {}
    for token in parts[1:]:
        key, sep, value = token.partition("=")
        if not sep or not key or key in pairs:
            return None
        pairs[key] = value
    out: dict[str, Any] = {
        "version": version,
        "subject": pairs.get("subject"),
        "direction": pairs.get("direction"),
    }
    if "nrules" in pairs:
        n = pairs["nrules"]
        if not n.isascii() or not n.isdigit() or len(n) > _MAX_COUNT_DIGITS:
            return None
        out["nrules"] = int(pairs["nrules"])
    if "rules" in pairs:
        rules = tuple(pairs["rules"].split(","))
        # An empty or repeated entry is what a truncated list looks like once it
        # cuts through a rule id (a,ab -> a,a): never waivable.
        if not all(rules) or len(set(rules)) != len(rules):
            return None
        out["rules"] = rules
        if "nrules" in out and out["nrules"] < len(rules):
            return None
    return out


def _read_status(raw: Mapping[str, Any]) -> tuple[str, _Verdict]:
    state = raw.get("state", raw.get("status"))
    if not isinstance(state, str):
        state = None
    known = state in _STATE_RESULT or state == "pending"
    parsed = parse_verdict_description(raw.get("description"))
    stamp: Optional[datetime] = _MIN_STAMP
    for key in ("created_at", "updated_at"):
        if key in raw and raw[key] is not None:
            try:
                stamp = parse_timestamp(raw[key])
            except (ValueError, AttributeError, TypeError, OverflowError):
                stamp = None
            break
    readable = (
        known
        and parsed is not None
        and parsed["version"] == SCHEMA_VERSION
        and parsed["subject"] is not None
        and parsed["direction"] is not None
        and stamp is not None
    )
    creator = raw.get("creator")
    login = creator.get("login") if isinstance(creator, Mapping) else None
    url = raw.get("target_url")
    parsed = parsed or {}
    return str(raw.get("context") or ""), _Verdict(
        readable=readable,
        result=_STATE_RESULT.get(state),
        subject=parsed.get("subject"),
        direction=parsed.get("direction"),
        rules=parsed.get("rules"),
        nrules=parsed.get("nrules"),
        url=url if isinstance(url, str) and url else None,
        login=login if isinstance(login, str) else None,
        stamp=stamp if stamp is not None else _MAX_STAMP,
    )


def _rank(v: _Verdict) -> tuple[datetime, int]:
    return v.stamp, _SEVERITY["unreadable" if not v.readable else v.result]


def _waivers_for(checks: Any, check: str, subject: str) -> list[Any]:
    return [
        w
        for w in (getattr(checks, "waivers", None) or [])
        if w.check == check and w.subject == subject
    ]


def _about(v: _Verdict, subject: str, direction: str) -> bool:
    return v.readable and v.subject == subject and v.direction == direction


def _judge(checks: Any, check: str, subject: str, direction: str,
           mine: list[_Verdict], foreign: list[_Verdict], now: datetime) -> CheckOutcome:
    # The newest status of the designated identity decides. A readable verdict
    # for another subject or direction never counts and is skipped; one the gate
    # cannot read is never skipped, because it may be the newest word.
    candidates = [v for v in mine if not v.readable or _about(v, subject, direction)]
    if not candidates:
        if any(_about(f, subject, direction) for f in foreign):
            return CheckOutcome(check, False, "foreign_identity")
        return CheckOutcome(check, False, "missing")
    v = max(candidates, key=_rank)
    if not v.readable:
        return CheckOutcome(check, False, "unreadable")
    if v.result is None:
        return CheckOutcome(check, False, "missing", v.url)
    if v.result == "pass":
        return CheckOutcome(check, True, "pass", v.url)
    if v.result == "error":
        return CheckOutcome(check, False, "errored", v.url)
    # fail: a waiver excuses it only rule by rule, only while alive, and only
    # when the verdict states how many rules failed and all of them are listed.
    if not v.rules or v.nrules != len(v.rules):
        return CheckOutcome(check, False, "failed", v.url)
    live: set[str] = set()
    expired: set[str] = set()
    for w in _waivers_for(checks, check, subject):
        if w.rule not in v.rules:
            continue
        (live if now < parse_timestamp(w.expires) else expired).add(w.rule)
    if all(rule in live for rule in v.rules):
        return CheckOutcome(check, True, "waived", v.url, waived_rules=tuple(v.rules))
    return CheckOutcome(
        check, False, "failed", v.url,
        waived_rules=tuple(r for r in v.rules if r in live),
        expired_waivers=tuple(sorted(expired - live)),
    )


def evaluate_gate(
    checks: Any,
    direction: str,
    subject: str,
    statuses: Iterable[Mapping[str, Any]],
    *,
    now: datetime,
) -> GateDecision:
    """Decide one gate for one subject.

    ``checks`` is the repository's ``checks`` configuration section or None.
    ``statuses`` are commit-status objects as the forge returns them (``context``,
    ``state`` or ``status``, ``description``, ``target_url``, ``creator.login``,
    ``created_at``). ``now`` is a timezone-aware instant, passed in so expiry is
    testable and the caller owns the clock.
    """
    if direction not in _DIRECTIONS:
        raise ValueError(f"direction must be one of {_DIRECTIONS}, got {direction!r}")
    if not is_subject_id(subject):
        raise ValueError(
            "subject must be a full commit SHA or 'sha256:<64 hex>', "
            f"got {subject!r}"
        )
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    section = getattr(checks, direction, None) if checks is not None else None
    if section is None:
        return GateDecision(True, "off", direction, subject)

    # Anything that is not a list of mappings is a malformed answer from the
    # forge: it blocks (every required check unreadable) instead of raising.
    try:
        items = list(statuses)
    except TypeError:
        items = [None]
    malformed = not all(isinstance(raw, Mapping) for raw in items)
    if malformed:
        outcomes = tuple(CheckOutcome(n, False, "unreadable") for n in section.required)
        return GateDecision(
            allowed=not (outcomes and section.mode == "enforce"),
            mode=section.mode, direction=direction, subject=subject, outcomes=outcomes,
        )

    identity = checks.identity
    by_check: dict[str, tuple[list[_Verdict], list[_Verdict]]] = {}
    for raw in items:
        context, verdict = _read_status(raw)
        mine, foreign = by_check.setdefault(context, ([], []))
        (mine if verdict.login == identity else foreign).append(verdict)

    outcomes = tuple(
        _judge(checks, name, subject, direction, *by_check.get(name, ([], [])), now)
        for name in section.required
    )
    blocked = any(not o.satisfied for o in outcomes)
    return GateDecision(
        allowed=not (blocked and section.mode == "enforce"),
        mode=section.mode,
        direction=direction,
        subject=subject,
        outcomes=outcomes,
    )
