#!/usr/bin/env python3
"""Check drug-drug interactions for a JSON list of drug names.

Usage:
    python tools/ddi_check.py --in pairs.json
"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # avoid creating tools/__pycache__
import drug_resolve  # noqa: E402

LEVEL_RANK = {"Major": 3, "Moderate": 2, "Minor": 1, "Unknown": 0}
SQL_PAIR = ("SELECT drug_a, drug_b, level, id_a, id_b FROM ddi "
            "WHERE lower(drug_a)=? AND lower(drug_b)=?")


def split_std(std):
    for sep in ("+", "/"):
        if sep in std:
            return [p.strip().lower() for p in std.split(sep) if p.strip()]
    return [std.lower()]


def in_db(con, name):
    return con.execute(
        "SELECT 1 FROM ddi WHERE lower(drug_a)=? OR lower(drug_b)=? LIMIT 1",
        (name, name),
    ).fetchone() is not None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", required=True, help="JSON file with a 'drugs' list")
    args = ap.parse_args()

    with open(args.inp, encoding="utf-8") as f:
        drugs = json.load(f)["drugs"]

    aliases, parts = drug_resolve.load_aliases()
    con = sqlite3.connect(f"file:{drug_resolve.DB_PATH}?mode=ro", uri=True)

    try:
        resolved, unresolved = [], []
        for name in drugs:
            r = drug_resolve.resolve(name, aliases, parts, con)
            if r["hit"] == "ambiguous":
                unresolved.append({"input": name, "reason": "ambiguous",
                                   "candidates": r.get("candidates", [])})
                continue
            if r["hit"] == "miss":
                unresolved.append({"input": name, "reason": "miss"})
                continue
            components = split_std(r["std"])
            if not any(in_db(con, c) for c in components):
                unresolved.append({"input": name, "reason": "not_in_db"})
                continue
            whole = r["std"].lower()
            names = list(dict.fromkeys([whole] + components))
            resolved.append(names)

        pairs, seen_queries, seen_pairs = [], set(), set()
        for i in range(len(resolved)):
            for j in range(i + 1, len(resolved)):
                for qa in resolved[i]:
                    for qb in resolved[j]:
                        key = tuple(sorted((qa, qb)))
                        if key in seen_queries:
                            continue
                        seen_queries.add(key)
                        row = con.execute(SQL_PAIR, (qa, qb)).fetchone()
                        if row is None:
                            row = con.execute(SQL_PAIR, (qb, qa)).fetchone()
                        if row is None:
                            continue
                        a, b, level, id_a, id_b = row
                        out_key = tuple(sorted((a, b)))
                        if out_key in seen_pairs:
                            continue
                        seen_pairs.add(out_key)
                        pairs.append({
                            "a": a,
                            "b": b,
                            "level": level,
                            "source_id": f"DDInter:{id_a}/{id_b}",
                        })

        max_level = max(
            (p["level"] for p in pairs),
            key=lambda lv: LEVEL_RANK.get(lv, -1),
            default=None,
        )
        result = {
            "pairs": pairs,
            "unresolved": unresolved,
            "max_level": max_level,
            "stats": {"n_checked": len(drugs), "n_found": len(pairs)},
        }
    finally:
        con.close()

    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
