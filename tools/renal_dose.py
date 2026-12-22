#!/usr/bin/env python3
"""Renal function helpers.

Cockcroft-Gault creatinine clearance:
    crcl = (140 - age) * weight_kg / (72 * scr_mgdl)
    scr_mgdl = scr_umol_l / 88.4
    female: crcl *= 0.85

No field is ever filled with a default. Any missing or invalid field
returns crcl=None and the field name is listed in ``missing``.

Thin CLI (the formula lives in cockcroft_gault only):
    python tools/renal_dose.py --in patient.json
    -> {"crcl": float|null, "stage": str|null, "missing": [...]}
"""
import argparse
import json
import sys

UMOL_PER_MGDL = 88.4
FEMALE_TOKENS = {"female", "f", "女"}
MALE_TOKENS = {"male", "m", "男"}
FIELDS = ("age", "weight_kg", "scr_umol_l", "sex")


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def cockcroft_gault(age=None, weight_kg=None, scr_umol_l=None, sex=None):
    """Return (crcl, missing). missing is a list of field names."""
    values = {"age": age, "weight_kg": weight_kg,
              "scr_umol_l": scr_umol_l, "sex": sex}
    missing = []
    for name in FIELDS:
        value = values[name]
        if name == "sex":
            if value is None:
                missing.append(name)
            elif str(value).strip().lower() not in FEMALE_TOKENS | MALE_TOKENS:
                missing.append(name)
        elif not _is_number(value):
            missing.append(name)
    if missing:
        return None, missing

    scr_mgdl = scr_umol_l / UMOL_PER_MGDL
    crcl = (140 - age) * weight_kg / (72 * scr_mgdl)
    if str(sex).strip().lower() in FEMALE_TOKENS:
        crcl *= 0.85
    return round(crcl, 1), []


def stage_label(crcl):
    """Stage label for a computed CrCl, or None.

    The label is a name policy acts on (policy.RENAL_ACTION_STAGES); CrCl
    outside those bands gives None, as does an unknown CrCl. The cut-offs
    come from policy.RENAL_STAGES through policy.renal_stage: this module
    defines no stage name or threshold literal of its own. The import is
    lazy because policy imports this module (FIELDS).
    """
    if crcl is None:
        return None
    import policy    # noqa: E402
    stage = policy.renal_stage(crcl)
    return stage if stage in policy.RENAL_ACTION_STAGES else None


def main(argv=None):
    """--in patient JSON -> one JSON line on stdout. Exit 0 even when fields
    are missing (crcl=null, missing=[...]); never substitutes a default."""
    sys.dont_write_bytecode = True
    ap = argparse.ArgumentParser(description="Cockcroft-Gault CrCl (no defaults)")
    ap.add_argument("--in", dest="inp", required=True,
                    help="patient JSON file with age / weight_kg / scr_umol_l / sex")
    args = ap.parse_args(argv)

    with open(args.inp, encoding="utf-8") as f:
        patient = json.load(f)
    patient = patient if isinstance(patient, dict) else {}
    crcl, missing = cockcroft_gault(
        age=patient.get("age"), weight_kg=patient.get("weight_kg"),
        scr_umol_l=patient.get("scr_umol_l"), sex=patient.get("sex"))
    print(json.dumps({"crcl": crcl, "stage": stage_label(crcl),
                      "missing": missing}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
