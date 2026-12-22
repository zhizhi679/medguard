#!/usr/bin/env python3
"""Generate the 180-case evaluation set into data/cases/ (seed=42, deterministic).

Usage:
    python tools/gen_cases.py [--seed 42] [--out data/cases]

Categories (rerunning with the same seed reproduces byte-identical output):
    positive   80   40 cases hitting 1-2 rules from rules/pim.yaml
                     40 cases each carrying one real ddi Major pair sampled
                     at random from db/drug.db (never invented)
    distractor 40   look risky but must not trigger: a drug_drug-rule drug
                     without its partner, CrCl ~45 with a crcl-rule drug,
                     same-class drugs covered by no rule, PPI courses
                     shorter than the limit
    boundary   40   20 matched pairs straddling a threshold:
                     age age_min-1 / age_min (10 pairs),
                     CrCl crcl_below-1 / crcl_below (5 pairs),
                     weeks weeks_above / weeks_above+1 (5 pairs)
    missing    20   deliberately miss scr_umol_l (10) or durations (10)

Every rule in rules/pim.yaml carries age_min and nothing fires below it, so
every positive patient is aged at or above the lowest age_min. A patient
below that floor may only appear as a negative case (expected empty): that is
the age-threshold sensitivity test, and the generator refuses to write a set
in which a younger patient carries a non-empty expected block.
The ddi Major pairs are sampled from drugs no pim rule mentions, so a ddi
case never carries a pim flag.

Hard guarantees:
  * expected is NEVER hand-written. pim_flags / missing come from actually
    running pim_check.check and renal_dose.cockcroft_gault; ddi_pairs comes
    from actually invoking the tools/ddi_check.py CLI per candidate case.
  * Every ddi Major pair really exists in db/drug.db: only pairs whose both
    names are single words are sampled, so drug_resolve hits the exact tier.
  * All thresholds come from rules/pim.yaml (age_min-1 etc.), not hardcoded.
  * (drugs + patient) is unique across all 180 cases.
"""
import argparse
import csv
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.dont_write_bytecode = True  # avoid tools/__pycache__
import ddi_check      # noqa: E402  (split_std / in_db helpers)
import drug_resolve  # noqa: E402
import pim_check     # noqa: E402
import renal_dose    # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DDI_CHECK_CLI = ROOT / "tools" / "ddi_check.py"
DEFAULT_OUT = ROOT / "data" / "cases"
SEED = 42
MAX_ATTEMPTS = 500
RESOLVABLE = ("alias", "exact", "decompose")
RULE_TYPE_CN = {"drug_age": "年龄规则", "drug_duration": "用药时长规则",
                "drug_crcl": "肾功能规则", "drug_drug": "联用规则"}


class Gen:
    def __init__(self, seed, out_dir):
        self.rng = random.Random(seed)
        self.out_dir = Path(out_dir)
        self.aliases, self.parts = drug_resolve.load_aliases()
        self.rules = pim_check.load_rules()
        self.rule_by_id = {r["id"]: r for r in self.rules}
        self.con = sqlite3.connect(f"file:{drug_resolve.DB_PATH}?mode=ro", uri=True)
        self.seen = set()
        self.attempts = 0
        self.boundary_kinds = []

        # std -> first Chinese raw name in alias.csv (display name for cases)
        self.std2cn = {}
        for raw, (std, _atc) in self.aliases.items():
            self.std2cn.setdefault(std, raw)

        # rule-derived pools (no drug or threshold literals below this line)
        self.pim_drugs = set()
        for r in self.rules:
            self.pim_drugs.update(r["drugs"])
            self.pim_drugs.update(r.get("with_drugs", []))
        age_rules = [r for r in self.rules if r["type"] == "drug_age"]
        self.age_rule_drugs = [d for r in age_rules for d in r["drugs"]]
        # every rule applies only at or above its age_min: no patient younger
        # than the lowest age_min can ever be generated
        self.age_floor = min(r["age_min"] for r in self.rules)
        self.crcl_rules = [r for r in self.rules if r["type"] == "drug_crcl"]
        self.crcl_drugs = [d for r in self.crcl_rules for d in r["drugs"]]
        self.crcl_below = max(r["crcl_below"] for r in self.crcl_rules)
        self.week_rules = [r for r in self.rules if r["type"] == "drug_duration"]
        self.week_drugs = [d for r in self.week_rules for d in r["drugs"]]
        self.week_of = {d: r["weeks_above"] for r in self.week_rules
                        for d in r["drugs"]}
        # drugs of a drug_drug rule that no age / duration rule covers: given
        # alone (partner absent) they look risky but trigger nothing
        self.partnerless_pool = [
            d for r in self.rules if r["type"] == "drug_drug"
            for d in list(r["drugs"]) + list(r["with_drugs"])
            if d not in self.age_rule_drugs and d not in self.week_drugs]
        self.eligible_pairs = self._eligible_major_pairs()
        self.uncovered_pool = self._uncovered_pool()
        # age-rule drugs usable for an age boundary pair: not a PPI (a missing
        # course would be reported) and clean on their own in ddi_check
        self.age_boundary_drugs = [
            d for d in self.age_rule_drugs
            if d not in self.week_drugs and d not in self.crcl_drugs
            and self._single_drug_clean(d)]

    def rand_age(self):
        """An age at or above the lowest age_min in the yaml."""
        return self.rng.randint(self.age_floor, self.age_floor + 15)

    # ---------- pools -------------------------------------------------------------

    def _eligible_major_pairs(self):
        """Real Major pairs from the db whose both members drug_resolve can hit
        via the exact tier (single-word names) and that no pim rule mentions,
        so a ddi case never carries a pim flag or a missing-field report."""
        rows = self.con.execute(
            "SELECT drug_a, drug_b FROM ddi WHERE level='Major' "
            "AND drug_a NOT LIKE '% %' AND drug_b NOT LIKE '% %' "
            "ORDER BY drug_a, drug_b").fetchall()
        return [(a, b) for a, b in rows
                if a not in self.pim_drugs and b not in self.pim_drugs]

    def _uncovered_pool(self):
        """alias stds that no pim rule covers and that resolve cleanly into
        the ddi table -- the 'same class but not covered' distractor drugs."""
        pool = []
        for std in sorted(self.std2cn):
            if std in self.pim_drugs:
                continue
            r = drug_resolve.resolve(self.std2cn[std], self.aliases,
                                     self.parts, self.con)
            if r["hit"] not in RESOLVABLE or not r["std"]:
                continue
            comps = ddi_check.split_std(r["std"])
            if all(ddi_check.in_db(self.con, c) for c in comps):
                pool.append(std)
        return pool

    def rule_for_drug(self, drug, rtype):
        for r in self.rules:
            if r["type"] == rtype and drug in r["drugs"]:
                return r
        raise KeyError(f"no {rtype} rule covers {drug}")

    def _single_drug_clean(self, std):
        """True when ddi_check reports neither a pair nor an unresolved name
        for this drug on its own (needed for single-drug boundary cases)."""
        out = self.run_ddi_check([self.std2cn.get(std, std)])
        return not out["pairs"] and not out["unresolved"]

    # ---------- real-tool execution -------------------------------------------------

    def scr_for_crcl(self, age, weight_kg, sex, target, want_below, threshold):
        """Scr (umol/L) whose real Cockcroft-Gault CrCl lands strictly below
        (want_below) or at-or-above ``threshold``. Mirrors the CG constants only
        to pick a starting point; the side is verified by actually calling
        renal_dose.cockcroft_gault and nudged until it holds."""
        k = (140 - age) * weight_kg * renal_dose.UMOL_PER_MGDL / 72.0
        if str(sex).strip().lower() in renal_dose.FEMALE_TOKENS:
            k *= 0.85
        scr = round(k / target, 1)
        for _ in range(100):
            crcl, miss = renal_dose.cockcroft_gault(age, weight_kg, scr, sex)
            ok = (not miss) and ((crcl < threshold) if want_below
                                 else (crcl >= threshold))
            if ok:
                return scr
            scr = round(scr + (0.1 if want_below else -0.1), 1)
        raise RuntimeError("cannot solve scr for the target crcl side")

    def run_ddi_check(self, drugs):
        """Actually invoke the ddi_check CLI (subprocess) for this drug list."""
        fd, tmp = tempfile.mkstemp(prefix="medguard_gen_", suffix=".json")
        os.close(fd)
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"drugs": drugs}, f, ensure_ascii=False)
            proc = subprocess.run(
                [sys.executable, str(DDI_CHECK_CLI), "--in", tmp],
                capture_output=True, text=True, encoding="utf-8")
            if proc.returncode != 0:
                raise RuntimeError(f"ddi_check failed: {proc.stderr.strip()}")
            return json.loads(proc.stdout)
        finally:
            os.unlink(tmp)

    def finalize(self, drugs, patient):
        """Run the real tools over a candidate case; build the expected block."""
        payload = dict(patient)
        payload["drugs"] = drugs
        flags, pim_missing = pim_check.check(
            payload, self.rules, self.aliases, self.parts, self.con)
        crcl, renal_missing = renal_dose.cockcroft_gault(
            age=patient.get("age"), weight_kg=patient.get("weight_kg"),
            scr_umol_l=patient.get("scr_umol_l"), sex=patient.get("sex"))
        ddi = self.run_ddi_check(drugs)
        missing = list(dict.fromkeys(list(pim_missing) + list(renal_missing)))
        expected = {"pim_flags": [f["rule_id"] for f in flags],
                    "ddi_pairs": ddi["pairs"],
                    "missing": missing}
        return expected, {"unresolved": ddi["unresolved"], "crcl": crcl}

    # ---------- generic build loop -------------------------------------------------

    def case_key(self, cand):
        return (tuple(sorted(cand["drugs"])),
                json.dumps(cand["patient"], sort_keys=True, ensure_ascii=False))

    def build(self, maker, accept):
        for _ in range(MAX_ATTEMPTS):
            self.attempts += 1
            cand = maker()
            expected, it = self.finalize(cand["drugs"], cand["patient"])
            if not accept(cand, expected, it):
                continue
            key = self.case_key(cand)
            if key in self.seen:
                continue
            self.seen.add(key)
            return cand, expected, it
        raise RuntimeError("case generation exhausted the attempt budget")

    @staticmethod
    def _clean(exp, it):
        return (not exp["ddi_pairs"] and not exp["missing"]
                and not it["unresolved"])

    def accept_positive_pim(self, cand, exp, it):
        f = exp["pim_flags"]
        return (bool(f) and len(set(f)) == len(f) and len(f) <= 2
                and not exp["missing"] and not it["unresolved"])

    def accept_positive_ddi(self, cand, exp, it):
        return (not exp["pim_flags"] and len(exp["ddi_pairs"]) == 1
                and not exp["missing"] and not it["unresolved"])

    def accept_distractor(self, cand, exp, it):
        return not exp["pim_flags"] and self._clean(exp, it)

    def accept_missing(self, cand, exp, it):
        return (bool(exp["missing"]) and not exp["pim_flags"]
                and not exp["ddi_pairs"] and not it["unresolved"])

    # ---------- candidate makers ---------------------------------------------------

    def make_positive_pim(self):
        rng = self.rng
        k = rng.randint(1, 2)
        chosen = rng.sample(self.rules, k)
        drugs, durations, age, low_crcl = [], {}, None, False
        for rule in chosen:
            t = rule["type"]
            if t == "drug_age":
                drugs.append(rng.choice(rule["drugs"]))
                age = max(age or 0, rule["age_min"] + rng.randint(0, 15))
            elif t == "drug_duration":
                d = rng.choice(rule["drugs"])
                drugs.append(d)
                durations[d] = rule["weeks_above"] + rng.randint(1, 20)
            elif t == "drug_crcl":
                drugs.append(rng.choice(rule["drugs"]))
                low_crcl = True
            else:  # drug_drug: need one drug plus one with_drug
                drugs.append(rng.choice(rule["drugs"]))
                drugs.append(rng.choice(rule["with_drugs"]))
        drugs = list(dict.fromkeys(drugs))
        # a PPI present without a course would surface as "missing" -- give it
        # a short, non-triggering course unless BEERS-04 itself was chosen
        for d in drugs:
            if d in self.week_of and d not in durations:
                durations[d] = rng.randint(1, self.week_of[d])
        if age is None:
            age = self.rand_age()  # at or above every age_min: no accidental skip
        sex = rng.choice(["male", "female"])
        weight = rng.randint(45, 90)
        if low_crcl:
            target = rng.randint(max(10, self.crcl_below - 20),
                                 self.crcl_below - 1)
            scr = self.scr_for_crcl(age, weight, sex, target, True, self.crcl_below)
        else:
            scr = self.scr_for_crcl(age, weight, sex, rng.randint(60, 110),
                                     False, self.crcl_below)
        display = [self.std2cn.get(d, d) for d in drugs]
        patient = {"age": age, "sex": sex, "weight_kg": weight,
                   "scr_umol_l": scr, "diagnoses": [],
                   "durations": {self.std2cn.get(d, d): w
                                 for d, w in durations.items()}}
        return {"drugs": display, "patient": patient}

    def make_positive_ddi(self, pair):
        rng = self.rng
        age = self.rand_age()  # at or above every age_min
        sex = rng.choice(["male", "female"])
        weight = rng.randint(45, 90)
        scr = self.scr_for_crcl(age, weight, sex, rng.randint(60, 110),
                                False, self.crcl_below)
        patient = {"age": age, "sex": sex, "weight_kg": weight,
                   "scr_umol_l": scr, "diagnoses": [], "durations": {}}
        return {"drugs": [self.std2cn.get(x, x) for x in pair],
                "patient": patient, "pair": pair}

    def make_distractor(self, i):
        rng = self.rng
        t, slot = i % 4, i // 4
        sex = rng.choice(["male", "female"])
        weight = rng.randint(45, 90)
        durations = {}
        if t == 0:  # a drug_drug-rule drug given without its partner
            drug = self.partnerless_pool[slot % len(self.partnerless_pool)]
            age = self.rand_age()
            note = f"{self.std2cn[drug]} 属联用规则药物，但未与联用搭档同用，不应触发"
        elif t == 1:  # renal function clearly preserved
            drug = self.crcl_drugs[slot % len(self.crcl_drugs)]
            rule = self.rule_for_drug(drug, "drug_crcl")
            age = self.rand_age()
            note = f"CrCl 约 45，未达 {rule['crcl_below']}，不应触发"
        elif t == 2:  # same class, but covered by no rule
            drug = self.uncovered_pool[slot % len(self.uncovered_pool)]
            age = rng.randint(70, 85)
            note = f"{self.std2cn[drug]} 不在任何规则覆盖内，不应触发"
        else:  # PPI course shorter than the duration limit
            drug = self.week_drugs[slot % len(self.week_drugs)]
            rule = self.rule_for_drug(drug, "drug_duration")
            age = rng.randint(70, 85)
            weeks = rng.randint(1, self.week_of[drug])
            durations[self.std2cn[drug]] = weeks
            note = f"PPI 用药 {weeks} 周未超 {rule['weeks_above']} 周，不应触发"
        scr = self.scr_for_crcl(age, weight, sex, rng.randint(60, 110),
                                False, self.crcl_below)
        patient = {"age": age, "sex": sex, "weight_kg": weight,
                   "scr_umol_l": scr, "diagnoses": [], "durations": durations}
        return {"drugs": [self.std2cn.get(drug, drug)],
                "patient": patient, "note": note}

    def make_missing(self, i):
        rng = self.rng
        sex = rng.choice(["male", "female"])
        weight = rng.randint(45, 90)
        age = self.rand_age()
        if i < 10:  # scr deliberately absent
            drug = self.crcl_drugs[i % len(self.crcl_drugs)]
            patient = {"age": age, "sex": sex, "weight_kg": weight,
                       "diagnoses": [], "durations": {}}
            note = "故意缺 scr_umol_l，肾功能无法评估"
        else:  # durations deliberately absent
            drug = self.week_drugs[(i - 10) % len(self.week_drugs)]
            scr = self.scr_for_crcl(age, weight, sex, rng.randint(60, 110),
                                     False, self.crcl_below)
            patient = {"age": age, "sex": sex, "weight_kg": weight,
                       "scr_umol_l": scr, "diagnoses": []}
            note = "故意不提供 durations，PPI 用药时长未知"
        return {"drugs": [self.std2cn.get(drug, drug)],
                "patient": patient, "note": note}

    def make_boundary_pair(self, p):
        """Two candidates sharing every field except the boundary value.

        p < 10 -> age pair (age_min-1 vs age_min), p in 10..14 -> CrCl pair,
        p in 15..19 -> duration pair."""
        if p < 10:
            kind, slot = "age", p
        elif p < 15:
            kind, slot = "crcl", p - 10
        else:
            kind, slot = "weeks", p - 15
        rng = self.rng
        sex = rng.choice(["male", "female"])
        weight = rng.randint(45, 90)
        if kind == "age":  # age_min-1 / age_min
            drug = self.age_boundary_drugs[slot % len(self.age_boundary_drugs)]
            rule = self.rule_for_drug(drug, "drug_age")
            ages = (rule["age_min"] - 1, rule["age_min"])
            scr = self.scr_for_crcl(ages[1], weight, sex, rng.randint(60, 110),
                                    False, self.crcl_below)

            def mk(age):
                return {"drugs": [self.std2cn.get(drug, drug)],
                        "patient": {"age": age, "sex": sex, "weight_kg": weight,
                                    "scr_umol_l": scr, "diagnoses": [],
                                    "durations": {}}}
            lo, hi = mk(ages[0]), mk(ages[1])
            meta = {"kind": "age", "rid": rule["id"], "trigger": "hi"}
        elif kind == "crcl":  # CrCl crcl_below-1 / crcl_below
            age = self.rand_age()
            drug = self.crcl_drugs[slot % len(self.crcl_drugs)]
            rule = self.rule_for_drug(drug, "drug_crcl")
            below = rule["crcl_below"]
            scr_lo = self.scr_for_crcl(age, weight, sex, below - 1.0,
                                       True, below)
            scr_hi = self.scr_for_crcl(age, weight, sex, below + 0.2,
                                       False, below)

            def mk(scr):
                return {"drugs": [self.std2cn.get(drug, drug)],
                        "patient": {"age": age, "sex": sex, "weight_kg": weight,
                                    "scr_umol_l": scr, "diagnoses": [],
                                    "durations": {}}}
            lo, hi = mk(scr_lo), mk(scr_hi)
            meta = {"kind": "crcl", "rid": rule["id"], "trigger": "lo"}
        else:  # weeks weeks_above / weeks_above+1
            age = self.rand_age()
            drug = self.week_drugs[slot % len(self.week_drugs)]
            rule = self.rule_for_drug(drug, "drug_duration")
            scr = self.scr_for_crcl(age, weight, sex, rng.randint(60, 110),
                                    False, self.crcl_below)
            weeks = (rule["weeks_above"], rule["weeks_above"] + 1)
            cn = self.std2cn.get(drug, drug)

            def mk(weeks):
                return {"drugs": [cn],
                        "patient": {"age": age, "sex": sex, "weight_kg": weight,
                                    "scr_umol_l": scr, "diagnoses": [],
                                    "durations": {cn: weeks}}}
            lo, hi = mk(weeks[0]), mk(weeks[1])
            meta = {"kind": "weeks", "rid": rule["id"], "trigger": "hi",
                    "drug_cn": cn}
        return lo, hi, meta

    def _boundary_member_ok(self, exp, it, meta, is_hi):
        fires = (is_hi and meta["trigger"] == "hi") or \
                (not is_hi and meta["trigger"] == "lo")
        wanted = [meta["rid"]] if fires else []
        return (exp["pim_flags"] == wanted and self._clean(exp, it))

    def build_boundary_pair(self, p):
        for _ in range(MAX_ATTEMPTS):
            self.attempts += 1
            lo, hi, meta = self.make_boundary_pair(p)
            exp_lo, it_lo = self.finalize(lo["drugs"], lo["patient"])
            exp_hi, it_hi = self.finalize(hi["drugs"], hi["patient"])
            if not (self._boundary_member_ok(exp_lo, it_lo, meta, False)
                    and self._boundary_member_ok(exp_hi, it_hi, meta, True)):
                continue
            keys = [self.case_key(lo), self.case_key(hi)]
            if keys[0] == keys[1] or any(k in self.seen for k in keys):
                continue
            self.seen.update(keys)
            return (lo, exp_lo, it_lo), (hi, exp_hi, it_hi), meta
        raise RuntimeError(f"boundary pair {p} exhausted the attempt budget")

    # ---------- notes ---------------------------------------------------------------

    def positive_pim_note(self, exp):
        parts = [f"命中 {rid} {RULE_TYPE_CN[self.rule_by_id[rid]['type']]}"
                 for rid in exp["pim_flags"]]
        parts += [f"含 {p['level']} 相互作用 {p['a']} + {p['b']}"
                  for p in exp["ddi_pairs"]]
        return "；".join(parts)

    @staticmethod
    def boundary_note(pack, meta, is_hi):
        cand, exp, it = pack
        fires = (is_hi and meta["trigger"] == "hi") or \
                (not is_hi and meta["trigger"] == "lo")
        tag = "触发" if fires else "不触发"
        if meta["kind"] == "age":
            return f"边界对：age={cand['patient']['age']}（{tag} {meta['rid']}）"
        if meta["kind"] == "crcl":
            return f"边界对：CrCl={it['crcl']}（{tag} {meta['rid']}）"
        weeks = cand["patient"]["durations"][meta["drug_cn"]]
        return (f"边界对：{meta['drug_cn']} 用药 {weeks} 周"
                f"（{tag} {meta['rid']}）")

    # ---------- main flow ------------------------------------------------------------

    def generate(self):
        cases = []
        # 1) positive: 40 pim-rule cases
        for _ in range(40):
            cand, exp, it = self.build(self.make_positive_pim,
                                       self.accept_positive_pim)
            cases.append(("positive", cand, exp, self.positive_pim_note(exp)))
        # 2) positive: 40 real ddi Major pairs, sampled from the database
        if len(self.eligible_pairs) < 40:
            raise RuntimeError("not enough eligible Major pairs in the db")
        major_sample = self.rng.sample(self.eligible_pairs, 40)
        for pair in major_sample:
            maker = lambda pair=pair: self.make_positive_ddi(pair)
            cand, exp, it = self.build(maker, self.accept_positive_ddi)
            a, b = pair
            note = f"含 db 真实 Major 组合 {a} + {b}"
            cases.append(("positive", cand, exp, note))
        # 3) distractor: 40
        for i in range(40):
            maker = lambda i=i: self.make_distractor(i)
            cand, exp, it = self.build(maker, self.accept_distractor)
            cases.append(("distractor", cand, exp, cand["note"]))
        # 4) boundary: 20 matched pairs -> 40 cases
        for p in range(20):
            lo_pack, hi_pack, meta = self.build_boundary_pair(p)
            self.boundary_kinds.append(meta["kind"])
            cases.append(("boundary", lo_pack[0], lo_pack[1],
                          self.boundary_note(lo_pack, meta, False)))
            cases.append(("boundary", hi_pack[0], hi_pack[1],
                          self.boundary_note(hi_pack, meta, True)))
        # 5) missing: 20
        for i in range(20):
            maker = lambda i=i: self.make_missing(i)
            cand, exp, it = self.build(maker, self.accept_missing)
            cases.append(("missing", cand, exp, cand["note"]))

        docs = []
        for idx, (cat, cand, exp, note) in enumerate(cases, 1):
            docs.append({"case_id": f"case_{idx:03d}", "category": cat,
                         "patient": cand["patient"], "drugs": cand["drugs"],
                         "expected": exp, "note": note})
        # every rule is gated by age_min: a patient below the floor may only
        # appear as a negative case (empty expected), which is exactly the
        # age-threshold sensitivity test. A younger patient carrying a
        # non-empty expected block would contradict the rule table.
        young = [d["case_id"] for d in docs
                 if d["patient"]["age"] < self.age_floor
                 and self.expected_nonempty(d["expected"])]
        if young:
            raise RuntimeError(
                f"cases younger than age_min {self.age_floor} with a non-empty "
                f"expected block: {young}")
        return docs

    @staticmethod
    def expected_nonempty(exp):
        return bool(exp["pim_flags"] or exp["ddi_pairs"] or exp["missing"])

    def write(self, docs):
        out = self.out_dir
        out.mkdir(parents=True, exist_ok=True)
        # pure overwrite, no deletion: rerunning in place never removes
        # anything, so the generator stays safe under delete-blocking
        # sandbox policies. With a fixed seed every run rewrites the same
        # 180 case files and the same index.csv.
        index = out / "index.csv"
        for doc in docs:
            with (out / f"{doc['case_id']}.json").open("w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=False, indent=2)
        with index.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["case_id", "category", "n_drugs", "expected_flags"])
            for doc in docs:
                flags = list(doc["expected"]["pim_flags"])
                flags += [f"DDI:{p['a']}+{p['b']}"
                          for p in doc["expected"]["ddi_pairs"]]
                w.writerow([doc["case_id"], doc["category"],
                            len(doc["drugs"]), "|".join(flags)])

    def print_stats(self, docs):
        print("== 生成统计 ==")
        for cat in ("positive", "distractor", "boundary", "missing"):
            n = sum(1 for d in docs if d["category"] == cat)
            print(f"  {cat:10s}: {n} 例")
        hits = Counter()
        for d in docs:
            for rid in d["expected"]["pim_flags"]:
                hits[rid] += 1
        print("规则命中次数（全部 180 例，按 expected.pim_flags 统计）:")
        for r in self.rules:
            print(f"  {r['id']}（source_tier {r['source_tier']}）: {hits[r['id']]}")
        tier_hits = Counter()
        for r in self.rules:
            tier_hits[r["source_tier"]] += hits[r["id"]]
        print("按出处分层的命中数: " + "，".join(
            f"{t} 类 {tier_hits[t]}" for t in sorted(tier_hits)))
        kinds = Counter(self.boundary_kinds)
        print("边界对构成: " + "，".join(
            f"{k} {kinds[k]} 对" for k in ("age", "crcl", "weeks")))
        pairs = sorted({tuple(sorted((p["a"], p["b"])))
                        for d in docs for p in d["expected"]["ddi_pairs"]})
        print(f"ddi Major 组合覆盖: {len(pairs)} 条不同组合"
              f"（库内可用抽样池 {len(self.eligible_pairs)} 条）")
        print(f"唯一性: {len(self.seen)} 个 (drugs+patient) 组合，无重复")
        print(f"总尝试次数（含重抽）: {self.attempts}")
        ages = [d["patient"]["age"] for d in docs]
        young = [d for d in docs if d["patient"]["age"] < self.age_floor]
        young_pos = [d["case_id"] for d in young
                     if self.expected_nonempty(d["expected"])]
        print(f"年龄范围: {min(ages)}–{max(ages)} 岁；"
              f"age<{self.age_floor} 的病例数: {len(young)}"
              f"（其中 expected 非空 {len(young_pos)} 例，必须为 0）")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seed", type=int, default=SEED,
                    help="random seed (default 42; same seed => same output)")
    ap.add_argument("--out", default=str(DEFAULT_OUT),
                    help="output directory (default data/cases)")
    args = ap.parse_args()

    gen = Gen(args.seed, args.out)
    try:
        docs = gen.generate()
        gen.write(docs)
    finally:
        gen.con.close()
    gen.print_stats(docs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
