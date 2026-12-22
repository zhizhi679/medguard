#!/usr/bin/env python3
"""Fact recorder for the evidence verification layer (G2).

Facts are the only ground truth a model may cite. Every fact gets a stable id
("F1", "F2", ...). The view handed to a model never contains ``source_id``;
the saved trace file keeps it so that verify.py can inject it later.

Usage:
    from trace import Trace
    t = Trace(case_id="case_007")
    fid = t.add_fact("ddi", {"a": "warfarin", "b": "acetylsalicylic acid",
                             "level": "Major", "source_id": "DDInter:..."})
    view = t.model_view()          # source_id stripped
    t.save()                       # -> out/trace/case_007.json
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TRACE_DIR = ROOT / "out" / "trace"
REDACTED_FIELDS = ("source_id",)
RESERVED_KEYS = ("id", "type")


class Trace:
    def __init__(self, case_id=None, base_dir=None):
        self.case_id = case_id
        self.base_dir = Path(base_dir) if base_dir else TRACE_DIR
        self.facts = []

    def add_fact(self, type, payload):
        """Append one fact and return its id ("F1", "F2", ...)."""
        if not isinstance(payload, dict):
            raise TypeError("payload must be a dict")
        for key in RESERVED_KEYS:
            if key in payload:
                raise ValueError(f"payload key '{key}' is reserved")
        fact = {"id": f"F{len(self.facts) + 1}", "type": type}
        fact.update(payload)
        self.facts.append(fact)
        return fact["id"]

    def model_view(self):
        """Facts as shown to the model: source_id removed."""
        return [
            {k: v for k, v in fact.items() if k not in REDACTED_FIELDS}
            for fact in self.facts
        ]

    def save(self, case_id=None):
        """Write out/trace/<case_id>.json (full facts, including source_id)."""
        cid = case_id or self.case_id
        if not cid:
            raise ValueError("case_id is required")
        path = self.base_dir / f"{cid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as f:
            json.dump({"case_id": cid, "facts": self.facts},
                      f, ensure_ascii=False, indent=2)
        return path


def load_trace(path):
    """Read a saved trace file back as {"case_id": ..., "facts": [...]}."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("facts"), list):
        raise ValueError(f"not a trace file: {path}")
    return data


def facts_by_id(trace):
    """Map fact id -> fact for a loaded trace."""
    return {f["id"]: f for f in trace["facts"] if isinstance(f, dict) and "id" in f}
