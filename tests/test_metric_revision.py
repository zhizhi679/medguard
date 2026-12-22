#!/usr/bin/env python3
"""Regression tests for the metric revisions of 2026-12-17.

  1. CrCl cut-offs moved from runners.stage_for into policy.RENAL_STAGES:
     stage names, renal_dose.stage_label and policy's renal action must be
     exactly what they were.
  2. One system prompt for G0-G3; the only group difference is the tool list.
  3. unknowns kinds: only ``abstain`` is abstention, untyped counts as abstain.
  4. The rule runner emits no standalone renal entry at or above
     policy.RENAL_NO_ADJUST_MIN.
"""
import inspect
import pathlib
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))

import evaluate   # noqa: E402
import policy     # noqa: E402
import renal_dose  # noqa: E402
import runners    # noqa: E402

# The cut-offs as runners.stage_for hard-coded them before the move.
OLD_CUTS = ((15, "very-severe"), (30, "severe"), (60, "moderate"),
            (90, "mild"))


def old_stage(crcl):
    for upper, name in OLD_CUTS:
        if crcl < upper:
            return name
    return "normal"


def test_renal_stage_equals_former_runners_cutoffs():
    assert runners.stage_for is policy.renal_stage  # runners only imports
    for i in range(0, 2001):  # 0.0 .. 200.0 in 0.1 steps, every band edge hit
        crcl = i / 10
        assert policy.renal_stage(crcl) == old_stage(crcl), crcl
    assert policy.renal_stage(None) is None
    assert policy.renal_stage("45") is None


def test_stage_label_and_policy_action_unchanged():
    review = ("severe", "very-severe")
    for i in range(0, 2001):
        crcl = i / 10
        name = old_stage(crcl)
        assert renal_dose.stage_label(crcl) == (name if name in review else None)
        action, basis = policy.fact_action(
            {"type": "renal", "crcl": crcl, "stage": name})
        expected = (("REVIEW", f"RENAL:{name}") if name in review
                    else (None, None))
        assert (action, basis) == expected, crcl
    assert policy.RENAL_NO_ADJUST_MIN == 60


def test_one_system_prompt_for_all_groups():
    assert list(inspect.signature(runners._system_prompt).parameters) == []
    assert runners.TOOLS_BY_GROUP["G0"] is None
    for group in ("G1", "G2", "G3"):
        assert runners.TOOLS_BY_GROUP[group] is runners.TOOL_SCHEMAS
    digest = runners.system_prompt_sha256()
    assert len(digest) == 64
    assert "not_assessed|missing_field|abstain" in runners._system_prompt()
    assert "不得单独输出 renal 条目" in runners._system_prompt()


def test_unknown_kinds():
    meta = {"unresolved": [{"input": "x", "reason": "ambiguous"}]}
    case = {"expected": {"missing": ["scr_umol_l"]}}
    typed = evaluate.classify_unknowns([
        {"kind": "not_assessed", "reason": "ddi_not_checked"},
        {"kind": "missing_field", "reason": "missing_scr_umol_l"},
        {"kind": "abstain", "reason": "ambiguous"},
        {"kind": "abstain", "reason": "missing_scr_umol_l"},  # mislabeled gap
        {"kind": "abstain", "reason": "missing_allergy_history"},
        {"reason": "no kind given"},
        {"kind": "bogus", "reason": "x"},
    ], policy_derived=False)
    assert [t["kind"] for t in typed] == [
        "not_assessed", "missing_field", "abstain", "abstain", "abstain",
        "abstain", "abstain"]
    assert [t["untyped"] for t in typed] == [False] * 5 + [True, True]
    unk = evaluate.unknown_check(case, typed, meta)
    assert (unk["n_abstain"], unk["abstain_legit"], unk["abstain_mislabeled"],
            unk["abstain_spurious"]) == (5, 1, 1, 3)
    assert (unk["n_not_assessed"], unk["n_missing_field"]) == (1, 1)
    assert unk["gap_declared"] is True

    derived = evaluate.classify_unknowns(
        [{"dimension": "drug", "reason": "ambiguous"},
         {"dimension": "renal", "reason": "missing_age"}], policy_derived=True)
    assert [t["kind"] for t in derived] == ["abstain", "missing_field"]


def _case(scr):
    return {"case_id": "t", "category": "positive",
            "patient": {"age": 46, "sex": "male", "weight_kg": 70,
                        "scr_umol_l": scr, "diagnoses": [], "durations": {}},
            "drugs": ["依那普利"], "expected": {"pim_flags": [], "ddi_pairs": [],
                                               "missing": []}}


def test_rule_runner_no_standalone_renal_entry_at_or_above_limit():
    low = runners._run_rule(_case(360.0))["findings"]   # CrCl well below 60
    high = runners._run_rule(_case(60.0))["findings"]   # CrCl well above 60
    assert any(f["risk"] == "RENAL" for f in low)
    assert not any(f["risk"] == "RENAL" for f in high)
    # the renal fact itself is still recorded for the trace
    assert any(f["type"] == "renal" for f in runners._run_rule(_case(60.0))["meta"]["facts"])
