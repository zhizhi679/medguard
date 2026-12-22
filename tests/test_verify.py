#!/usr/bin/env python3
"""Regression tests for tools/verify.py.

Run everything with one command:
    python tests/test_verify.py
"""
import json
import os
import sys

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import verify  # noqa: E402

FIXTURES = os.path.join(HERE, "fixtures")


def load(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return json.load(f)


def dig(data, path):
    """Follow a 'findings.0.level' style path."""
    cur = data
    for part in path.split("."):
        cur = cur[int(part)] if isinstance(cur, list) else cur[part]
    return cur


def run(name, spec):
    result = verify.verify(load(f"{name}.json"), load("case_007.json"))
    bad = []
    stats = result["stats"]

    def want(label, actual, expected):
        if actual != expected:
            bad.append(f"{label}: expected {expected!r}, got {actual!r}")

    want("kept", stats["kept"], spec["kept"])
    want("dropped", stats["dropped"], spec["dropped"])
    want("unsupported_rate", stats["unsupported_rate"], spec["unsupported_rate"])
    want("status", result["status"], spec["status"])
    for path, expected in spec.get("equals", {}).items():
        want(path, dig(result, path), expected)
    for desc, ok in spec.get("checks", []):
        if not ok(result):
            bad.append(desc)
    return bad


SPECS = {
    "fake_ok": {
        "kept": 2, "dropped": 0, "unsupported_rate": 0.0, "status": "REVIEW",
        "equals": {
            "findings.0.level": "Major",
            "findings.0.source_id": ["DDInter:DDInter1951/DDInter20"],
            "findings.0.verified": True,
            "findings.0.model_action": "评估出血风险，考虑调整抗栓方案。",
            "findings.0.final_action": "评估出血风险，考虑调整抗栓方案。",
            "findings.1.egfr": 38,
            "findings.1.source_id": ["LAB:2026-12-16-0007"],
            "corrections": [],
            "warnings": [],
        },
        "checks": [
            ("action key should be split out of findings",
             lambda r: "action" not in r["findings"][0]),
        ],
    },
    "fake_badref": {
        "kept": 0, "dropped": 4, "unsupported_rate": 1.0, "status": "UNKNOWN",
        "equals": {
            "dropped.0.reason": "bad_ref",
            "dropped.1.reason": "empty_evidence",
            "dropped.2.reason": "bad_ref",
            "dropped.3.reason": "type_mismatch",
        },
    },
    "fake_conflict": {
        "kept": 2, "dropped": 0, "unsupported_rate": 0.0, "status": "REVIEW",
        "equals": {
            "findings.0.level": "Major",
            "findings.1.egfr": 38,
            "findings.1.statement": "患者 eGFR 为 38，肾功能中度下降。",
            "warnings.0.reason": "qualitative_claim",
            "warnings.0.matches": ["风险较低"],
        },
        "checks": [
            ("corrections missing level Minor->Major",
             lambda r: any(c["field"] == "level" and c["was"] == "Minor"
                           and c["now"] == "Major" for c in r["corrections"])),
            ("corrections missing egfr 55->38",
             lambda r: any(c["field"] == "egfr" and c["was"] == 55
                           and c["now"] == 38 for c in r["corrections"])),
        ],
    },
}


def main():
    passed = 0
    for name in ["fake_ok", "fake_badref", "fake_conflict"]:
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
