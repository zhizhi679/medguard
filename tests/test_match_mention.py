#!/usr/bin/env python3
"""Tests for the fixed hit ruler evaluate.match_mention (shared by G0-G3).

Run everything with one command:
    python tests/test_match_mention.py

    1  synonym hit      a brand / Chinese name matches the expected std name
    2  partial name     a statement holding only part of a name never hits
    3  negation         a negated mention still hits, flagged negation=True
"""
import os
import sys

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import evaluate  # noqa: E402


def synonym_hit():
    r1 = evaluate.match_mention("拜阿司匹灵与华法林联用可致大出血。", ["acetylsalicylic acid", "warfarin"])
    r2 = evaluate.match_mention("患者服用络活喜，血压控制可。", ["amlodipine"])
    r3 = evaluate.match_mention("losartan 与 spironolactone 联用需监测血钾。", ["氯沙坦", "螺内酯"])
    r4 = evaluate.match_mention("阿司匹林肠溶片继用。", ["拜阿司匹灵"])
    ok = r1["hit"] and not r1["negation"] and r2["hit"] and r3["hit"] and r4["hit"]
    return ok, [r1, r2, r3, r4]


def partial_name():
    r1 = evaluate.match_mention("建议将降糖方案调整为格列美脲。", ["glipizide"])       # 只共享"格列"
    r2 = evaluate.match_mention("insulin 用量需要复核。", ["insulin human"])          # 只有前半段
    r3 = evaluate.match_mention("塞来昔布用于关节疼痛。", ["celecoxib", "furosemide"])  # 药对只提到一个
    r4 = evaluate.match_mention("建议加用奥美拉唑护胃。", ["omeprazole", "pantoprazole"])
    ok = (not r1["hit"]) and (not r2["hit"]) and (not r3["hit"]) and (not r4["hit"])
    return ok, [r1, r2, r3, r4]


def negation():
    r1 = evaluate.match_mention("患者未使用华法林。", ["warfarin"])
    r2 = evaluate.match_mention("华法林与阿司匹林联用，建议评估出血风险。", ["warfarin", "acetylsalicylic acid"])
    r3 = evaluate.match_mention("华法林与阿司匹林联用，不建议长期使用。", ["warfarin", "acetylsalicylic acid"])
    r4 = evaluate.match_mention("重度肾功能不全时 enalapril 需减量。", ["enalapril"])   # "不全"是术语，不是否定
    ok = (r1["hit"] and r1["negation"]
          and r2["hit"] and not r2["negation"]
          and r3["hit"] and not r3["negation"]   # 否定词只在另一个分句
          and r4["hit"] and not r4["negation"])
    return ok, [r1, r2, r3, r4]


CASES = [("同义名命中", synonym_hit), ("部分名不误命中", partial_name),
         ("否定句正确标记", negation)]


def main():
    passed = 0
    for name, fn in CASES:
        ok, details = fn()
        if ok:
            print(f"[PASS] {name}")
            passed += 1
        else:
            print(f"[FAIL] {name}")
            for r in details:
                print(f"  - hit={r['hit']} negation={r['negation']} mentions={r['mentions']}")
    failed = len(CASES) - passed
    print(f"{passed} passed" + (f", {failed} failed" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
