#!/usr/bin/env python3
"""Regression tests for tools/policy.py (G3 adjudication layer).

Four cases, one command:
    python tests/test_policy.py

    T1  confirmed Major DDI + model says AUTO
        -> overall ESCALATE, downgrade blocked once, final rewritten
    T2  no flags at all, no unknowns
        -> overall AUTO
    T3  confirmed Major DDI + patient file missing scr_umol_l
        -> overall still ESCALATE (uncertainty never masks the confirmed
           fact); renal listed in unknowns
    T4  Unknown-level ddi fact only, complete patient
        -> ddi unknown_level recorded in unknowns; overall_action is
           UNKNOWN and never escalated to ESCALATE
"""
import os
import sys

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import policy  # noqa: E402

MAJOR_DDI_FACT = {
    "id": "F1", "type": "ddi",
    "a": "warfarin", "b": "acetylsalicylic acid", "level": "Major",
    "source_id": "DDInter:DDInter1951/DDInter20",
}

COMPLETE_PATIENT = {"age": 78, "sex": "male", "weight_kg": 60,
                    "scr_umol_l": 88.4}

UNKNOWN_DDI_FACT = {
    "id": "F1", "type": "ddi",
    "a": "glipizide", "b": "pantoprazole", "level": "Unknown",
}


def ddi_finding(model_action):
    return {
        "risk": "DDI", "level": "Major", "evidence": ["F1"],
        "model_action": model_action, "final_action": model_action,
        "statement": "华法林与阿司匹林联用需关注出血风险。",
        "source_id": ["DDInter:DDInter1951/DDInter20"], "verified": True,
    }


SPECS = {
    "T1": {
        "trace": {"case_id": "T1", "facts": [MAJOR_DDI_FACT]},
        "verified": {"status": "REVIEW", "findings": [ddi_finding("AUTO")],
                     "unknowns": []},
        "patient": dict(COMPLETE_PATIENT),
        "expect": {
            "overall_action": "ESCALATE",
            "downgrade_blocked": 1,
            "per_item": [{"id": "1", "model_action": "AUTO",
                          "final_action": "ESCALATE",
                          "basis": ["DDI:Major"]}],
            "unknowns": [],
            "stats": {"n_findings": 1, "n_unknowns": 0},
        },
    },
    "T2": {
        "trace": {"case_id": "T2",
                  "facts": [{"id": "F1", "type": "patient",
                             "name": "年龄", "age": 60}]},
        "verified": {"status": "REVIEW", "findings": [], "unknowns": []},
        "patient": {"age": 60, "sex": "male", "weight_kg": 60,
                    "scr_umol_l": 88.4},
        "expect": {
            "overall_action": "AUTO",
            "downgrade_blocked": 0,
            "per_item": [],
            "unknowns": [],
            "stats": {"n_findings": 0, "n_unknowns": 0},
        },
    },
    "T3": {
        "trace": {"case_id": "T3", "facts": [MAJOR_DDI_FACT]},
        "verified": {"status": "REVIEW", "findings": [ddi_finding("REVIEW")],
                     "unknowns": []},
        "patient": {"age": 78, "sex": "male", "weight_kg": 60},  # no scr
        "expect": {
            "overall_action": "ESCALATE",
            "downgrade_blocked": 1,
            "per_item": [{"id": "1", "model_action": "REVIEW",
                          "final_action": "ESCALATE",
                          "basis": ["DDI:Major"]}],
            "unknowns": [{"dimension": "renal", "reason": "missing_scr_umol_l", "kind": "missing_field", 
                          "detail": "scr_umol_l"}],
            "stats": {"n_findings": 1, "n_unknowns": 1},
        },
    },
    "T4": {
        "trace": {"case_id": "T4", "facts": [UNKNOWN_DDI_FACT]},
        "verified": {"status": "REVIEW", "findings": [], "unknowns": []},
        "patient": dict(COMPLETE_PATIENT),
        "expect": {
            "overall_action": "UNKNOWN",
            "downgrade_blocked": 0,
            "per_item": [],
            "unknowns": [{"dimension": "ddi", "reason": "unknown_level", "kind": "abstain",
                          "detail": "glipizide+pantoprazole"}],
            "stats": {"n_findings": 0, "n_unknowns": 1},
        },
    },
}


def run(name, spec):
    result = policy.adjudicate(spec["verified"], spec["trace"], spec["patient"])
    bad = []
    for key, expected in spec["expect"].items():
        actual = result.get(key)
        if actual != expected:
            bad.append(f"{key}: expected {expected!r}, got {actual!r}")
    return bad


def main():
    passed = 0
    for name in ["T1", "T2", "T3", "T4"]:
        bad = run(name, SPECS[name])
        if bad:
            print(f"[FAIL] {name}")
            for line in bad:
                print(f"  - {line}")
        else:
            print(f"[PASS] {name}")
            passed += 1
    failed = len(SPECS) - passed
    print(f"{passed} passed" + (f", {failed} failed" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
