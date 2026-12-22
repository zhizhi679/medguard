#!/usr/bin/env python3
"""Resolve a drug name to a canonical std / ATC / components.

Usage:
    python tools/drug_resolve.py --drug "拜阿司匹灵"

Hit values: alias / exact / decompose / fuzzy / miss / ambiguous.
Match order: ambiguous (category names) -> alias -> exact -> decompose ->
fuzzy -> miss. Compound products are split into their component moieties;
every segment must be verifiable in alias.csv or the ddi table, otherwise
the result is miss.
"""
import argparse
import csv
import json
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ALIAS_CSV = ROOT / "rules" / "alias.csv"
DB_PATH = ROOT / "db" / "drug.db"

# Extra moieties that may appear in compound products but are not in alias.csv.
EXTRA_PARTS = {
    "氢氯噻嗪": "hydrochlorothiazide",
    "吲达帕胺": "indapamide",
    "氨苯蝶啶": "triamterene",
    "阿莫西林": "amoxicillin",
    "克拉维酸": "clavulanic acid",
    "舒巴坦": "sulbactam",
    "对乙酰氨基酚": "paracetamol",
    "咖啡因": "caffeine",
    "伪麻黄碱": "pseudoephedrine",
    "马来酸": "",          # salt / acid form, ignored
    "盐酸": "",
    "硫酸": "",
    "钾": "",
    "钠": "",
}

# Category names (not a single drug): return candidates, never pick one.
CATEGORY_QUERIES = {
    "胰岛素": "%insulin%",
    "insulin": "%insulin%",
}
MAX_AMBIGUOUS_CANDIDATES = 20

# Dosage form / formulation suffixes that should not affect identity.
FORM_SUFFIXES = [
    "肠溶片", "缓释片", "控释片", "分散片", "咀嚼片", "舌下片", "泡腾片",
    "肠溶胶囊", "缓释胶囊", "软胶囊", "胶囊", "片", "颗粒", "丸", "滴丸",
    "注射液", "注射剂", "口服液", "糖浆", "乳膏", "软膏", "喷雾剂", "贴片",
]


def norm(s: str) -> str:
    s = s.strip().lower()
    s = re.sub(r"\s+", "", s)
    return s


def strip_forms(s: str) -> str:
    changed = True
    while changed:
        changed = False
        for suf in FORM_SUFFIXES:
            if s.endswith(suf) and len(s) > len(suf):
                s = s[: -len(suf)]
                changed = True
                break
    return s


def load_aliases():
    aliases, parts = {}, {}
    with ALIAS_CSV.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            raw = norm(row["raw"])
            aliases[raw] = (row["std"], row["atc"])
            parts[raw] = row["std"]
    for k, v in EXTRA_PARTS.items():
        parts.setdefault(norm(k), v)
    return aliases, parts


def split_compound(text, parts, known):
    """Split only if every segment is verified; otherwise return None (miss).

    ``known`` is the set of canonical names accepted from alias.csv / ddi.
    Every non-salt token found in the input must map into ``known`` and every
    character of the input must be covered by a recognized token (salts count
    as covered but are not components). Otherwise no decomposition is allowed
    -- never guess the closest match.
    Returns (components, recognized_any) where recognized_any reports whether
    at least one token from ``parts`` appeared, verified or not.
    """
    matches, recognized = [], False
    for token, std in parts.items():
        if not token:
            continue
        pos = text.find(token)
        while pos != -1:
            recognized = True
            if not std or std in known:  # salt, or verified segment
                matches.append((pos, len(token), std))
            pos = text.find(token, pos + 1)
    if not matches:
        return None, recognized

    # Greedy left-to-right, longest-first; reject any uncovered gap.
    matches.sort(key=lambda x: (x[0], -x[1]))
    chosen, cursor = [], 0
    for start, length, std in matches:
        if start < cursor:
            continue
        if start > cursor:
            return None, True  # unverified fragment -> miss
        if std and std not in chosen:
            chosen.append(std)
        cursor = start + length
    if cursor != len(text):
        return None, True  # trailing unverified fragment -> miss
    return (chosen if len(chosen) >= 2 else None), recognized


def resolve(drug, aliases, parts, con):
    raw_input = drug
    n = norm(drug)
    cleaned = strip_forms(n)

    # 0) ambiguous: category names such as "insulin" / "胰岛素"
    pattern = CATEGORY_QUERIES.get(n) or CATEGORY_QUERIES.get(cleaned)
    if pattern:
        candidates = [r[0] for r in con.execute(
            "SELECT DISTINCT name FROM ("
            " SELECT drug_a AS name FROM ddi WHERE lower(drug_a) LIKE ?"
            " UNION SELECT drug_b AS name FROM ddi WHERE lower(drug_b) LIKE ?"
            ") ORDER BY name LIMIT ?", (pattern, pattern, MAX_AMBIGUOUS_CANDIDATES))]
        return {"input": raw_input, "std": None, "atc": None,
                "components": [], "hit": "ambiguous", "candidates": candidates}

    # 1) alias: whole string hits alias.csv raw
    for key in dict.fromkeys([n, cleaned]):
        if key in aliases:
            std, atc = aliases[key]
            return {"input": raw_input, "std": std, "atc": atc,
                    "components": [std], "hit": "alias"}

    # 2) exact: whole string hits a ddi drug name（大小写不敏感；原样与去剂型两版都试）
     # 2) exact: whole string hits a ddi drug name
    #    norm() 会去掉空格（acetylsalicylic acid -> acetylsalicylicacid），
    #    库里存的却是带空格的原样写法，因此两边都去空格再比；
    #    返回的 std 必须是库里的原始写法，否则后续成对查询会再次落空。
    for cand in dict.fromkeys([n, cleaned]):
        c = (cand or "").lower()
        if not c:
            continue
        row = (con.execute(
            "SELECT drug_a FROM ddi WHERE lower(replace(drug_a,' ',''))=? LIMIT 1",
            (c,)).fetchone()
            or con.execute(
            "SELECT drug_b FROM ddi WHERE lower(replace(drug_b,' ',''))=? LIMIT 1",
            (c,)).fetchone())
        if row:
            std = row[0]
            return {"input": raw_input, "std": std, "atc": None,
                    "components": [std], "hit": "exact"}

    # 3) decompose: every segment must be verified in alias.csv / ddi.
    # Reuse the std values declared in alias.csv plus all ddi names.
    known = {v[0] for v in aliases.values()}
    known.update(r[0] for r in con.execute("SELECT drug_a FROM ddi"))
    known.update(r[0] for r in con.execute("SELECT drug_b FROM ddi"))
    components, recognized = split_compound(cleaned, parts, known)
    if components:
        return {"input": raw_input, "std": "+".join(components), "atc": None,
                "components": components, "hit": "decompose"}
    if recognized:
        # Segments were present but not all verifiable -> miss, never fuzzy.
        return {"input": raw_input, "std": None, "atc": None,
                "components": [], "hit": "miss"}

    # 4) fuzzy: like
    q = cleaned.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    row = con.execute(
        "SELECT drug_a, drug_b FROM ddi "
        "WHERE drug_a LIKE ? ESCAPE '\\' OR drug_b LIKE ? ESCAPE '\\' "
        "ORDER BY drug_a, drug_b LIMIT 1", (f"%{q}%", f"%{q}%")
    ).fetchone()
    if row:
        a, b = row
        std = a if q.replace("\\", "") in a.lower() else b
        return {"input": raw_input, "std": std, "atc": None,
                "components": [std], "hit": "fuzzy"}

    # 5) miss
    return {"input": raw_input, "std": None, "atc": None,
            "components": [], "hit": "miss"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--drug", required=True, help="drug name to resolve")
    args = ap.parse_args()

    aliases, parts = load_aliases()
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        result = resolve(args.drug, aliases, parts, con)
    finally:
        con.close()
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
