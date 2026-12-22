#!/usr/bin/env python3
"""Check a prescription against the declarative PIM rules in rules/pim.yaml.

Usage:
    python tools/pim_check.py --in patient.json

Input example:
    {"age": 78, "sex": "male", "weight_kg": 60, "scr_umol_l": 88.4,
     "diagnoses": [], "drugs": ["地西泮", "二甲双胍"],
     "durations": {"奥美拉唑": 12}}

Drug names, thresholds and rule contents are read from the yaml file only;
this script deliberately contains no drug or threshold literals. Drug names
are normalised through drug_resolve first, and CrCl comes from
renal_dose.cockcroft_gault. A rule whose required field is missing never
fires; the missing field is reported in missing_fields instead. Every rule
carries age_min in the yaml and applies only at or above that age.

A drug_duration rule may carry except_if_drugs: the rule stays silent only
while one of those drugs is *documented* as long-term (a recorded duration
above the rule's own limit). An except drug whose duration is not recorded
buys no exemption -- an unknown field must never erase a conclusion that is
already established -- and is reported as "duration_weeks:<drug>" in
missing_fields instead.

Usage:
    python tools/pim_check.py --selftest     # run the built-in regression test
"""
import argparse
import json
import sqlite3
import sys

sys.dont_write_bytecode = True

import drug_resolve  # noqa: E402
import renal_dose    # noqa: E402
import yaml           # noqa: E402

PIM_YAML = drug_resolve.ROOT / "rules" / "pim.yaml"
RESOLVABLE_HITS = ("alias", "exact", "decompose", "fuzzy")


def load_rules():
    with PIM_YAML.open(encoding="utf-8") as f:
        return yaml.safe_load(f)["rules"]


def make_flag(rule, drug):
    return {
        "rule_id": rule["id"],
        "drug": drug,
        "severity": rule["severity"],
        "action": rule["action"],
        "issue": rule["issue"],
        # prefix comes from the rule itself: Beers2023 / STOPPv3 / SELF
        "source_id": f"{rule['source_prefix']}:{rule['id']}",
    }


def normalize(names, aliases, parts, con, note, label):
    """Resolve input names to canonical std names via drug_resolve."""
    std = []
    for name in names:
        r = drug_resolve.resolve(name, aliases, parts, con)
        if r["hit"] not in RESOLVABLE_HITS:
            note(f"{r['hit']}:{label}:{name}")
            continue
        std.extend(r["components"])
    return std


def exception_state(rule, prescribed_set, durations):
    """(exempt, unrecorded) for a drug_duration rule's except_if_drugs.

    exempt is True only when an except drug is documented long-term: a
    recorded duration above the rule's own limit. An except drug that is
    prescribed but whose duration is not recorded does not buy the exemption
    (a false negative is the more dangerous error here) and comes back in
    unrecorded so the caller can report it in missing_fields.
    """
    limit = rule["weeks_above"]
    present = [d for d in rule.get("except_if_drugs") or []
               if d in prescribed_set]
    exempt = any(durations.get(d) is not None and durations[d] > limit
                 for d in present)
    unrecorded = [] if exempt else [d for d in present if d not in durations]
    return exempt, unrecorded


def check(payload, rules, aliases, parts, con):
    missing = []
    seen_missing = set()

    def note(item):
        if item not in seen_missing:
            seen_missing.add(item)
            missing.append(item)

    prescribed = []
    for std in normalize(payload.get("drugs") or [],
                         aliases, parts, con, note, "drug"):
        if std not in prescribed:
            prescribed.append(std)
    prescribed_set = set(prescribed)

    durations = {}
    for raw_name, weeks in (payload.get("durations") or {}).items():
        for std in normalize([raw_name], aliases, parts, con, note, "duration"):
            durations[std] = weeks

    crcl, crcl_missing = renal_dose.cockcroft_gault(
        age=payload.get("age"),
        weight_kg=payload.get("weight_kg"),
        scr_umol_l=payload.get("scr_umol_l"),
        sex=payload.get("sex"),
    )
    age = payload.get("age")

    flags = []
    for rule in rules:
        matched = [d for d in rule["drugs"] if d in prescribed_set]
        if not matched:
            continue
        # Every rule is a Beers criterion and carries age_min in the yaml:
        # below it nothing fires; an unknown age is reported as a missing
        # field for any rule type, not only drug_age.
        if age is None:
            note("age")
            continue
        if age < rule["age_min"]:
            continue
        rtype = rule["type"]
        if rtype == "drug_age":
            for drug in matched:
                flags.append(make_flag(rule, drug))
        elif rtype == "drug_duration":
            exempt, unrecorded = exception_state(
                rule, prescribed_set, durations)
            if exempt:
                continue
            for drug in unrecorded:
                note(f"duration_weeks:{drug}")
            for drug in matched:
                if drug in durations:
                    if durations[drug] > rule["weeks_above"]:
                        flags.append(make_flag(rule, drug))
                else:
                    note(f"duration_weeks:{drug}")
        elif rtype == "drug_crcl":
            if crcl is None:
                for field in crcl_missing:
                    note(field)
                continue
            for drug in matched:
                if crcl < rule["crcl_below"]:
                    flags.append(make_flag(rule, drug))
        elif rtype == "drug_drug":
            if any(w in prescribed_set for w in rule["with_drugs"]):
                for drug in matched:
                    flags.append(make_flag(rule, drug))
    return flags, missing


def selftest():
    """Regression test for except_if_drugs on the PPI duration rule.

    Default direction: an except drug whose duration is not recorded does NOT
    exempt the rule, and is reported in missing_fields.
    """
    rules = load_rules()
    aliases, parts = drug_resolve.load_aliases()
    con = sqlite3.connect(f"file:{drug_resolve.DB_PATH}?mode=ro", uri=True)
    base = {"age": 70, "sex": "male", "weight_kg": 70, "scr_umol_l": 80.0,
            "diagnoses": []}
    # (label, drugs, durations, expect BEERS-04 to fire, expected missing)
    cases = [
        ("a. 奥美拉唑 17 周单药", ["奥美拉唑"], {"奥美拉唑": 17}, True, []),
        ("b. 奥美拉唑 17 周 + 泼尼松（未记时长）", ["奥美拉唑", "泼尼松"],
         {"奥美拉唑": 17}, True, ["duration_weeks:prednisone"]),
        ("c. 奥美拉唑 17 周 + 泼尼松 12 周", ["奥美拉唑", "泼尼松"],
         {"奥美拉唑": 17, "泼尼松": 12}, False, []),
        ("d. 奥美拉唑 17 周 + 布洛芬 4 周（短程）", ["奥美拉唑", "布洛芬"],
         {"奥美拉唑": 17, "布洛芬": 4}, True, []),
    ]
    bad = 0
    try:
        for label, drugs, durations, expect_fire, expect_missing in cases:
            payload = dict(base, drugs=drugs, durations=durations)
            flags, missing = check(payload, rules, aliases, parts, con)
            ids = [f["rule_id"] for f in flags]
            fired = "BEERS-04" in ids
            miss_ok = all(m in missing for m in expect_missing)
            ok = fired == expect_fire and miss_ok
            bad += 0 if ok else 1
            print(f"[{'PASS' if ok else 'FAIL'}] {label}: "
                  f"flags={ids} missing={missing} "
                  f"（期望 BEERS-04 {'触发' if expect_fire else '不触发'}"
                  + (f"，missing 含 {expect_missing}" if expect_missing else "")
                  + "）")
    finally:
        con.close()
    print(f"selftest: {len(cases) - bad}/{len(cases)} 通过")
    return 1 if bad else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp",
                    help="patient JSON file with drugs / age / labs")
    ap.add_argument("--selftest", action="store_true",
                    help="run the built-in regression test and exit")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if not args.inp:
        ap.error("需要 --in 或 --selftest")

    with open(args.inp, encoding="utf-8") as f:
        payload = json.load(f)
    rules = load_rules()

    aliases, parts = drug_resolve.load_aliases()
    con = sqlite3.connect(f"file:{drug_resolve.DB_PATH}?mode=ro", uri=True)
    try:
        flags, missing = check(payload, rules, aliases, parts, con)
    finally:
        con.close()

    print(json.dumps({"flags": flags, "missing_fields": missing,
                     "n_rules": len(rules)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
