"""SR-016b part B1: a report is deterministic and its waiver keys are stable.

M4: Betterleaks and OSV-Scanner print findings in no fixed order.
M6: Betterleaks fingerprints hold the path of the scan copy, which is random.
The inputs are the recorded real outputs in ``samples/``.
"""

import json
import re
from pathlib import Path

import pytest

from ops_engine.checks import Subject
from ops_engine.checks.report import Finding

from .test_contract import TOOLS, Recorded, _sample, _scan, _tree

BETTERLEAKS, OSV = TOOLS


def _paths(report):
    return [(f.path, f.line, f.rule) for f in report.findings]


def test_betterleaks_findings_are_sorted_by_path_line_rule(tmp_path):
    raw = json.loads(_sample(BETTERLEAKS, "findings"))
    assert [f["File"][-5:] for f in raw] != sorted(f["File"][-5:] for f in raw)
    report = _scan(tmp_path, BETTERLEAKS, Recorded(json.dumps(raw), 3))
    assert [f.path for f in report.findings] == ["a.txt", "b.txt", "c.txt"]


def test_ties_are_broken_by_line_then_rule(tmp_path):
    def item(rule, line, path="x.txt"):
        return {"RuleID": rule, "StartLine": line, "File": f"@ROOT@/{path}"}

    shuffled = [item("b", 2), item("a", 10), item("a", 2), item("z", 1, "a.txt")]
    report = _scan(tmp_path, BETTERLEAKS, Recorded(json.dumps(shuffled), 3))
    assert _paths(report) == [
        ("a.txt", 1, "z"),
        ("x.txt", 2, "a"),
        ("x.txt", 2, "b"),
        ("x.txt", 10, "a"),
    ], "numeric, not textual, order of lines"


def test_osv_findings_are_sorted_and_a_missing_line_does_not_break_it(tmp_path):
    report = _scan(tmp_path, OSV, Recorded(_sample(OSV, "findings"), 1))
    assert [f.rule for f in report.findings] == sorted(f.rule for f in report.findings)
    assert {f.line for f in report.findings} == {None}


@pytest.mark.parametrize("tool", TOOLS, ids=lambda t: t.name)
def test_any_order_of_the_tool_gives_the_same_report_bytes(tmp_path, tool):
    sample = json.loads(_sample(tool, "findings"))
    if tool is BETTERLEAKS:
        variants = [sample, sample[::-1], sample[1:] + sample[:1]]
    else:
        packages = sample["results"][0]["packages"]
        variants = []
        for order in (packages, packages[::-1]):
            copy = json.loads(json.dumps(sample))
            copy["results"][0]["packages"] = order
            variants.append(copy)
    documents = []
    for number, variant in enumerate(variants):
        base = tmp_path / str(number)
        base.mkdir()
        report = _scan(
            base,
            tool,
            Recorded(json.dumps(variant), tool.found_exit),
            Subject.tree(_tree(base)),
        )
        assert report.verdict == "fail", report.reason
        documents.append(report.model_dump_json())
    assert len(set(documents)) == 1


# --- waiver keys --------------------------------------------------------------


def _keys(tmp_path, tool=BETTERLEAKS, sample="findings", files=None, edit=None):
    text = _sample(tool, sample)
    if edit:
        text = edit(text)
    report = _scan(
        tmp_path,
        tool,
        Recorded(text, tool.found_exit),
        Subject.tree(_tree(tmp_path, files)),
    )
    assert report.verdict == "fail", report.reason
    return report, report.waiver_keys()


def _fresh(tmp_path, name):
    base = tmp_path / name
    base.mkdir()
    return base


def test_waiver_keys_are_one_per_finding_and_distinct(tmp_path):
    report, keys = _keys(tmp_path)
    assert len(keys) == len(report.findings) == 3
    assert len(set(keys)) == 3


def test_waiver_keys_survive_a_new_scan_copy_in_another_directory(tmp_path):
    first = _keys(_fresh(tmp_path, "one"))[1]
    second = _keys(_fresh(tmp_path, "two"))[1]
    assert first == second


def test_waiver_keys_ignore_the_tool_fingerprint(tmp_path):
    def other_fingerprint(text):
        return re.sub(
            r'"Fingerprint": "[^"]*"', '"Fingerprint": "/random/dir/f:r:9"', text
        )

    plain = _keys(_fresh(tmp_path, "one"))[1]
    changed = _keys(_fresh(tmp_path, "two"), edit=other_fingerprint)[1]
    assert plain == changed
    assert "fingerprint" not in {n.lower() for n in Finding.model_fields}


def test_waiver_keys_are_bound_to_the_subject(tmp_path):
    report_a, keys_a = _keys(_fresh(tmp_path, "one"))
    report_b, keys_b = _keys(_fresh(tmp_path, "two"), files={"app.py": "y = 2\n"})
    assert report_a.subject.id != report_b.subject.id
    assert not set(keys_a) & set(keys_b)


@pytest.mark.parametrize(
    "edit",
    [
        lambda t: t.replace("github-pat", "other-rule", 1),
        lambda t: t.replace("/b.txt", "/d.txt"),
        lambda t: t.replace('"StartLine": 1', '"StartLine": 2', 1),
    ],
    ids=["rule", "path", "line"],
)
def test_waiver_key_changes_with_rule_path_and_line(tmp_path, edit):
    base = _keys(_fresh(tmp_path, "one"))[1]
    changed = _keys(_fresh(tmp_path, "two"), edit=edit)[1]
    assert set(base) != set(changed)
    assert len(set(base) & set(changed)) == 2, "only the edited finding moves"


def test_waiver_keys_for_dependencies_tell_packages_apart(tmp_path):
    report, keys = _keys(tmp_path, OSV)
    assert len(set(keys)) == len(report.findings) == 3
    # Same advisory and file for another package or version is another key.
    one = report.findings[0]
    assert one.waiver_key(report.subject.id) != one.model_copy(
        update={"package": "other"}
    ).waiver_key(report.subject.id)
    assert one.waiver_key(report.subject.id) != one.model_copy(
        update={"version": "0.0.0"}
    ).waiver_key(report.subject.id)


def test_a_key_holds_no_path_of_the_machine(tmp_path):
    _, keys = _keys(tmp_path)
    assert all(str(Path(tmp_path)) not in k and "/" not in k for k in keys)


def test_an_error_report_has_no_waiver_keys(tmp_path):
    report = _scan(tmp_path, BETTERLEAKS, Recorded("x", 0))
    assert report.verdict == "error" and report.waiver_keys() == ()


# --- two secrets on one line ----------------------------------------------------


def _two_on_one_line(columns):
    items = [
        {
            "RuleID": "github-pat",
            "StartLine": 1,
            "StartColumn": c,
            "File": "@ROOT@/a.txt",
        }
        for c in columns
    ]
    return json.dumps(items)


def test_two_secrets_of_one_rule_on_one_line_get_two_waiver_keys(tmp_path):
    report = _scan(tmp_path, BETTERLEAKS, Recorded(_two_on_one_line([9, 60]), 3))
    assert report.verdict == "fail", report.reason
    assert [f.column for f in report.findings] == [9, 60]
    assert len(set(report.waiver_keys())) == 2


def test_the_column_is_part_of_the_order_and_of_the_report(tmp_path):
    report = _scan(tmp_path, BETTERLEAKS, Recorded(_two_on_one_line([60, 9]), 3))
    assert [f.column for f in report.findings] == [9, 60]
    assert '"column":9' in report.model_dump_json()


def test_the_recorded_findings_carry_their_column(tmp_path):
    report = _scan(tmp_path, BETTERLEAKS, Recorded(_sample(BETTERLEAKS, "findings"), 3))
    assert all(isinstance(f.column, int) for f in report.findings)


def test_a_column_that_is_not_a_number_is_an_error(tmp_path):
    bad = json.dumps(
        [{"RuleID": "r", "StartLine": 1, "StartColumn": "9", "File": "@ROOT@/a.txt"}]
    )
    assert _scan(tmp_path, BETTERLEAKS, Recorded(bad, 3)).verdict == "error"
