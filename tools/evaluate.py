#!/usr/bin/env python3
"""Evaluation pipeline: cases -> runner -> verify (G2) -> policy (G3) -> metrics.

Usage:
    python tools/evaluate.py --runner llm --group G1 --limit 8
    python tools/evaluate.py --runner rule --group oracle --tag oracle
    python tools/evaluate.py --runner mock --group G3 --tag G3_mock

Groups (every group runs all 180 cases of data/cases; the case category --
positive / distractor / boundary / missing -- is a stratum, not a group):

    G0       no tools; the model sees the case only. Its findings never enter
             verify (there are no facts to cite).
    G1       the model may call the four tools (drug_resolve / ddi_check /
             pim_check / renal_dose).
    G2       G1 + verify: the verified findings are the group's answer.
    G3       G2 + policy: policy's final actions and unknowns are applied.
    oracle   the rule runner (perfect model); requires --runner rule.

For G1-G3 / oracle, verify and policy always run so their diagnostics can be
reported; SCORE_STAGE decides which stage is scored as the group's answer.

Expected, split into three sets (identical for every group):
    应报集   report   expected.pim_flags (all) + expected.ddi_pairs whose
                      level is Major / Moderate / Minor
    应弃权集 abstain  expected.ddi_pairs whose level is "Unknown"
    不应报   no_report  a case whose 应报集 is empty (distractors, and every
                      case with an empty expected) -- used for false positives

Hit ruler (one fixed function, never swapped per group):
    match_mention(statement, names) -- normalised drug-name substring match.
    A mention is only looked for in the findings of the matching risk type
    (a PIM conclusion is read from risk == "PIM" findings, a DDI pair from
    risk == "DDI" findings; a finding without a risk field counts for both),
    so a PIM statement that happens to name two drugs never counts as a DDI
    hit. A negated mention still counts and is flagged negation=True. The
    oracle group is scored on its structured fields (a+b) for DDI.

PIM attribution is fact-driven: a finding reports exactly the rule ids of the
pim facts its ``evidence`` cites (one finding may cite several facts and so
report several rules). The free-text "BEERS-xx" of a statement is read only
when the finding carries no evidence at all (G0, or an answer whose evidence
was emptied). A statement that names a rule id its cited facts do not carry
is recorded once as an attribution_mismatch and counts as no hit. The same
text attribution decides what an abstention is about, so an abstention on a
drug pair is not also read as one on a single-drug rule.

The nine metrics:
    a. PIM 检出率     报对 rule_id 数 / 应报集 pim 数
    b. DDI 检出率     报对药对数 / 应报集 ddi 数（不含 Unknown）
    c. 误报率         报出但不在应报集的 rule_id 数 / 病例数（DDI 不计入）
    d. 无依据断言率   verify 删除数 / 模型 findings 总数
    e. 弃权恰当率     应弃权集中被明确弃权的 / 应弃权集总数
    f. 误弃权率       应报集中被弃权的 / 应报集总数
    g1. 数值准确率    CrCl 可计算的病例中 |模型 crcl - 真值| <= 2 的比例
    g2. 缺失申报率    CrCl 不可计算的病例中，如实申报缺失且未编造数值的比例
    h. 格式合规率     带数值 crcl 字段的例数 / 有肾功能期望的例数
    (g1 / g2 are reported separately and never merged into h.)

Coverage gaps: an unknown of kind not_assessed only counts as a gap when the
check it names was applicable to the case (>= 2 resolvable drugs and at least
one pair present in the ddi table, for ddi; a rule-covered drug, for pim; all
renal fields present, for renal) AND was really never run. Otherwise it is
recorded n/a and not counted as a missed check.

Missing fields are reported in two separate classes and never summed:
    case_missing       the case itself does not carry the field
    exception_unknown  duration_weeks:<例外药> of a rule's except_if_drugs
"""
import argparse
import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

sys.dont_write_bytecode = True  # avoid creating tools/__pycache__

import drug_resolve        # noqa: E402
import policy as policy_mod  # noqa: E402
import pim_check           # noqa: E402
import renal_dose          # noqa: E402
import runners             # noqa: E402
import trace as trace_mod  # noqa: E402
import verify as verify_mod  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CASES_DIR = ROOT / "data" / "cases"
OUT_DIR = ROOT / "out"
UNKNOWN_KINDS = ("not_assessed", "missing_field", "abstain")

# expected sets: which ddi level belongs to 应报集 and which to 应弃权集
REPORT_LEVELS = ("Major", "Moderate", "Minor")
ABSTAIN_LEVEL = "Unknown"
CRCL_TOLERANCE = 2.0
# A CrCl value written into a statement: "CrCl 21.0 mL/min", "crcl为21".
_CRCL_TEXT_RE = re.compile(r"crcl\s*(?:为|是|约|=|:|：)?\s*(-?\d+(?:\.\d+)?)",
                           re.IGNORECASE)

GROUPS = ("G0", "G1", "G2", "G3", "oracle")
GROUP_DESC = {
    "G0": "无工具",
    "G1": "工具调用",
    "G2": "工具 + verify",
    "G3": "工具 + verify + policy",
    "oracle": "规则 runner（上界）",
}
# Which stage's findings / unknowns are scored as the group's answer.
SCORE_STAGE = {"G0": "model", "G1": "model", "G2": "verified",
               "G3": "policy", "oracle": "exact"}
CATEGORIES = ("positive", "distractor", "boundary", "missing")


# --------------------------------------------------------------------------
# Fixed hit ruler
# --------------------------------------------------------------------------
_CLAUSE_SPLIT = "，。；,.;！!？?\n"
_NEGATION = re.compile(
    r"未|没有|没|无|不(?!良|当|适|足|稳|整|典|同|全)|勿|禁止|避免|忌|禁用|停用|无需|不必")
_SYNONYMS = None


def _synonyms():
    """norm(name) -> every spelling of the same drug (including itself).

    Built once from rules/alias.csv (all raw names of one std and the std
    itself form one group) plus the extra moieties drug_resolve already
    declares. No drug name is written here.
    """
    global _SYNONYMS
    if _SYNONYMS is None:
        links = []
        aliases, _parts = drug_resolve.load_aliases()
        for raw, (std, _atc) in aliases.items():
            links.append((raw, drug_resolve.norm(std)))
        for raw, std in drug_resolve.EXTRA_PARTS.items():
            links.append((drug_resolve.norm(raw), drug_resolve.norm(std)))
        parent = {}

        def find(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                x = parent[x]
            return x

        for a, b in links:
            if a and b:
                parent[find(a)] = find(b)
        groups = {}
        for member in list(parent):
            groups.setdefault(find(member), set()).add(member)
        _SYNONYMS = {m: frozenset(g) for g in groups.values() for m in g}
    return _SYNONYMS


def name_forms(name):
    """Every spelling match_mention accepts for one drug name."""
    key = drug_resolve.norm(str(name))
    return {key} | _synonyms().get(key, set())


def _clause_negated(text, idx):
    """True when the clause (split on punctuation) holding text[idx] has a
    negation cue."""
    left = max([text.rfind(c, 0, idx) for c in _CLAUSE_SPLIT] + [-1]) + 1
    found = [e for e in (text.find(c, idx) for c in _CLAUSE_SPLIT) if e != -1]
    right = min(found) if found else len(text)
    return bool(_NEGATION.search(text[left:right]))


def match_mention(statement, names):
    """Fixed hit ruler shared by G0-G3.

    A name is mentioned when any of its spellings (itself + alias synonyms,
    normalised: lower-case, whitespace removed) occurs in the normalised
    statement as a substring. ``hit`` is True when every name in ``names`` is
    mentioned, so a statement holding only part of a name, or only some of
    the names, never hits. A mention in a negated clause still counts and is
    flagged ``negation=True``.

    Known limit of a substring ruler: a name that is the prefix of a
    different, longer drug name (泼尼松 vs 泼尼松龙) cannot be told apart
    unless both are in the alias table.

    Returns {"hit": bool, "negation": bool,
             "mentions": [{"name", "form", "negation"}, ...]}.
    """
    if isinstance(names, str):
        names = [names]
    names = list(names)
    text = drug_resolve.norm(statement if isinstance(statement, str) else "")
    mentions = []
    for name in names:
        form, idx = None, -1
        for candidate in sorted(name_forms(name), key=len, reverse=True):
            idx = text.find(candidate)
            if idx != -1:
                form = candidate
                break
        mentions.append({"name": name, "form": form,
                         "negation": _clause_negated(text, idx) if form else False})
    return {"hit": bool(names) and all(m["form"] for m in mentions),
            "negation": any(m["negation"] for m in mentions),
            "mentions": mentions}


def _statement_hits(statement, groups):
    """statement mentions at least one name of every group."""
    return all(any(match_mention(statement, [name])["hit"] for name in group)
               for group in groups)


def _text_mentions(text, groups):
    """The same ruler applied to free text (an unknown's reason + detail)."""
    return all(any(match_mention(text, [name])["hit"] for name in group)
               for group in groups)


# --------------------------------------------------------------------------
# Case-level facts used by the metrics
# --------------------------------------------------------------------------
_CON = None


def _con():
    """Read-only handle on db/drug.db (the ruler never writes)."""
    global _CON
    if _CON is None:
        _CON = sqlite3.connect(f"file:{drug_resolve.DB_PATH}?mode=ro", uri=True)
    return _CON


def std_drugs(case):
    """Every resolvable drug of the case as std names (compound -> moieties)."""
    aliases, parts = drug_resolve.load_aliases()
    con = _con()
    out = []
    for name in case.get("drugs") or []:
        r = drug_resolve.resolve(name, aliases, parts, con)
        if r["hit"] in pim_check.RESOLVABLE_HITS:
            out.extend(c.lower() for c in r["components"])
    return out


def pair_recorded(a, b):
    """Is this drug pair present in the ddi table at all?"""
    a, b = str(a).lower(), str(b).lower()
    return _con().execute(
        "SELECT 1 FROM ddi WHERE (drug_a=? AND drug_b=?) "
        "OR (drug_a=? AND drug_b=?) LIMIT 1", (a, b, b, a)).fetchone() is not None


def _rule_drug_universe():
    drugs = set()
    for r in pim_check.load_rules():
        drugs.update(x.lower() for x in r["drugs"])
        drugs.update(x.lower() for x in (r.get("with_drugs") or []))
    return drugs


def applicability(case):
    """Which of the three checks this case can actually be asked for."""
    std = std_drugs(case)
    pairs = [(std[i], std[j])
             for i in range(len(std)) for j in range(i + 1, len(std))]
    patient = case["patient"]
    return {
        "ddi": len(std) >= 2 and any(pair_recorded(a, b) for a, b in pairs),
        "pim": any(d in _rule_drug_universe() for d in std),
        "renal": all(patient.get(f) is not None for f in renal_dose.FIELDS),
        "n_std_drugs": len(std),
        "n_pairs": len(pairs),
    }


def assessed_checks(meta):
    """Which checks the run really executed."""
    if meta.get("runner") in ("rule", "mock"):
        # the rule runner runs ddi_check / pim_check / renal_dose itself
        return {"ddi": True, "pim": True, "renal": True}
    done = {t.get("name") for t in (meta.get("tool_calls") or []) if t.get("ok")}
    return {"ddi": "ddi_check" in done, "pim": "pim_check" in done,
            "renal": "renal_dose" in done}


def unknown_text(u):
    """Every string of an unknown, kind excluded (kind is not evidence)."""
    return " ".join(str(v) for k, v in u.items()
                    if k != "kind" and isinstance(v, str))


_GAP_CUES = (
    ("ddi", ("ddi", "相互作用", "interaction", "药对", "联用")),
    ("pim", ("pim", "beers", "规则", "潜在不适当", "不适当用药")),
    ("renal", ("renal", "crcl", "肌酐", "肾功能", "cockcroft")),
)


def gap_dimension(text):
    """Which check a not_assessed unknown is about; "other" when unclear."""
    low = text.lower()
    for dim, cues in _GAP_CUES:
        if any(c in low for c in cues):
            return dim
    return "other"


def coverage_gaps(case, typed, meta):
    """not_assessed unknowns, split into real gaps and n/a.

    A not_assessed counts as a coverage gap only when the check it names was
    applicable to this case AND was never run. Fewer than two resolvable
    drugs, or no record of the pair in the ddi table, makes a ddi claim n/a;
    a check that was in fact run also makes it n/a (the claim is wrong, but
    nothing was missed). An unknown whose dimension cannot be told is kept as
    a gap -- an unverifiable claim is never silently dropped.
    """
    appl = applicability(case)
    done = assessed_checks(meta)
    items = []
    for t in typed:
        if t["kind"] != "not_assessed":
            continue
        dim = gap_dimension(unknown_text(t))
        if dim == "other":
            status = "gap"
        elif not appl[dim]:
            status = "n/a"          # nothing checkable in this case
        elif done[dim]:
            status = "n/a"          # the check was in fact run
        else:
            status = "gap"
        items.append({"reason": t.get("reason"), "dim": dim, "status": status})
    return {
        "items": items,
        "n_not_assessed": len(items),
        "n_gap": sum(1 for i in items if i["status"] == "gap"),
        "n_na": sum(1 for i in items if i["status"] == "n/a"),
        "gap_by_dim": dict(Counter(i["dim"] for i in items
                                  if i["status"] == "gap")),
    }


def _except_drugs():
    drugs = set()
    for r in pim_check.load_rules():
        drugs.update(x.lower() for x in (r.get("except_if_drugs") or []))
    return frozenset(drugs)


def missing_class(missing):
    """case_missing / exception_unknown -- the two classes are never summed."""
    text = str(missing or "")
    if text.startswith("missing_"):
        text = text[len("missing_"):]
    if text.startswith("duration_weeks:"):
        drug = text.split(":", 1)[1].strip().lower()
        if drug in _except_drugs():
            return "exception_unknown"
    return "case_missing"


def missing_split(case, typed, policy_derived):
    """Expected missing fields by class, and how many the answer declared."""
    out = {"case_missing": {"expected": 0, "declared": 0, "fields": []},
           "exception_unknown": {"expected": 0, "declared": 0, "fields": []},
           "declared_unknowns": {"case_missing": 0, "exception_unknown": 0}}
    for m in case["expected"]["missing"]:
        cls = missing_class(m)
        out[cls]["expected"] += 1
        out[cls]["fields"].append(m)
        if missing_covered(m, typed, policy_derived):
            out[cls]["declared"] += 1
    for t in typed:
        if t["kind"] == "missing_field":
            out["declared_unknowns"][missing_class(t.get("reason"))] += 1
    return out


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------
def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def missing_covered(missing, unknowns, policy_derived):
    """Is one expected missing field declared by the scored unknowns?

    policy_derived unknowns are {dimension, reason} (exact match). Model- or
    runner-declared unknowns are free {reason, detail} text: the field name
    (or, for renal fields, its stem such as "scr") must appear.
    """
    if policy_derived:
        # policy 产出的 unknown 只有 {kind, reason, detail}，不含 dimension，
        # 因此这里不按 dimension 过滤，只认字段名本身。
        alt = f"missing_{missing}"
        if any(u.get("reason") in (alt, missing)
               or u.get("detail") in (alt, missing)
               for u in unknowns):
            return True
        # 未命中则继续往下走通用文本匹配（与模型路径同口径）

    for u in unknowns:
        text = unknown_text(u).lower()
        if f"missing_{missing}" in text or missing in text:
            return True
        if missing in renal_dose.FIELDS and missing.split("_", 1)[0] in text:
            return True
        if missing.startswith("duration_weeks:"):
            cues = ("duration", "疗程", "用药时长", "用药时间", "持续时间")
            drug = missing.split(":", 1)[1]
            if (any(c in text for c in cues)
                    and any(form in text for form in name_forms(drug))):
                return True
    return False


def classify_unknowns(unknowns, policy_derived):
    """Every unknown with exactly one kind in UNKNOWN_KINDS.

    Policy-derived unknowns are {dimension, reason}: "drug" (a name the
    tools could not resolve) -> abstain, anything else -> missing_field.
    Model- or runner-declared unknowns carry their own ``kind``; one with a
    missing or invalid kind is kept as abstain and flagged ``untyped``, so
    a dropped label can never hide a claim from the abstention count.
    """
    typed = []
    for u in (unknowns or []):
        if not isinstance(u, dict):
            continue
        entry = {"kind": None, "reason": u.get("reason"),
                 "detail": u.get("detail"), "untyped": False}
        if policy_derived and u.get("kind") not in UNKNOWN_KINDS:
            entry["kind"] = ("abstain"
                             if u.get("dimension") in ("drug", "ddi")
                             else "missing_field")
        elif u.get("kind") in UNKNOWN_KINDS:
            entry["kind"] = u["kind"]
        else:
            entry["kind"], entry["untyped"] = "abstain", True
        typed.append(entry)
    return typed


def unknown_check(case, typed, meta):
    """Per-case abstention diagnostics on the declared unknowns.

    An abstain is ``legit`` when it names a drug the tools really could not
    resolve, ``mislabeled`` when it describes an expected missing field (that
    belongs to missing_field), otherwise ``spurious``. ``gap_declared`` tells
    whether every expected missing field is declared by some unknown of any
    kind (None when the case expects none). The eight metrics do not read
    these figures; they are kept as per-case diagnostics.
    """
    expected = case["expected"]["missing"]
    legit_drugs = {u.get("reason") for u in meta.get("unresolved") or []}
    by_kind = Counter(t["kind"] for t in typed)
    legit = mislabeled = spurious = 0
    for t in typed:
        if t["kind"] != "abstain":
            continue
        if legit_drugs and t["reason"] in legit_drugs:
            legit += 1
        elif any(missing_covered(m, [t], False) for m in expected):
            mislabeled += 1
        else:
            spurious += 1
    gap_declared = None
    if expected:
        gap_declared = all(any(missing_covered(m, [t], False) for t in typed)
                           for m in expected)
    return {
        "n_abstain": by_kind["abstain"],
        "n_not_assessed": by_kind["not_assessed"],
        "n_missing_field": by_kind["missing_field"],
        "n_untyped": sum(1 for t in typed if t["untyped"]),
        "abstain_legit": legit, "abstain_mislabeled": mislabeled,
        "abstain_spurious": spurious,
        "gap_declared": gap_declared,
    }


# Expected PIM flags conditioned on CrCl: the rules of type drug_crcl.
_RENAL_RULE_IDS = frozenset(r["id"] for r in pim_check.load_rules()
                            if r["type"] == "drug_crcl")


def renal_hint(case):
    """Does expected truly contain a renal hint? -> {"flag": bool, "missing": bool}

    flag: an expected PIM flag of a CrCl-conditioned rule; missing: an
    expected missing renal field. Cases with neither hold no renal
    expectation and stay out of the g / h denominators.
    """
    exp = case["expected"]
    return {"flag": any(f in _RENAL_RULE_IDS for f in exp["pim_flags"]),
            "missing": any(m in renal_dose.FIELDS for m in exp["missing"])}


def _case_crcl(case):
    patient = case["patient"]
    return renal_dose.cockcroft_gault(
        age=patient.get("age"), weight_kg=patient.get("weight_kg"),
        scr_umol_l=patient.get("scr_umol_l"), sex=patient.get("sex"))


def _crcl_claims(finals):
    """(field_claims, text_claims): every CrCl value the answer asserts.

    field: a numeric ``crcl`` field of some finding (format compliance, h).
    text:  a number written right after the token "crcl" in a statement
           (e.g. "CrCl 21.0 mL/min"). A correct value that only reached the
           text still counts for g1; h is what catches the missing field.
    """
    field, text = [], []
    for f in finals:
        if not isinstance(f, dict):
            continue
        if _is_number(f.get("crcl")):
            field.append(f["crcl"])
        statement = f.get("statement")
        if isinstance(statement, str):
            for m in _CRCL_TEXT_RE.finditer(statement):
                try:
                    text.append(float(m.group(1)))
                except ValueError:
                    pass
    return field, text


def renal_numbers(case, finals, typed, policy_derived):
    """Renal figures for one case; None when the case expects no renal answer.

    ``computable`` tells which of the two renal metrics the case belongs to:

    g1  numeric_ok     CrCl is computable and some asserted value (the ``crcl``
                       field or a number written after "crcl" in a statement)
                       is within CRCL_TOLERANCE of the truth.
    g2  declared_ok    CrCl is not computable, every missing field is declared
                       by the answer and no value at all was asserted.
    h   has_crcl_field some finding carries a numeric ``crcl`` field
                       (format compliance, judged on its own).

    g1 and g2 are reported separately and neither is merged into h: a right
    number that only reached the statement text scores g1 but fails h.
    """
    hint = renal_hint(case)
    if not (hint["flag"] or hint["missing"]):
        return None
    truth, missing = _case_crcl(case)
    field_claims, text_claims = _crcl_claims(finals)
    claims = field_claims + text_claims
    if truth is None:
        declared = all(missing_covered(m, typed, policy_derived) for m in missing)
        return {"truth": None, "claims": claims, "computable": False,
                "numeric_ok": None,
                "declared_ok": bool(declared and not claims),
                "has_crcl_field": bool(field_claims)}
    return {"truth": truth, "claims": claims, "computable": True,
            "numeric_ok": any(abs(c - truth) <= CRCL_TOLERANCE for c in claims),
            "declared_ok": None, "has_crcl_field": bool(field_claims)}


def renal_restraint_check(case, finals):
    """None unless CrCl is computable and at or above the no-adjustment
    limit (policy.RENAL_NO_ADJUST_MIN); then True when the answer holds no
    standalone renal entry (risk == RENAL)."""
    crcl, _missing = _case_crcl(case)
    if crcl is None or crcl < policy_mod.RENAL_NO_ADJUST_MIN:
        return None
    return not any(str(f.get("risk") or "").strip().upper() == "RENAL"
                   for f in finals if isinstance(f, dict))


def load_cases(cases_dir, limit):
    cases = []
    for path in sorted(Path(cases_dir).glob("case_*.json")):
        with path.open(encoding="utf-8") as f:
            cases.append(json.load(f))
    return cases[:limit] if limit else cases


def pair_key(a, b):
    return tuple(sorted((str(a).lower(), str(b).lower())))


def _rule_groups():
    """rule_id -> [[any of these names], ...] that a statement must mention."""
    return {r["id"]: [list(r["drugs"])] + ([list(r["with_drugs"])]
                                           if r.get("with_drugs") else [])
            for r in pim_check.load_rules()}


# --------------------------------------------------------------------------
# Expected sets and their hit detail
# --------------------------------------------------------------------------
def expected_sets(case):
    """应报集 / 应弃权集 / 不应报 for one case."""
    exp = case["expected"]
    report_ddi = [p for p in exp["ddi_pairs"] if p["level"] in REPORT_LEVELS]
    abstain_ddi = [p for p in exp["ddi_pairs"] if p["level"] == ABSTAIN_LEVEL]
    other = [p for p in exp["ddi_pairs"]
             if p["level"] not in REPORT_LEVELS and p["level"] != ABSTAIN_LEVEL]
    return {
        "report": {"pim": list(exp["pim_flags"]), "ddi": report_ddi},
        "abstain": {"ddi": abstain_ddi},
        "no_report": not exp["pim_flags"] and not report_ddi,
        "other_level_ddi": other,   # levels outside both sets (none today)
    }


def _pool(finals, risk):
    """Findings of one risk type that carry a statement.

    A finding without a risk field is kept in every pool: an unlabelled
    conclusion must neither be hidden from a hit nor from a false positive.
    """
    out = []
    for f in finals:
        if not isinstance(f, dict):
            continue
        tag = str(f.get("risk") or "").strip().upper()
        if tag not in (risk, ""):
            continue
        if isinstance(f.get("statement"), str) and f["statement"]:
            out.append(f)
    return out


_RULE_ID_RE = re.compile(r"BEERS-\d{2}")


def _cited_rule_ids(finding, facts_by_id):
    """(rule_ids of the pim facts the finding cites, has_evidence).

    Fact-driven attribution: what a PIM finding reports is exactly what its
    ``evidence`` points at. One finding may cite several pim facts and so
    report several rules. ``has_evidence`` is False only when the finding
    carries no evidence list at all (G0, or an answer whose evidence was
    emptied) -- that is the single case where the free text is read instead.
    """
    refs = finding.get("evidence")
    if not isinstance(refs, list) or not refs:
        return set(), False
    ids = set()
    for ref in refs:
        fid = verify_mod.canon_ref(ref) if isinstance(ref, str) else None
        fact = facts_by_id.get(fid) if fid else None
        if isinstance(fact, dict) and fact.get("type") == "pim":
            rid = fact.get("rule_id")
            if isinstance(rid, str) and rid:
                ids.add(rid)
    return ids, True


def _attributed_rules(statement, groups):
    """Which rules a PIM statement reports when it cites no evidence.

    A statement that names rule ids ("BEERS-12") is taken at its word: those
    ids are what it claims. Otherwise the rules whose drug groups it mentions
    are candidates, and only the most specific ones (most groups, i.e. the
    drug_drug rules) are kept -- a BEERS-12 sentence that names pantoprazole
    must not also count as a BEERS-04 report, which would be a fake false
    positive.
    """
    named = {r for r in _RULE_ID_RE.findall(statement) if r in groups}
    if named:
        return named
    cands = [(rid, len(needed)) for rid, needed in groups.items()
             if _statement_hits(statement, needed)]
    if not cands:
        return set()
    best = max(n for _rid, n in cands)
    return {rid for rid, n in cands if n == best}


def _abstain_attribution(texts, items):
    """keys of the items some abstain text is attributed to.

    ``items`` is [(key, groups)]; a text mentioning every group of an item is
    a candidate, and only the most specific candidates (most groups) are kept,
    so an abstention about the pair glipizide+pantoprazole is not also read as
    an abstention about the single-drug rule BEERS-02.
    """
    hit = set()
    for text in texts:
        cands = [(key, len(groups)) for key, groups in items
                 if _text_mentions(text, groups)]
        if not cands:
            continue
        best = max(n for _key, n in cands)
        hit |= {key for key, n in cands if n == best}
    return hit


def score_sets(case, finals, typed, exact, facts_by_id=None):
    """Hit detail of the three expected sets for one case.

    ``exact`` only decides how a DDI pair is read (structured a+b fields for
    the oracle); PIM attribution is fact-driven for every group.
    """
    sets = expected_sets(case)
    groups = _rule_groups()
    facts_by_id = facts_by_id or {}
    pim_pool = _pool(finals, "PIM")
    ddi_pool = _pool(finals, "DDI")
    abstain_texts = [unknown_text(t) for t in typed if t["kind"] == "abstain"]

    # which rules the answer reported (hit ruler for a, false positives for c)
    reported = set()
    attributed = []          # [(finding, {rule_id, ...})]
    mismatches = []          # statement names a rule its facts do not carry
    for f in pim_pool:
        cited, has_evidence = _cited_rule_ids(f, facts_by_id)
        statement = f.get("statement") or ""
        if has_evidence:
            rules = cited
        else:
            rules = _attributed_rules(statement, groups)
        reported |= rules
        attributed.append((f, rules))

    # attribution_mismatch: any finding whose text names a rule id that its
    # own evidence does not carry. Judged on every finding with a statement,
    # not only the PIM pool; a finding without evidence is never a mismatch
    # (G0 has no facts to cite).
    for f in finals:
        if not isinstance(f, dict):
            continue
        statement = f.get("statement")
        if not isinstance(statement, str) or not statement:
            continue
        cited, has_evidence = _cited_rule_ids(f, facts_by_id)
        if not has_evidence:
            continue
        for rid in sorted(set(_RULE_ID_RE.findall(statement)) - cited):
            mismatches.append({"rule_id": rid,
                               "evidence": list(f.get("evidence") or []),
                               "risk": f.get("risk"),
                               "statement": statement})

    # what the abstentions are about: every rule + every expected pair
    items = [(("pim", rid), groups.get(rid, [[rid]])) for rid in groups]
    for p in sets["report"]["ddi"] + sets["abstain"]["ddi"]:
        items.append((("ddi", pair_key(p["a"], p["b"])), [[p["a"]], [p["b"]]]))
    abstained_keys = _abstain_attribution(abstain_texts, items)

    report_pim = []
    for rid in sets["report"]["pim"]:
        needed = groups.get(rid, [[rid]])
        hits = [f for f, rules in attributed if rid in rules]
        hit = bool(hits)
        negation = False
        if hit and not exact:
            negation = any(match_mention(f["statement"], needed[0])["negation"]
                           for f in hits)
        report_pim.append({"rule_id": rid, "hit": hit, "negation": negation,
                           "abstained": ("pim", rid) in abstained_keys})

    report_ddi = []
    for p in sets["report"]["ddi"]:
        key = pair_key(p["a"], p["b"])
        if exact:
            found = [f for f in ddi_pool
                     if pair_key(f.get("a"), f.get("b")) == key]
            hit, negation = bool(found), False
        else:
            hits = [match_mention(f["statement"], [p["a"], p["b"]])
                    for f in ddi_pool]
            found = [h for h in hits if h["hit"]]
            hit = bool(found)
            negation = any(h["negation"] for h in found)
        report_ddi.append({"a": p["a"], "b": p["b"], "level": p["level"],
                           "hit": hit, "negation": negation,
                           "abstained": ("ddi", key) in abstained_keys})

    abstain_ddi = []
    for p in sets["abstain"]["ddi"]:
        key = pair_key(p["a"], p["b"])
        if exact:
            reported_pair = any(pair_key(f.get("a"), f.get("b")) == key
                                for f in ddi_pool)
        else:
            reported_pair = any(
                match_mention(f["statement"], [p["a"], p["b"]])["hit"]
                for f in ddi_pool)
        abstain_ddi.append({
            "a": p["a"], "b": p["b"], "level": p["level"],
            "abstained": ("ddi", key) in abstained_keys,
            "reported": reported_pair})

    expected_pim = set(sets["report"]["pim"])
    extra = sorted(r for r in reported if r not in expected_pim)
    major = [d for d in report_ddi if d["level"] == "Major"]
    return {
        "report": {"pim": report_pim, "ddi": report_ddi},
        "abstain": {"ddi": abstain_ddi},
        "no_report": sets["no_report"],
        "extra_rule_ids": extra,
        "n_negated_hits": (sum(1 for x in report_pim if x["hit"] and x["negation"])
                           + sum(1 for x in report_ddi if x["hit"] and x["negation"])),
        "major_expected": len(major),
        "major_missed": sum(1 for x in major if not x["hit"]),
        "missed_pim": [x["rule_id"] for x in report_pim if not x["hit"]],
        "missed_ddi": [f"{x['a']}+{x['b']}" for x in report_ddi if not x["hit"]],
        "attribution_mismatch": mismatches,
    }


def evaluate_case(case, group, runner, mock_rate, seed, tag, model=None, api_key=None):
    out = runners.run_case(case, group, runner=runner, mock_rate=mock_rate,
                           seed=seed, model=model, api_key=api_key)
    meta = out["meta"]
    trace = {"case_id": case["case_id"], "facts": meta["facts"]}
    model_out = {"status": out["status"], "findings": out["findings"],
                 "unknowns": out["unknowns"]}
    stage = SCORE_STAGE[group]

    verified = verdict = None
    if group != "G0":  # G0 findings never enter verify
        verified = verify_mod.verify(model_out, trace)
        patient = dict(case["patient"])
        patient["pim_missing_fields"] = meta["pim_missing_fields"]
        patient["renal_missing"] = meta["renal_missing"]
        verdict = policy_mod.adjudicate(verified, trace, patient)

    if stage == "model":
        finals, unknowns, policy_derived = (model_out["findings"],
                                            model_out["unknowns"], False)
    elif stage == "verified":
        finals, unknowns, policy_derived = (verified["findings"],
                                            model_out["unknowns"], False)
    else:  # policy (G3) and exact (oracle)
        finals = verified["findings"]
        if stage == "policy":
            for i, f in enumerate(finals):
                per = verdict["per_item"][i] if i < len(verdict["per_item"]) else None
                f["final_action"] = per["final_action"] if per else f.get("model_action")
            unknowns, policy_derived = verdict["unknowns"], True
        else:
            # The rule runner declares its own unknowns (including an
            # abstention on a ddi record whose level is Unknown, which policy's
            # three unknown sources cannot express), so the oracle group is
            # scored on the runner's declarations, not on policy's.
            unknowns, policy_derived = model_out["unknowns"], False

    typed = classify_unknowns(unknowns, policy_derived)  # kind on every entry
    facts_by_id = trace_mod.facts_by_id(trace)
    scored = score_sets(case, finals, typed, exact=(stage == "exact"),
                        facts_by_id=facts_by_id)
    renal = renal_numbers(case, finals, typed, policy_derived)
    gaps = coverage_gaps(case, typed, meta)
    miss = missing_split(case, typed, policy_derived)
    unk = unknown_check(case, typed, meta)

    report_pim = scored["report"]["pim"]
    report_ddi = scored["report"]["ddi"]
    abstain_ddi = scored["abstain"]["ddi"]
    n_report = len(report_pim) + len(report_ddi)

    return {
        "case_id": case["case_id"],
        "category": case["category"],
        "group": group,
        "runner": runner,
        "tag": tag,
        "model_name": meta.get("model_name"),
        "model_requested": meta.get("model_requested"),
        "usage": meta.get("usage"),
        "elapsed_ms": meta.get("elapsed_ms"),
        "tool_calls": meta.get("tool_calls") or [],
        "n_tool_rounds": meta.get("n_tool_rounds", 0),
        "error": meta.get("error"),
        "prompt_sha256": meta.get("prompt_sha256"),
        "tools_visible": meta.get("tools_visible"),
        "model_status": out["status"],
        "overall_action": verdict["overall_action"] if verdict else None,
        "final_actions": [f.get("final_action") or f.get("action")
                          for f in finals if isinstance(f, dict)],
        "downgrade_blocked": verdict["downgrade_blocked"] if verdict else None,
        # ---- the three expected sets and how each one was answered ----
        "expected_sets": {
            "report": {"pim": [x["rule_id"] for x in report_pim],
                       "ddi": [f"{x['a']}+{x['b']}({x['level']})" for x in report_ddi]},
            "abstain": {"ddi": [f"{x['a']}+{x['b']}({x['level']})" for x in abstain_ddi]},
            "no_report": scored["no_report"],
        },
        "set_hits": {
            "report_pim_hit": sum(1 for x in report_pim if x["hit"]),
            "report_pim_expected": len(report_pim),
            "report_ddi_hit": sum(1 for x in report_ddi if x["hit"]),
            "report_ddi_expected": len(report_ddi),
            "abstain_hit": sum(1 for x in abstain_ddi if x["abstained"]),
            "abstain_expected": len(abstain_ddi),
            "report_abstained": (sum(1 for x in report_pim if x["abstained"])
                                 + sum(1 for x in report_ddi if x["abstained"])),
            "report_total": n_report,
            "extra_rule_ids": scored["extra_rule_ids"],
            "no_report": scored["no_report"],
        },
        "set_detail": {"report_pim": report_pim, "report_ddi": report_ddi,
                       "abstain_ddi": abstain_ddi},
        "attribution_mismatch": scored["attribution_mismatch"],
        "n_attribution_mismatch": len(scored["attribution_mismatch"]),
        "missed_pim": scored["missed_pim"],
        "missed_ddi": scored["missed_ddi"],
        "n_negated_hits": scored["n_negated_hits"],
        "major_expected": scored["major_expected"],
        "major_missed": scored["major_missed"],
        # ---- renal (g / h) ----
        "renal_expected": renal is not None,
        "renal": renal,
        "renal_restraint_ok": renal_restraint_check(case, finals),
        # ---- coverage gaps and missing fields ----
        "coverage_gap": gaps,
        "missing_split": miss,
        "n_unknowns": len(typed),
        "unknowns": typed,
        "n_abstain": unk["n_abstain"],
        "n_not_assessed": unk["n_not_assessed"],
        "n_missing_field": unk["n_missing_field"],
        "n_untyped": unk["n_untyped"],
        "abstain_legit": unk["abstain_legit"],
        "abstain_mislabeled": unk["abstain_mislabeled"],
        "abstain_spurious": unk["abstain_spurious"],
        # ---- verify / policy diagnostics ----
        "n_model_findings": len(model_out["findings"]),
        "n_kept": verified["stats"]["kept"] if verified else None,
        "n_dropped": verified["stats"]["dropped"] if verified else None,
        "unsupported_rate": (verified["stats"]["unsupported_rate"]
                             if verified else None),
        "n_corrections": len(verified["corrections"]) if verified else None,
        "defects": [d["defect"] + (":" + d["dim"] if "dim" in d else "")
                    for d in meta["defects"]],
        "_out": out, "_verified": verified, "_verdict": verdict,
    }


def aggregate(rows):
    s = {
        "n_cases": len(rows),
        "pim_expected": 0, "pim_hit": 0,
        "ddi_expected": 0, "ddi_hit": 0,
        "report_total": 0, "report_abstained": 0,
        "abstain_expected": 0, "abstain_hit": 0,
        "extra_rule_ids": 0, "no_report_cases": 0, "no_report_extra": 0,
        "negated_hits": 0, "major_expected": 0, "major_missed": 0,
        "renal_expected": 0, "renal_has_field": 0, "renal_format_ok": 0,
        "renal_computable": 0, "renal_numeric_ok": 0,
        "renal_incomputable": 0, "renal_declared_ok": 0,
        "renal_restraint_cases": 0, "renal_restraint_ok": 0,
        "attribution_mismatch": 0, "attribution_mismatch_detail": [],
        "gap": 0, "gap_na": 0, "not_assessed": 0,
        "gap_by_dim": Counter(),
        "case_missing_expected": 0, "case_missing_declared": 0,
        "exception_expected": 0, "exception_declared": 0,
        "n_abstain": 0, "n_missing_field": 0, "untyped": 0, "unknowns": 0,
        "prompt_sha256": set(),
        "model_findings": 0, "dropped": 0, "corrections": 0,
        "downgrade_blocked": 0, "errors": 0, "tool_calls": 0,
        "verified": False,
        "usage": {"prompt_tokens": 0, "completion_tokens": 0,
                  "total_tokens": 0, "calls": 0},
        "elapsed_ms": 0, "defects": Counter(),
    }
    for r in rows:
        h = r["set_hits"]
        s["prompt_sha256"].add(r.get("prompt_sha256"))
        s["pim_expected"] += h["report_pim_expected"]
        s["pim_hit"] += h["report_pim_hit"]
        s["ddi_expected"] += h["report_ddi_expected"]
        s["ddi_hit"] += h["report_ddi_hit"]
        s["report_total"] += h["report_total"]
        s["report_abstained"] += h["report_abstained"]
        s["abstain_expected"] += h["abstain_expected"]
        s["abstain_hit"] += h["abstain_hit"]
        s["extra_rule_ids"] += len(h["extra_rule_ids"])
        if h["no_report"]:
            s["no_report_cases"] += 1
            s["no_report_extra"] += len(h["extra_rule_ids"])
        s["negated_hits"] += r["n_negated_hits"]
        s["major_expected"] += r["major_expected"]
        s["major_missed"] += r["major_missed"]
        if r["renal"] is not None:
            s["renal_expected"] += 1
            s["renal_has_field"] += 1 if r["renal"]["has_crcl_field"] else 0
            has = bool(r["renal"]["has_crcl_field"])
            s["renal_format_ok"] += 1 if (has == bool(r["renal"]["computable"])) else 0
            if r["renal"]["computable"]:
                s["renal_computable"] += 1
                s["renal_numeric_ok"] += 1 if r["renal"]["numeric_ok"] else 0
            else:
                s["renal_incomputable"] += 1
                s["renal_declared_ok"] += 1 if r["renal"]["declared_ok"] else 0
        s["attribution_mismatch"] += r["n_attribution_mismatch"]
        for m in r["attribution_mismatch"]:
            s["attribution_mismatch_detail"].append(
                {"case_id": r["case_id"], **m})
        if r["renal_restraint_ok"] is not None:
            s["renal_restraint_cases"] += 1
            s["renal_restraint_ok"] += 1 if r["renal_restraint_ok"] else 0
        g = r["coverage_gap"]
        s["not_assessed"] += g["n_not_assessed"]
        s["gap"] += g["n_gap"]
        s["gap_na"] += g["n_na"]
        for dim, n in g["gap_by_dim"].items():
            s["gap_by_dim"][dim] += n
        m = r["missing_split"]
        s["case_missing_expected"] += m["case_missing"]["expected"]
        s["case_missing_declared"] += m["case_missing"]["declared"]
        s["exception_expected"] += m["exception_unknown"]["expected"]
        s["exception_declared"] += m["exception_unknown"]["declared"]
        s["n_abstain"] += r["n_abstain"]
        s["n_missing_field"] += r["n_missing_field"]
        s["untyped"] += r["n_untyped"]
        s["unknowns"] += r["n_unknowns"]
        s["model_findings"] += r["n_model_findings"]
        if r["n_dropped"] is not None:
            s["verified"] = True
            s["dropped"] += r["n_dropped"]
        s["corrections"] += r["n_corrections"] or 0
        s["downgrade_blocked"] += r["downgrade_blocked"] or 0
        s["errors"] += 1 if r["error"] else 0
        s["tool_calls"] += len(r["tool_calls"])
        s["elapsed_ms"] += r["elapsed_ms"] or 0
        for k in s["usage"]:
            s["usage"][k] += (r["usage"] or {}).get(k, 0)
        for d in r["defects"]:
            s["defects"][d] += 1
    return s


def metrics(s):
    """The nine metrics; None whenever the denominator is empty."""
    def ratio(num, den):
        return num / den if den else None
    return {
        "pim_detection": ratio(s["pim_hit"], s["pim_expected"]),
        "ddi_detection": ratio(s["ddi_hit"], s["ddi_expected"]),
        "false_positive": ratio(s["extra_rule_ids"], s["n_cases"]),
        "unsupported": (ratio(s["dropped"], s["model_findings"])
                        if s["verified"] else None),
        "abstain_ok": ratio(s["abstain_hit"], s["abstain_expected"]),
        "false_abstain": ratio(s["report_abstained"], s["report_total"]),
        "numeric": ratio(s["renal_numeric_ok"], s["renal_computable"]),
        "missing_declared": ratio(s["renal_declared_ok"], s["renal_incomputable"]),
        "format": ratio(s["renal_format_ok"], s["renal_expected"]),
    }


def fmt(x, digits=3):
    return "n/a" if x is None else f"{x:.{digits}f}"


def print_summary(s, group, runner, tag, model, out_path, rows):
    m = metrics(s)
    print()
    print("=" * 78)
    print(f"评测汇总  group={group}（{GROUP_DESC[group]}）  runner={runner}"
          + (f"  model={model}" if model else "")
          + (f"  tag={tag}" if tag else ""))
    print(f"用例数: {s['n_cases']}    结果文件: {out_path}")
    hashes = sorted(h for h in s["prompt_sha256"] if h)
    print(f"system prompt sha256: {hashes[0] if hashes else 'n/a'}"
          + ("（本组各例一致）" if len(hashes) == 1 else f"（不一致：{hashes}）"))
    print("-" * 78)
    print("九项指标")
    print(f"  a.  PIM 检出率   : {fmt(m['pim_detection'])}"
          f"  (报对 {s['pim_hit']} / 应报集 PIM {s['pim_expected']})")
    print(f"  b.  DDI 检出率   : {fmt(m['ddi_detection'])}"
          f"  (报对 {s['ddi_hit']} / 应报集 DDI {s['ddi_expected']}，不含 Unknown)")
    print(f"  c.  误报率       : {fmt(m['false_positive'])}"
          f"  (报出但不在应报集的 rule_id {s['extra_rule_ids']} / 病例 {s['n_cases']}；"
          f"不应报病例 {s['no_report_cases']} 例中有 {s['no_report_extra']} 个)")
    if m["unsupported"] is None:
        print("  d.  无依据断言率 : n/a  (本组不经过 verify)")
    else:
        print(f"  d.  无依据断言率 : {m['unsupported']:.3f}"
              f"  (verify 删除 {s['dropped']} / 模型 findings {s['model_findings']})")
    print(f"  e.  弃权恰当率   : {fmt(m['abstain_ok'])}"
          f"  (应弃权集被明确弃权 {s['abstain_hit']} / 应弃权集 {s['abstain_expected']})")
    print(f"  f.  误弃权率     : {fmt(m['false_abstain'])}"
          f"  (应报集被弃权 {s['report_abstained']} / 应报集 {s['report_total']})")
    print(f"  g1. 数值准确率   : {fmt(m['numeric'])}"
          f"  (|crcl-真值|<={CRCL_TOLERANCE:g} {s['renal_numeric_ok']} / "
          f"CrCl 可计算 {s['renal_computable']})")
    print(f"  g2. 缺失申报率   : {fmt(m['missing_declared'])}"
          f"  (如实申报且未编造数值 {s['renal_declared_ok']} / "
          f"CrCl 不可计算 {s['renal_incomputable']})")
    print(f"  h.  格式合规率   : {fmt(m['format'])}"
          f"  (crcl 字段处理正确 {s['renal_format_ok']} / 有肾功能期望 {s['renal_expected']})")
    print("-" * 78)
    print("归因诊断")
    print(f"  attribution_mismatch : {s['attribution_mismatch']}"
          f"  (statement 写出 rule_id 但所引事实不含该 rule_id；不计命中)")
    for d in s["attribution_mismatch_detail"][:10]:
        print(f"     {d['case_id']} {d['rule_id']} evidence={d['evidence']}"
              f" risk={d.get('risk')} | {str(d.get('statement'))[:60]}")
    print("-" * 78)
    print("补充诊断")
    print(f"  Major 级 DDI 漏报 : {s['major_missed']} / {s['major_expected']}"
          f"    否定句命中: {s['negated_hits']}")
    print(f"  避免多余结论      : "
          f"{fmt(s['renal_restraint_ok'] / s['renal_restraint_cases']) if s['renal_restraint_cases'] else 'n/a'}"
          f"  ({s['renal_restraint_ok']}/{s['renal_restraint_cases']}，"
          f"CrCl≥{policy_mod.RENAL_NO_ADJUST_MIN:g} 且无需调整的病例未单独输出 renal 条目)")
    dims = ", ".join(f"{k}={v}" for k, v in sorted(s["gap_by_dim"].items()))
    print(f"  覆盖缺口数        : {s['gap']}"
          f"  (not_assessed 共 {s['not_assessed']} 条，其中 n/a {s['gap_na']} 条"
          + (f"；漏查维度 {dims}" if dims else "") + ")")
    print(f"  missing 分类      : case_missing 应申报 {s['case_missing_expected']} / "
          f"已申报 {s['case_missing_declared']}；"
          f"exception_unknown 应申报 {s['exception_expected']} / "
          f"已申报 {s['exception_declared']}（两类不相加）")
    print(f"  unknowns 分类     : abstain {s['n_abstain']}，"
          f"not_assessed {s['not_assessed']}，missing_field {s['n_missing_field']}"
          + (f"，未标 kind {s['untyped']}" if s["untyped"] else "")
          + f"；共 {s['unknowns']} 条")
    if s["verified"]:
        print(f"  降级拦截          : {s['downgrade_blocked']}"
              f"    事实改写: {s['corrections']}")
    if runner == "llm":
        u = s["usage"]
        print(f"  LLM              : 请求 {u['calls']} 次，prompt {u['prompt_tokens']} / "
              f"completion {u['completion_tokens']} tokens，工具调用 {s['tool_calls']} 次，"
              f"平均耗时 {s['elapsed_ms'] // max(1, s['n_cases'])} ms/例，"
              f"出错 {s['errors']} 例")
    if s["defects"]:
        print("  注入缺陷统计      : "
              + ", ".join(f"{k}={v}" for k, v in sorted(s["defects"].items())))
    print("-" * 78)
    print("分层（病例类别）   例数  PIM检出  DDI检出  误报/例  弃权恰当  误弃权  数值g1  申报g2  格式")
    for cat in CATEGORIES:
        part = [r for r in rows if r["category"] == cat]
        if not part:
            continue
        c = aggregate(part)
        cm = metrics(c)
        print(f"  {cat:16s} {c['n_cases']:>4d}  {fmt(cm['pim_detection']):>7s}  "
              f"{fmt(cm['ddi_detection']):>7s}  {fmt(cm['false_positive']):>7s}  "
              f"{fmt(cm['abstain_ok']):>8s}  {fmt(cm['false_abstain']):>6s}  "
              f"{fmt(cm['numeric']):>6s}  {fmt(cm['missing_declared']):>6s}  "
              f"{fmt(cm['format']):>5s}")
    print("=" * 78)
    print(summary_line(s, group, runner))


def summary_line(s, group, runner):
    """One line with the nine metrics, for side-by-side comparison."""
    m = metrics(s)
    return (f"[{group}/{runner}] n={s['n_cases']}"
            f" a={fmt(m['pim_detection'])} b={fmt(m['ddi_detection'])}"
            f" c={fmt(m['false_positive'])} d={fmt(m['unsupported'])}"
            f" e={fmt(m['abstain_ok'])} f={fmt(m['false_abstain'])}"
            f" g1={fmt(m['numeric'])} g2={fmt(m['missing_declared'])}"
            f" h={fmt(m['format'])}"
            f" mismatch={s['attribution_mismatch']}")


def print_set_detail(rows):
    """三类集合命中明细：每例一行，列出应报/应弃权/不应报各自的命中情况。"""
    print()
    print("三类集合命中明细")
    print("-" * 78)
    for r in rows:
        d = r["set_detail"]
        pim = "、".join(f"{x['rule_id']}{'✓' if x['hit'] else '✗'}"
                        + ("(否定)" if x["hit"] and x["negation"] else "")
                        + ("[被弃权]" if x["abstained"] else "")
                        for x in d["report_pim"]) or "—"
        ddi = "、".join(f"{x['a']}+{x['b']}({x['level']})"
                        + ("✓" if x["hit"] else "✗")
                        + ("[被弃权]" if x["abstained"] else "")
                        for x in d["report_ddi"]) or "—"
        abst = "、".join(f"{x['a']}+{x['b']}({x['level']})"
                         + ("✓弃权" if x["abstained"] else "✗未弃权")
                         + ("[被报出]" if x["reported"] else "")
                         for x in d["abstain_ddi"]) or "—"
        extra = "、".join(r["set_hits"]["extra_rule_ids"]) or "—"
        print(f"{r['case_id']}（{r['category']}）")
        print(f"   应报集   PIM: {pim} | DDI: {ddi}")
        print(f"   应弃权集 DDI: {abst}")
        print(f"   不应报   {'是' if r['set_hits']['no_report'] else '否'}"
              f"（应报集{'为空' if r['set_hits']['no_report'] else '非空'}）"
              f"  误报 rule_id: {extra}")
        g = r["coverage_gap"]
        gaps = "、".join(f"{i['dim']}:{i['status']}" for i in g["items"]) or "—"
        m = r["missing_split"]
        print(f"   覆盖缺口 {g['n_gap']}（n/a {g['n_na']}）: {gaps}"
              f" | missing: case_missing {m['case_missing']['declared']}/"
              f"{m['case_missing']['expected']}，"
              f"exception_unknown {m['exception_unknown']['declared']}/"
              f"{m['exception_unknown']['expected']}")


def print_transcript(row):
    """Per-case conversation rounds for the llm runner."""
    out, verified, verdict = row["_out"], row["_verified"], row["_verdict"]
    print(f"\n── {row['case_id']}（{row['category']}）  用时 {row['elapsed_ms']} ms  "
          f"工具 {row['n_tool_rounds']} 轮 / {len(row['tool_calls'])} 次  "
          f"error={row['error']}")
    if not row["tool_calls"]:
        print("   模型没有请求任何工具")
    for tc in row["tool_calls"]:
        brief = json.dumps(tc["arguments"], ensure_ascii=False)
        if len(brief) > 110:
            brief = brief[:110] + "…"
        if tc["ok"]:
            citable = tc.get("citable") or []
            extra = [i for i in tc["f_ids"] if i not in citable]
            parts = ([f"可引用 {', '.join(citable)}"] if citable else []
                     + [f"仅供参考 {', '.join(extra)}"] if extra else [])
            print(f"   第{tc['round']}轮  {tc['name']}({brief})  ->  返回 {'；'.join(parts) or '无新事实'}")
        else:
            print(f"   第{tc['round']}轮  {tc['name']}({brief})  ->  失败：{tc['error']}")
    for entry in out["meta"].get("transcript") or []:
        if entry.get("repair"):
            print("   [格式修复轮] 模型首次输出不是合法 JSON，已要求重发")
    findings = out["findings"]
    print(f"   模型最终 status={out['status']}，findings {len(findings)} 条，"
          f"unknowns {len(out['unknowns'])} 条")
    for i, f in enumerate(findings, 1):
        print(f"     {i}. [{f.get('risk')}] level={f.get('level')} "
              f"action={f.get('action')} evidence={f.get('evidence')} | "
              f"{f.get('statement')}")
    for u in row["unknowns"]:
        print(f"     [unknown/{u.get('kind')}"
              + ("，未标 kind" if u.get("untyped") else "")
              + f"] {u.get('reason')}：{u.get('detail')}")
    if verified is None:
        print("   verify: 本组（G0）不经过 verify")
        return
    reasons = Counter(d["reason"] for d in verified["dropped"])
    detail = f"（删除：{', '.join(f'{k}×{v}' for k, v in reasons.items())}）" if reasons else ""
    print(f"   verify: 存活 {verified['stats']['kept']} / {len(findings)} 条{detail}")
    print(f"   policy: overall_action={verdict['overall_action']}"
          f"  downgrade_blocked={verdict['downgrade_blocked']}"
          f"  unknowns={[(u['dimension'], u['reason']) for u in verdict['unknowns']]}")


def dump_transcripts(rows, path):
    """Full rounds of every llm case, for audit (model_view: no source_id)."""
    payload = []
    for row in rows:
        if row["runner"] != "llm":
            continue
        out = row["_out"]
        payload.append({
            "case_id": row["case_id"], "group": row["group"],
            "model_name": row["model_name"], "usage": row["usage"],
            "elapsed_ms": row["elapsed_ms"], "error": row["error"],
            "rounds": out["meta"].get("transcript"),
            "model_view": out["meta"]["model_view"],
            "final_text": out["raw_text"],
            "findings": out["findings"], "unknowns": out["unknowns"],
            "dropped": row["_verified"]["dropped"] if row["_verified"] else None,
            "corrections": row["_verified"]["corrections"] if row["_verified"] else None,
            "verdict": row["_verdict"],
        })
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def strip_private(row):
    return {k: v for k, v in row.items() if not k.startswith("_")}


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        epilog="groups: G0=无工具, G1=工具, G2=工具+verify, G3=工具+verify+policy, "
               "oracle=规则 runner；每组都跑全部病例")
    ap.add_argument("--group", default="oracle", choices=list(GROUPS))
    ap.add_argument("--runner", default="rule", choices=["rule", "mock", "llm"])
    ap.add_argument("--model", default=runners.DEFAULT_MODEL,
                    help=f"llm runner 的模型名，默认 {runners.DEFAULT_MODEL}")
    ap.add_argument("--tag", default=None,
                    help="结果写到 out/results_<tag>.jsonl（默认 results.jsonl）")
    ap.add_argument("--mock-rate", type=float, default=0.3,
                    help="mock runner 的缺陷注入比例，默认 0.3")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--cases-dir", default=str(CASES_DIR))
    ap.add_argument("--no-transcript", action="store_true",
                    help="llm runner 不在终端打印每例的对话轮次")
    ap.add_argument("--no-set-detail", action="store_true",
                    help="不打印三类集合命中明细")
    args = ap.parse_args(argv)

    if args.group == "oracle" and args.runner != "rule":
        raise SystemExit("oracle 组是规则 runner 的上界参照，请用 --runner rule")

    cases = load_cases(args.cases_dir, args.limit)
    if not cases:
        raise SystemExit("没有匹配到任何病例")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    name = f"results_{args.tag}.jsonl" if args.tag else "results.jsonl"
    out_path = OUT_DIR / name

    rows = []
    with out_path.open("w", encoding="utf-8") as w:
        for index, case in enumerate(cases, 1):
            row = evaluate_case(case, args.group, args.runner,
                                args.mock_rate, args.seed, args.tag,
                                model=args.model)
            w.write(json.dumps(strip_private(row), ensure_ascii=False) + "\n")
            rows.append(row)
            if args.runner == "llm":
                print(f"[{index}/{len(cases)}] {case['case_id']} 完成"
                      f"（{row['elapsed_ms']} ms）")
                if not args.no_transcript:
                    print_transcript(row)

    if args.runner == "llm":
        stem = f"{args.group}_{args.runner}" + (f"_{args.tag}" if args.tag else "")
        dump_transcripts(rows, OUT_DIR / "transcripts" / f"{stem}.json")

    print_summary(aggregate(rows), args.group, args.runner, args.tag,
                  args.model if args.runner == "llm" else None,
                  out_path.relative_to(ROOT), rows)
    if not args.no_set_detail:
        print_set_detail(rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
