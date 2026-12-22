#!/usr/bin/env python3
"""Verify model output against a trace file (G2 evidence layer).

Usage:
    python tools/verify.py --out model_out.json --trace out/trace/case_007.json [--to out/verified.json]

Rules:
  - evidence empty                         -> drop the finding, count it
  - cites an F id absent from the trace    -> drop the finding, count it
  - risk not in the whitelist (DDI/RENAL/PIM/DUP), or the cited facts do
    not match the risk's fact type         -> drop (type_mismatch), count it
  - cites an existing fact but level or numeric values differ
                                           -> rewrite from the fact
  - qualitative claim words in statement  -> keep the finding, add a warning
  - every finding dropped                  -> status = "UNKNOWN"
  - surviving findings get source_id (always a list) and verified=true,
    and action is split into model_action / final_action
"""
import argparse
import json
import math
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # avoid creating tools/__pycache__
import trace as trace_mod  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "out" / "verified.json"
LEVEL_RANK = {"Major": 3, "Moderate": 2, "Minor": 1, "Unknown": 0}
# finding.risk may only cite facts of the matching type.
RISK_TO_TYPE = {"DDI": "ddi", "RENAL": "renal", "PIM": "pim", "DUP": "dup"}
# Qualitative claim words: the finding is kept, but reported in warnings.
QUALITATIVE_CLAIMS = ("可以合用", "安全", "无相互作用", "风险较低", "无需调整", "不必")
REF_RE = re.compile(r"^[Ff](\d+)$")


def canon_ref(ref):
    """Normalise 'f1 ' -> 'F1'; return None when it is not an F id."""
    m = REF_RE.match(ref.strip()) if isinstance(ref, str) else None
    return f"F{int(m.group(1))}" if m else None


def as_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def same_number(a, b):
    return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12)


def format_number(value):
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def numeric_fields(fact):
    """(key, value) pairs of the fact that carry a number."""
    for key, value in fact.items():
        if key in trace_mod.RESERVED_KEYS:
            continue
        if as_number(value) is not None:
            yield key, value


def referenced_levels(fact):
    level = fact.get("level")
    return level.strip() if isinstance(level, str) and level.strip() else None


def correct_finding(finding, facts, refs, index, corrections):
    """Rewrite level / numbers from the cited facts. Mutates ``finding``."""

    def note(field, was, now, fid):
        corrections.append({"index": index, "field": field, "was": was,
                            "now": now, "fact": fid})

    # level: must equal the level of a cited fact; otherwise use the most severe.
    levels = [(fid, referenced_levels(facts[fid])) for fid in refs]
    levels = [(fid, lv) for fid, lv in levels if lv]
    if levels:
        given = finding.get("level")
        given = given.strip().lower() if isinstance(given, str) else None
        if given not in {lv.lower() for _, lv in levels}:
            fid, level = max(levels, key=lambda x: LEVEL_RANK.get(x[1], -1))
            note("level", finding.get("level"), level, fid)
            finding["level"] = level

    # numbers: structured fields that share a key with a cited fact ...
    for fid in refs:
        for key, value in numeric_fields(facts[fid]):
            if key in finding:
                was = finding[key]
                number = as_number(was)
                if number is None or not same_number(number, as_number(value)):
                    note(key, was, value, fid)
                    finding[key] = value

    # ... and "<label> <number>" mentions inside the statement text.
    statement = finding.get("statement")
    if isinstance(statement, str):
        for fid in refs:
            fact = facts[fid]
            for key, value in numeric_fields(fact):
                label = fact.get("name") if isinstance(fact.get("name"), str) else key
                pattern = re.compile(
                    r"(" + re.escape(label) + r"\s*(?:为|是|:|：|=)?\s*)(-?\d+(?:\.\d+)?)",
                    re.IGNORECASE,
                )

                def repl(m, _fid=fid, _key=key, _value=value):
                    number = as_number(m.group(2))
                    if number is not None and same_number(number, as_number(_value)):
                        return m.group(0)
                    note(f"statement:{_key}", m.group(2), format_number(_value), _fid)
                    return m.group(1) + format_number(_value)

                statement = pattern.sub(repl, statement)
        finding["statement"] = statement


def source_ids_for(facts, refs):
    """Always a list; empty when the cited facts carry no source_id."""
    seen = []
    for fid in refs:
        sid = facts[fid].get("source_id")
        if sid and sid not in seen:
            seen.append(sid)
    return seen


def verify(model, trace):
    facts = trace_mod.facts_by_id(trace)
    raw = model.get("findings") if isinstance(model, dict) else None
    raw = raw if isinstance(raw, list) else []

    kept, dropped, corrections, warnings = [], [], [], []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            dropped.append({"index": index, "reason": "malformed"})
            continue
        evidence = item.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            dropped.append({"index": index, "reason": "empty_evidence",
                            "statement": item.get("statement")})
            continue
        refs = [canon_ref(r) for r in evidence]
        missing = [r for r in refs if r is None or r not in facts]
        if missing:
            dropped.append({"index": index, "reason": "bad_ref",
                            "refs": evidence, "statement": item.get("statement")})
            continue

        expected_type = RISK_TO_TYPE.get(
            str(item.get("risk", "")).strip().upper())
        if (expected_type is None
                or any(facts[fid].get("type") != expected_type for fid in refs)):
            dropped.append({"index": index, "reason": "type_mismatch",
                            "risk": item.get("risk"), "refs": refs,
                            "statement": item.get("statement")})
            continue

        finding = dict(item)
        finding["evidence"] = refs
        correct_finding(finding, facts, refs, index, corrections)
        statement = finding.get("statement")
        if isinstance(statement, str):
            hits = [w for w in QUALITATIVE_CLAIMS if w in statement]
            if hits:
                warnings.append({"index": index, "reason": "qualitative_claim",
                                 "matches": hits})
        finding["model_action"] = item.get("action")
        finding["final_action"] = item.get("action")  # same for now
        finding.pop("action", None)
        finding["source_id"] = source_ids_for(facts, refs)
        finding["verified"] = True
        kept.append(finding)

    total = len(raw)
    if total and not kept:
        status = "UNKNOWN"
    else:
        status = model.get("status", "VERIFIED") if isinstance(model, dict) else "VERIFIED"

    unknowns = model.get("unknowns") if isinstance(model, dict) else None
    unknowns = unknowns if isinstance(unknowns, list) else []
    return {
        "case_id": trace.get("case_id"),
        "status": status,
        "findings": kept,
        "unknowns": unknowns,
        "stats": {
            "kept": len(kept),
            "dropped": len(dropped),
            "unsupported_rate": round(len(dropped) / total, 4) if total else 0.0,
        },
        "dropped": dropped,
        "corrections": corrections,
        "warnings": warnings,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True, help="model output JSON to verify")
    ap.add_argument("--trace", required=True, help="trace file written by trace.py")
    ap.add_argument("--to", default=str(DEFAULT_OUT), help="where to write verified.json")
    args = ap.parse_args()

    with open(args.out, encoding="utf-8") as f:
        model = json.load(f)
    result = verify(model, trace_mod.load_trace(args.trace))

    target = Path(args.to)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
