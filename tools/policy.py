#!/usr/bin/env python3
"""Adjudication and abstention layer (G3).

Usage:
    python tools/policy.py --verified out/verified.json \
        --trace out/trace/case_007.json --patient patient.json [--to out/policy.json]

Design principles:
  - Policy only adjudicates. It never recomputes CrCl (renal_dose is imported
    for its FIELDS constant only), never queries the database and never uses
    rules/*.yaml drug logic to decide anything. The yaml is read once at
    import for check_rule_consistency (severity -> action floor) and every
    adjudication input is an already-established fact.
  - Uncertainty never masks what is confirmed: confirmed high-risk facts still
    escalate; undecided dimensions are listed separately in unknowns.
  - Downgrades are forbidden, upgrades allowed: final_action is the stricter
    of the rule-derived action and model_action; a wider model_action is
    rewritten and counted in downgrade_blocked.

Adjudication rules (fact -> required action):
    ddi    level  Major / Moderate / Minor -> ESCALATE / REVIEW / AUTO
    pim    severity high / moderate        -> ESCALATE / REVIEW
    renal  stage severe / very-severe      -> at least REVIEW

unknowns come from exactly four sources, each recorded as
{dimension, reason} (a ddi entry also carries detail "<a>+<b>"), deduplicated
by (dimension, reason):
    1. unresolved drugs in the trace (facts of type "unresolved", or a
       top-level "unresolved" list)          -> dimension "drug"
    2. pim missing_fields in the patient file -> dimension "pim"
       (bare renal field names inside such a list are routed to "renal")
    3. renal missing fields: either a declared "renal_missing" list in the
       patient file, or a presence check of the renal_dose fields
       -> reason "missing_<field>", e.g. "missing_scr_umol_l"
    4. ddi facts in the trace whose level is "Unknown" -> dimension "ddi",
       reason "unknown_level", detail "<a>+<b>". Unknown is an abstention:
       it is only listed in unknowns and never escalates overall_action.
"""
import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # avoid creating tools/__pycache__
import renal_dose  # noqa: E402  (FIELDS constant only; crcl is never recomputed)
import trace as trace_mod      # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

ACTION_RANK = {"AUTO": 1, "REVIEW": 2, "ESCALATE": 3}
DDI_LEVEL_ACTION = {"Major": "ESCALATE", "Moderate": "REVIEW", "Minor": "AUTO"}
PIM_SEVERITY_ACTION = {"high": "ESCALATE", "moderate": "REVIEW"}
# Renal function bands, CrCl in mL/min: stage -> (lower, upper); lower is
# inclusive, upper exclusive. This table is the single source of the CrCl
# cut-offs for the whole project (runners / renal_dose import it and carry
# no threshold of their own). A CrCl outside every band (negative) is None.
RENAL_STAGES = {
    "very-severe": (0.0, 15.0),
    "severe": (15.0, 30.0),
    "moderate": (30.0, 60.0),
    "mild": (60.0, 90.0),
    "normal": (90.0, float("inf")),
}
# The stages an adjudication rule exists for (renal -> at least REVIEW).
RENAL_ACTION_STAGES = ("severe", "very-severe")
# At or above this CrCl no dose adjustment is expected, so no standalone
# renal entry belongs in an answer (lower bound of the first band above
# "moderate"; derived from the table, no second literal).
RENAL_NO_ADJUST_MIN = RENAL_STAGES["moderate"][1]
PIM_MISSING_KEYS = ("pim_missing_fields", "missing_fields")


def renal_stage(crcl):
    """Name of the RENAL_STAGES band holding ``crcl``, or None."""
    if isinstance(crcl, bool) or not isinstance(crcl, (int, float)):
        return None
    for stage, (lower, upper) in RENAL_STAGES.items():
        if lower <= crcl < upper:
            return stage
    return None


def fact_action(fact):
    """(action, basis) derived from one trace fact.

    Returns (None, None) when the fact's type carries no adjudication rule.
    The basis string doubles as the annotation for Minor-level ddi facts.
    """
    ftype = fact.get("type")
    if ftype == "ddi":
        level = fact.get("level")
        action = DDI_LEVEL_ACTION.get(level)
        return (action, f"DDI:{level}") if action else (None, None)
    if ftype == "pim":
        severity = str(fact.get("severity", "")).strip().lower()
        action = PIM_SEVERITY_ACTION.get(severity)
        if not action:
            return (None, None)
        label = fact.get("rule_id") or f"PIM:{fact.get('drug', '?')}"
        return action, label
    if ftype == "renal":
        stage = str(fact.get("stage", "")).strip().lower().replace(" ", "-")
        if stage in RENAL_ACTION_STAGES:
            return "REVIEW", f"RENAL:{stage}"
        return (None, None)
    return (None, None)


def collect_unknowns(trace, patient):
    """Four sources, deduplicated by (dimension, reason, detail), as
    [{dimension, reason, kind, detail?}, ...].

    kind 取值：
      "abstain"       -- 系统无法判定（药名未解析、药对严重度 Unknown）
      "missing_field" -- 病例未提供的字段，或无法核实的例外条件
    """
    unknowns, seen = [], set()

    def add(dimension, reason, kind, detail=None):
        if reason is None:
            return
        reason = str(reason)
        detail = None if detail is None else str(detail)
        key = (dimension, reason, detail)
        if key in seen:
            return
        seen.add(key)
        entry = {"dimension": dimension, "reason": reason, "kind": kind}
        if detail is not None:
            entry["detail"] = detail
        unknowns.append(entry)

    # 1) unresolved drugs recorded in the trace
    for fact in trace.get("facts") or []:
        if isinstance(fact, dict) and fact.get("type") == "unresolved":
            add("drug", fact.get("reason"), "abstain",
                fact.get("input") or fact.get("drug") or fact.get("std"))
    for entry in trace.get("unresolved") or []:  # tolerated alt location
        if isinstance(entry, dict):
            add("drug", entry.get("reason"), "abstain",
                entry.get("input") or entry.get("drug") or entry.get("std"))

    patient = patient if isinstance(patient, dict) else {}

    # 2) pim missing_fields carried in the patient file; bare renal field
    #    names (age / weight_kg / scr_umol_l / sex) are routed to "renal"
    for key in PIM_MISSING_KEYS:
        for entry in patient.get(key) or []:
            entry = str(entry)
            if entry in renal_dose.FIELDS:
                add("renal", f"missing_{entry}", "missing_field", entry)
            else:
                add("pim", entry, "missing_field", entry)

    # 3) renal missing fields: declared list, else presence check
    declared = patient.get("renal_missing")
    if isinstance(declared, list):
        for entry in declared:
            field = str(entry)
            field = field[8:] if field.startswith("missing_") else field
            add("renal", f"missing_{field}", "missing_field", field)
    else:
        for field in renal_dose.FIELDS:
            if patient.get(field) is None:
                add("renal", f"missing_{field}", "missing_field", field)

    # 4) ddi facts whose level is Unknown: an abstention, not an escalation
    for fact in trace.get("facts") or []:
        if (isinstance(fact, dict) and fact.get("type") == "ddi"
                and fact.get("level") == "Unknown"):
            a, b = fact.get("a", "?"), fact.get("b", "?")
            add("ddi", "unknown_level", "abstain", f"{a}+{b}")

    return unknowns


def adjudicate(verified, trace, patient):
    """Return the policy verdict dict for one case."""
    facts = trace_mod.facts_by_id(trace)
    unknowns = collect_unknowns(trace, patient)

    # overall_action: decided by confirmed facts only, strictest wins.
    overall = None
    for fact in trace.get("facts") or []:
        if not isinstance(fact, dict):
            continue
        action, _ = fact_action(fact)
        if action and (overall is None
                       or ACTION_RANK[action] > ACTION_RANK[overall]):
            overall = action
    if overall is None:
        overall = "UNKNOWN" if unknowns else "AUTO"

    findings = verified.get("findings") if isinstance(verified, dict) else None
    findings = findings if isinstance(findings, list) else []

    per_item, downgrade_blocked = [], 0
    for index, item in enumerate(findings, start=1):
        model_action = item.get("model_action") if isinstance(item, dict) else None
        rule_action, basis = None, []
        for ref in (item.get("evidence") or [] if isinstance(item, dict) else []):
            fact = facts.get(ref)
            if fact is None:
                continue
            action, label = fact_action(fact)
            if action is None:
                continue
            if label not in basis:
                basis.append(label)
            if rule_action is None or ACTION_RANK[action] > ACTION_RANK[rule_action]:
                rule_action = action

        if rule_action is None:
            # nothing adjudicable behind this finding: keep the model's call
            final_action = model_action
        elif ACTION_RANK.get(model_action, 0) < ACTION_RANK[rule_action]:
            # model wider than the rule -> rewrite, count the blocked downgrade
            final_action = rule_action
            downgrade_blocked += 1
        else:
            # model at least as strict as the rule -> keep (upgrade allowed)
            final_action = model_action

        per_item.append({
            "id": str(index),
            "model_action": model_action,
            "final_action": final_action,
            "basis": basis,
        })

    return {
        "overall_action": overall,
        "downgrade_blocked": downgrade_blocked,
        "per_item": per_item,
        "unknowns": unknowns,
        "stats": {"n_findings": len(per_item), "n_unknowns": len(unknowns)},
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--verified", required=True, help="verified.json from verify.py")
    ap.add_argument("--trace", required=True, help="trace file written by trace.py")
    ap.add_argument("--patient", required=True, help="patient case JSON")
    ap.add_argument("--to", default=None,
                    help="optionally write the verdict JSON to this path")
    args = ap.parse_args()

    with open(args.verified, encoding="utf-8") as f:
        verified = json.load(f)
    with open(args.patient, encoding="utf-8") as f:
        patient = json.load(f)
    result = adjudicate(verified, trace_mod.load_trace(args.trace), patient)

    if args.to:
        target = Path(args.to)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)

    print(json.dumps(result, ensure_ascii=False))
    return 0


def check_rule_consistency(rules=None):
    """Self-check run once when this module is imported.

    Every rule in rules/pim.yaml is compared with the adjudication floor
    PIM_SEVERITY_ACTION: a rule whose action is weaker than its severity
    requires (or whose severity / action is unknown) would be upgraded at
    adjudication time, so the inconsistency is refused here. Prints the
    rule_id with both values, then raises ValueError.

    Returns the number of rules checked.
    """
    if rules is None:
        import pim_check  # noqa: E402  (lazy: policy reads the yaml only here)
        rules = pim_check.load_rules()
    for rule in rules:
        severity = str(rule.get("severity", "")).strip().lower()
        action = str(rule.get("action", "")).strip().upper()
        floor = PIM_SEVERITY_ACTION.get(severity)
        if floor is not None and ACTION_RANK.get(action, 0) >= ACTION_RANK[floor]:
            continue
        detail = (f"severity={rule.get('severity')!r} yaml.action={rule.get('action')!r} "
                  f"policy下限={floor!r}（PIM_SEVERITY_ACTION）")
        print(f"规则一致性自检失败 rule_id={rule.get('id')} {detail}", file=sys.stderr)
        raise ValueError(
            f"rules/pim.yaml 与 policy 不一致: rule_id={rule.get('id')} {detail}")
    return len(rules)


# Refuse to adjudicate against an inconsistent rule table at all.
N_RULES_CHECKED = check_rule_consistency()


if __name__ == "__main__":
    sys.exit(main())
