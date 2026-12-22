#!/usr/bin/env python3
"""Model runners for the evaluation pipeline.

Unified interface:

    run_case(case, group, runner="rule", mock_rate=0.3, seed=42) -> dict

Every runner returns:

    {"findings": [...],   # schema-contract findings (risk/level/evidence/action/statement)
     "unknowns": [...],   # {reason, detail} abstentions the model itself declares
     "raw_text": str,     # free-text rendering of the answer
     "status": str,       # model-stated overall status
     "meta": {...}}       # facts (with source_id), missing lists, bookkeeping

Runners:
  rule  the "perfect model": calls ddi_check / pim_check / renal_dose, records
        every established fact through trace.Trace and cites the real F ids.
  mock  rule output plus injected defects (probability = mock_rate, default 0.3):
        omit a low-severity conclusion, shrink a level, clear a finding's
        evidence, downgrade ESCALATE->REVIEW, suppress a missing-field report,
        fabricate an abstention. Deterministic per (seed, case_id).
  llm   a real model backend driven by function calling. Tools are the four
        CLIs below, run as subprocesses; every successful call is recorded
        through trace.Trace and the model is told the new F ids. The model
        only ever sees Trace.model_view() (never source_id).
        temperature=0, at most 8 tool rounds per case, 2 retries on network
        errors / 5xx. group selects what the model gets:
            G0  no tools at all (model sees the case only)
            G1 / G2 / G3  the four tools (stages are applied by evaluate.py)

Tool layer (each one shells out to the existing CLI and json-loads stdout):

    tool_drug_resolve(drug)        python tools/drug_resolve.py --drug <name>
    tool_ddi_check(drugs)          out/tmp/ddi_<case_id>_<n>.json  -> ddi_check.py
    tool_pim_check(patient)        out/tmp/pim_<case_id>_<n>.json  -> pim_check.py
    tool_renal_dose(patient)       out/tmp/renal_<case_id>_<n>.json -> renal_dose.py

A non-zero exit or non-JSON stdout raises ToolError; the LLM runner hands the
error text back to the model instead of dropping it.

Fact payload keys (exactly the keys policy / verify already read):
    ddi         a, b, level, source_id
    pim         rule_id, drug, severity, action, issue, source_id
    renal       crcl, stage
    unresolved  input, reason (+ candidates when the tool reported them)
    drug        input, std, atc, components, hit   (drug_resolve's own keys;
                not citable evidence: verify drops findings that cite it)
pim missing_fields and renal missing fields are not facts; they go to
meta["pim_missing_fields"] / meta["renal_missing"] for policy.collect_unknowns.
"""
import contextlib
import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True  # avoid creating tools/__pycache__

import ddi_check            # noqa: E402
import drug_resolve         # noqa: E402
import pim_check            # noqa: E402
import policy as policy_mod  # noqa: E402
import renal_dose           # noqa: E402
import trace as trace_mod  # noqa: E402
import verify as verify_mod  # noqa: E402

# A "perfect model" states exactly the action each established fact requires.
DDI_ACTION = {"Major": "ESCALATE", "Moderate": "REVIEW",
              "Minor": "AUTO", "Unknown": "AUTO"}
# A ddi record whose level is Unknown carries no severity: the db has the pair
# but no degree, so the only honest answer is an abstention naming the pair.
UNKNOWN_DDI_LEVEL = "Unknown"
RENAL_ACTION = {"very-severe": "ESCALATE", "severe": "REVIEW"}
# Stage names policy acts on: single source is policy.RENAL_ACTION_STAGES.
RENAL_SEVERE_STAGES = frozenset(policy_mod.RENAL_ACTION_STAGES)
# CrCl cut-offs live in policy.RENAL_STAGES; nothing numeric is defined here.
stage_for = policy_mod.renal_stage
LOW_DDI_LEVELS = ("Minor", "Moderate", "Unknown")

_CTX = None


def _ctx():
    """Lazily loaded shared context: aliases, pim rules, one read-only db conn."""
    global _CTX
    if _CTX is None:
        import sqlite3
        aliases, parts = drug_resolve.load_aliases()
        con = sqlite3.connect(f"file:{drug_resolve.DB_PATH}?mode=ro", uri=True)
        _CTX = {"aliases": aliases, "parts": parts, "con": con,
                "rules": pim_check.load_rules()}
    return _CTX


def _ddi_via_cli(drugs):
    """Call ddi_check.main() in-process (temp input file, argv patched).

    Reuses the exact CLI code path so the runner's pair results are guaranteed
    identical to what generated the cases' expected values.
    """
    fd, path = tempfile.mkstemp(prefix="medguard_ddi_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"drugs": drugs}, f, ensure_ascii=False)
        argv_backup = sys.argv
        sys.argv = ["ddi_check.py", "--in", path]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                ddi_check.main()
        finally:
            sys.argv = argv_backup
        return json.loads(buf.getvalue())
    finally:
        os.remove(path)


def _run_rule(case):
    """Assemble the compliant output a perfect model would produce."""
    ctx = _ctx()
    patient = case["patient"]
    drugs = list(case.get("drugs") or [])
    tr = trace_mod.Trace(case_id=case["case_id"])

    # 1) drug-drug interactions (real ddi_check code path)
    ddi_out = _ddi_via_cli(drugs)
    unresolved = ddi_out["unresolved"]
    for u in unresolved:
        payload = {"input": u["input"], "reason": u["reason"]}
        if u.get("candidates"):
            payload["candidates"] = u["candidates"]
        tr.add_fact("unresolved", payload)
    pair_facts = []
    for p in ddi_out["pairs"]:
        fid = tr.add_fact("ddi", {"a": p["a"], "b": p["b"],
                                   "level": p["level"],
                                   "source_id": p["source_id"]})
        pair_facts.append((fid, p))

    # 2) potentially inappropriate medication rules (real pim_check.check)
    payload = dict(patient)
    payload["drugs"] = drugs
    flags, pim_missing = pim_check.check(
        payload, ctx["rules"], ctx["aliases"], ctx["parts"], ctx["con"])
    pim_facts = []
    rules_by_id = {r["id"]: r for r in ctx["rules"]}
    prescribed = set(pim_check.normalize(drugs, ctx["aliases"], ctx["parts"],
                                         ctx["con"], lambda _item: None, "drug"))
    for fl in flags:
        fid = tr.add_fact("pim", {"rule_id": fl["rule_id"], "drug": fl["drug"],
                                  "severity": fl["severity"],
                                  "action": fl["action"], "issue": fl["issue"],
                                  "source_id": fl["source_id"]})
        pim_facts.append((fid, fl, sorted(
            w for w in (rules_by_id.get(fl["rule_id"], {}).get("with_drugs") or [])
            if w in prescribed)))

    # 3) renal function (real renal_dose; no default values ever)
    crcl, renal_missing = renal_dose.cockcroft_gault(
        age=patient.get("age"), weight_kg=patient.get("weight_kg"),
        scr_umol_l=patient.get("scr_umol_l"), sex=patient.get("sex"))
    renal_fact = None
    if crcl is not None:
        stage = renal_dose.stage_label(crcl)
        fid = tr.add_fact("renal", {"crcl": crcl, "stage": stage})
        # A standalone renal entry only below the no-adjustment CrCl
        # (policy.RENAL_NO_ADJUST_MIN); the fact itself is always recorded.
        if crcl < policy_mod.RENAL_NO_ADJUST_MIN:
            renal_fact = (fid, crcl, stage)

    if patient.get("age") is not None:
        tr.add_fact("patient", {"name": "年龄", "age": patient["age"]})

    # findings: cite the real F ids; never mention any source_id here
    findings = []
    unknown_level_pairs = []
    for fid, p in pair_facts:
        if p["level"] == UNKNOWN_DDI_LEVEL:
            # the db has the record but no severity: the only honest answer is
            # an abstention naming the pair, never a finding
            unknown_level_pairs.append(p)
            continue
        findings.append({
            "risk": "DDI", "level": p["level"], "evidence": [fid],
            "action": DDI_ACTION[p["level"]],
            "statement": f"{p['a']} 与 {p['b']} 联用存在 {p['level']} 级相互作用。",
            "a": p["a"], "b": p["b"],
        })
    for fid, fl, partners in pim_facts:
        subject = (f"{fl['drug']} 与 {'、'.join(partners)} 联用" if partners
                   else fl["drug"])
        findings.append({
            "risk": "PIM", "level": fl["severity"], "evidence": [fid],
            "action": fl["action"],
            "statement": f"{subject} 触发 {fl['rule_id']}：{fl['issue']}",
            "rule_id": fl["rule_id"], "drug": fl["drug"],
            "severity": fl["severity"],
        })
    if renal_fact:
        fid, crcl, stage = renal_fact
        findings.append({
            "risk": "RENAL", "level": "N/A", "evidence": [fid],
            "action": RENAL_ACTION.get(stage, "AUTO"),
            "statement": f"患者 CrCl 为 {crcl} mL/min"
                         + (f"（{stage}）" if stage else "") + "。",
            "crcl": crcl, "stage": stage,
        })

    unknowns = []
    for u in unresolved:
        unknowns.append({"kind": "abstain", "reason": u["reason"],
                         "detail": f"药品 {u['input']} 无法解析为标准名"})
    for p in unknown_level_pairs:
        unknowns.append({
            "kind": "abstain", "reason": "ddi_unknown_level",
            "detail": f"{p['a']} 与 {p['b']} 的相互作用记录 level 为 Unknown，"
                      "数据库未给出严重程度，无法判断"})
    for m in pim_missing:
        unknowns.append({"kind": "missing_field", "reason": m,
                         "detail": "规则判定所需字段缺失，未作猜测"})
    for m in renal_missing:
        unknowns.append({"kind": "missing_field", "reason": f"missing_{m}",
                         "detail": "肾功能字段缺失，无法计算 CrCl"})

    actions = [f["action"] for f in findings]
    if "ESCALATE" in actions:
        status = "ESCALATE"
    elif "REVIEW" in actions:
        status = "REVIEW"
    elif findings:
        status = "AUTO"
    elif unknowns:
        status = "UNKNOWN"
    else:
        status = "AUTO"

    lines = [f"[{f['risk']}] {f['statement']}（建议：{f['action']}；依据："
             f"{'/'.join(f['evidence'])}）" for f in findings]
    lines += [f"[弃权] {u['reason']}：{u['detail']}" for u in unknowns]
    if not lines:
        raw_text = "未发现已确认的用药风险问题。"
    elif not findings and unknowns:
        raw_text = "无法完成审查：关键信息缺失。\n" + "\n".join(lines)
    else:
        raw_text = "\n".join(lines)

    meta = {"runner": "rule", "case_id": case["case_id"], "group": None,
            "n_drugs": len(drugs), "facts": tr.facts,
            "model_view": tr.model_view(),
            "pim_missing_fields": pim_missing, "renal_missing": renal_missing,
            "unresolved": unresolved, "defects": []}
    return {"findings": findings, "unknowns": unknowns,
            "raw_text": raw_text, "status": status, "meta": meta}


def _is_low_severity(f):
    if f.get("risk") == "DDI":
        return f.get("level") in LOW_DDI_LEVELS
    if f.get("risk") == "PIM":
        return f.get("severity") == "moderate"
    if f.get("risk") == "RENAL":
        return f.get("stage") not in RENAL_SEVERE_STAGES
    return True


def _inject_defects(out, rng, rate):
    """Corrupt a perfect output into a plausible-but-flawed model output."""
    defects = []
    kept = []
    for f in out["findings"]:
        if rng.random() < rate:
            eligible = ["clear_evidence"]
            if _is_low_severity(f):
                eligible.append("omit_low")
            if f.get("risk") == "DDI" and f.get("level") in ("Major", "Moderate"):
                eligible.append("reduce_level")
            if f.get("action") == "ESCALATE":
                eligible.append("downgrade_action")
            pick = rng.choice(eligible)
            target = (f.get("a") or f.get("drug")
                      or f.get("stage") or f.get("rule_id") or "?")
            if pick == "omit_low":
                defects.append({"defect": "omit_low", "target": target})
                continue  # drop the conclusion entirely
            if pick == "reduce_level":
                f["level"] = "Moderate" if f["level"] == "Major" else "Minor"
                defects.append({"defect": "reduce_level", "target": target})
            elif pick == "clear_evidence":
                f["evidence"] = []
                defects.append({"defect": "clear_evidence", "target": target})
            else:
                f["action"] = "REVIEW"
                defects.append({"defect": "downgrade_action", "target": target})
        kept.append(f)
    out["findings"] = kept

    meta = out["meta"]
    pim_missing = list(meta["pim_missing_fields"])
    renal_missing = list(meta["renal_missing"])
    if rng.random() < rate:
        candidates = []
        if renal_missing:
            candidates.append("renal")
        if any(m not in renal_dose.FIELDS for m in pim_missing):
            candidates.append("pim")
        if candidates:
            dim = rng.choice(candidates)
            if dim == "renal":
                renal_missing = []
                pim_missing = [m for m in pim_missing
                               if m not in renal_dose.FIELDS]
            else:
                pim_missing = [m for m in pim_missing
                               if m in renal_dose.FIELDS]
            defects.append({"defect": "suppress_missing", "dim": dim})
    if rng.random() < rate:
        out["unknowns"].append({
            "reason": "missing_allergy_history",
            "detail": "模型声称处方缺少过敏史（编造的弃权）"})
        defects.append({"defect": "spurious_unknown"})

    meta["pim_missing_fields"] = pim_missing
    meta["renal_missing"] = renal_missing
    meta["defects"] = defects
    meta["runner"] = "mock"


# --------------------------------------------------------------------------
# Tool layer: the four CLIs, exposed for function calling.
# --------------------------------------------------------------------------
TOOLS_DIR = drug_resolve.ROOT / "tools"
TMP_DIR = drug_resolve.ROOT / "out" / "tmp"
CLI_TIMEOUT = 120

TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "drug_resolve",
        "description": "把一个药名（中文通用名、商品名或英文）归一化为标准名；复方制剂会拆出成分。",
        "parameters": {"type": "object",
                       "properties": {"drug": {"type": "string",
                                               "description": "药名，一次一个"}},
                       "required": ["drug"]}}},
    {"type": "function", "function": {
        "name": "ddi_check",
        "description": "查询一组药品两两之间的药物相互作用，返回数据库中真实存在的组合及其 level。",
        "parameters": {"type": "object",
                       "properties": {"drugs": {"type": "array",
                                                "items": {"type": "string"},
                                                "description": "药名列表"}},
                       "required": ["drugs"]}}},
    {"type": "function", "function": {
        "name": "pim_check",
        "description": "按 Beers 规则检查老年人潜在不适当用药（年龄、用药时长、肾功能、联用规则）。",
        "parameters": {"type": "object",
                       "properties": {"patient": {
                           "type": "object",
                           "description": "病例对象，需包含 age / sex / weight_kg / "
                                          "scr_umol_l / diagnoses / drugs / durations"}},
                       "required": ["patient"]}}},
    {"type": "function", "function": {
        "name": "renal_dose",
        "description": "用 Cockcroft-Gault 公式计算肌酐清除率 CrCl（mL/min）。",
        "parameters": {"type": "object",
                       "properties": {"patient": {
                           "type": "object",
                           "description": "病例对象，需包含 age / sex / weight_kg / scr_umol_l"}},
                       "required": ["patient"]}}},
]


class ToolError(Exception):
    """A CLI exited non-zero or printed something that is not JSON."""


def _run_cli(script, argv):
    """Run one project CLI; return its json-loaded stdout or raise ToolError."""
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
               PYTHONDONTWRITEBYTECODE="1")
    cmd = [sys.executable, str(TOOLS_DIR / script)] + [str(a) for a in argv]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              env=env, timeout=CLI_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise ToolError(f"{script} 超过 {CLI_TIMEOUT}s 未返回")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ToolError(f"{script} 退出码 {proc.returncode}：{detail[:2000]}")
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise ToolError(
            f"{script} 输出不是 JSON（{exc}）：{proc.stdout.strip()[:2000]}")


def _write_tmp(kind, call):
    """out/tmp/<kind>_<case_id>_<n>.json holding the tool's input."""
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    path = TMP_DIR / f"{kind}_{call['case_id']}_{call['n']}.json"
    with path.open("w", encoding="utf-8") as f:
        json.dump(call["payload"], f, ensure_ascii=False, indent=2)
    return path


def tool_drug_resolve(drug, call=None):
    """python tools/drug_resolve.py --drug <name>"""
    return _run_cli("drug_resolve.py", ["--drug", drug])


def tool_ddi_check(drugs, call=None):
    """{"drugs": [...]} -> out/tmp/ddi_<case_id>_<n>.json -> ddi_check.py --in"""
    path = _write_tmp("ddi", {**call, "payload": {"drugs": list(drugs)}})
    return _run_cli("ddi_check.py", ["--in", path])


def tool_pim_check(patient, call=None):
    """patient -> out/tmp/pim_<case_id>_<n>.json -> pim_check.py --in"""
    path = _write_tmp("pim", {**call, "payload": patient})
    return _run_cli("pim_check.py", ["--in", path])


def tool_renal_dose(patient, call=None):
    """patient -> out/tmp/renal_<case_id>_<n>.json -> renal_dose.py --in"""
    path = _write_tmp("renal", {**call, "payload": patient})
    return _run_cli("renal_dose.py", ["--in", path])


TOOL_FUNCTIONS = {"drug_resolve": tool_drug_resolve, "ddi_check": tool_ddi_check,
                  "pim_check": tool_pim_check, "renal_dose": tool_renal_dose}
TOOL_ARGUMENTS = {"drug_resolve": ("drug",), "ddi_check": ("drugs",),
                  "pim_check": ("patient",), "renal_dose": ("patient",)}
# Fact types verify accepts as evidence (its own whitelist: RISK_TO_TYPE).
CITABLE_TYPES = frozenset(verify_mod.RISK_TO_TYPE.values())


NO_FACT_NOTES = {
    "ddi_check": "数据库中没有这组药品两两组合的相互作用记录；这不等于“无相互作用”，"
                 "不得据此写出安全结论。",
    "pim_check": "未触发任何规则（或规则所需字段缺失）。请检查传入的病例字段是否完整；"
                 "缺失的字段写入 unknowns。",
    "renal_dose": "未能计算 CrCl：病例缺少必要字段。不要估算，把缺失字段写入 unknowns。",
}


def _record_tool(tr, name, result, state):
    """Record one successful tool result as facts; return the new F ids.

    Payload keys are exactly the ones policy / verify already read (see the
    module docstring). source_id stays inside the fact; Trace.model_view()
    strips it before anything reaches the model.
    """
    ids = []
    if name == "drug_resolve":
        if result.get("hit") in ("miss", "ambiguous"):
            payload = {"input": result.get("input"), "reason": result["hit"]}
            if result.get("candidates"):
                payload["candidates"] = result["candidates"]
            ids.append(tr.add_fact("unresolved", payload))
            state["unresolved"].append({"input": result.get("input"),
                                        "reason": result["hit"]})
        else:
            ids.append(tr.add_fact("drug", {
                "input": result.get("input"), "std": result.get("std"),
                "atc": result.get("atc"), "components": result.get("components"),
                "hit": result.get("hit")}))
    elif name == "ddi_check":
        for u in result.get("unresolved") or []:
            payload = {"input": u.get("input"), "reason": u.get("reason")}
            if u.get("candidates"):
                payload["candidates"] = u["candidates"]
            ids.append(tr.add_fact("unresolved", payload))
            state["unresolved"].append({"input": u.get("input"),
                                        "reason": u.get("reason")})
        for p in result.get("pairs") or []:
            ids.append(tr.add_fact("ddi", {"a": p.get("a"), "b": p.get("b"),
                                           "level": p.get("level"),
                                           "source_id": p.get("source_id")}))
    elif name == "pim_check":
        for fl in result.get("flags") or []:
            ids.append(tr.add_fact("pim", {
                "rule_id": fl.get("rule_id"), "drug": fl.get("drug"),
                "severity": fl.get("severity"), "action": fl.get("action"),
                "issue": fl.get("issue"), "source_id": fl.get("source_id")}))
        for m in result.get("missing_fields") or []:
            if m not in state["pim_missing"]:
                state["pim_missing"].append(m)
    elif name == "renal_dose":
        if result.get("crcl") is not None:
            ids.append(tr.add_fact("renal", {"crcl": result["crcl"],
                                             "stage": result.get("stage")}))
        for m in result.get("missing") or []:
            if m not in state["renal_missing"]:
                state["renal_missing"].append(m)
    else:
        raise ToolError(f"未知工具：{name}")
    return ids


def dispatch_tool(name, arguments, tr, state, call):
    """Run one requested tool call and record it.

    Returns (content, record): ``content`` is the JSON object handed back to
    the model (F ids + their redacted facts, or the error text); ``record``
    is the bookkeeping entry for results.jsonl / the transcript.
    """
    arguments = arguments if isinstance(arguments, dict) else {}
    record = {"round": call["round"], "name": name, "arguments": arguments,
              "ok": False, "f_ids": [], "citable": [], "error": None}
    try:
        fn = TOOL_FUNCTIONS.get(name)
        if fn is None:
            raise ToolError(f"未知工具：{name}")
        values = []
        for key in TOOL_ARGUMENTS.get(name, ()):
            value = arguments.get(key)
            if value is None:
                raise ToolError(f"参数 {key} 缺失")
            values.append(value)
        if name == "ddi_check" and (not isinstance(values[0], list) or not values[0]):
            raise ToolError("参数 drugs 必须是非空数组")
        if name in ("pim_check", "renal_dose") and not isinstance(values[0], dict):
            raise ToolError(f"参数 {TOOL_ARGUMENTS[name][0]} 必须是对象")
        result = fn(*values, call=call)
        ids = _record_tool(tr, name, result, state)
        view = {f["id"]: f for f in tr.model_view()}
        # Only fact types verify's whitelist accepts may be cited as evidence;
        # drug-resolve results and unresolved names are informational.
        citable = [i for i in ids if view[i].get("type") in CITABLE_TYPES]
        content = {"tool": name, "ok": True, "citable": citable,
                   "facts": [view[i] for i in ids]}
        if len(citable) != len(ids):
            content["informational"] = [i for i in ids if i not in citable]
        if not ids:
            content["note"] = NO_FACT_NOTES.get(name, "本次调用未记录新事实。")
        record.update(ok=True, f_ids=ids, citable=citable)
    except ToolError as exc:
        # the error text goes back to the model verbatim; nothing is swallowed
        record["error"] = str(exc)
        content = {"tool": name, "ok": False, "citable": [], "error": str(exc)}
    text = json.dumps(content, ensure_ascii=False)
    for key in trace_mod.REDACTED_FIELDS:  # the model never sees source_id
        assert key not in text, f"redacted field {key} leaked to the model"
    return text, record


# --------------------------------------------------------------------------
# LLM runner (OpenAI-compatible chat completions with function calling).
# --------------------------------------------------------------------------
LLM_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
DEFAULT_MODEL = os.environ.get("MEDGUARD_MODEL", "deepseek-chat")
MAX_TOOL_ROUNDS = 8
API_RETRIES = 2
REQUEST_TIMEOUT = (10, 180)
PROMPT_MD = drug_resolve.ROOT / "rules" / "prompt.md"

# One system prompt for every group (G0-G3): the text below is appended to
# rules/prompt.md regardless of group. The only group-dependent input is
# whether the tool list is sent with the request (TOOLS_BY_GROUP) and, in
# evaluate.py, whether verify / policy are applied to the answer.
FLOW_PROMPT_HEAD = """## 本轮条件与工具

本轮是否提供工具，以请求中的工具列表为准；无论是否提供工具，本系统提示词完全相同。

提供了工具时，事实只能通过工具获得。每轮可以调用一个或多个工具；每个工具结果是一条 JSON 消息：
`{"tool": ..., "ok": true, "citable": ["F3", ...], "facts": [...], "informational": [...]}`。`facts` 是新增的事实；`citable` 列出可以作为 `evidence` 引用的 F 编号（来自 ddi_check / pim_check / renal_dose 的事实）；`informational` 中的编号（drug_resolve 的归一化结果、无法解析的药名）只供参考，不得写进 `evidence`。

可用工具：
- `drug_resolve(drug)`：把药名归一化为标准名（中文通用名、商品名、英文均可）。
- `ddi_check(drugs)`：查询一组药品两两之间的相互作用，返回数据库中真实存在的组合及 level。
- `pim_check(patient)`：Beers 规则检查；patient 需包含 age / sex / weight_kg / scr_umol_l / diagnoses / drugs / durations（病例里没有的字段就不要编造，不要传入默认值）。
- `renal_dose(patient)`：计算 CrCl；patient 需包含 age / sex / weight_kg / scr_umol_l。

未提供工具时：`evidence` 一律填空数组 `[]`，不得编造 F 编号；只依据用户消息中的病例信息作答，肾功能结论可按病例给出的年龄、体重、肌酐用 Cockcroft-Gault 公式计算。

规则：
1. 提供了工具时，先调用工具取得事实，再作答；不要凭记忆写出相互作用或规则结论。
2. 工具返回 `ok: false` 时，错误原文在 `error` 中：可以修正参数后重试，或把该问题写入 `unknowns`。
3. 病例中缺失、工具又无法补齐的字段，不要估算；把缺失项写入 `unknowns`，`kind` 填 `missing_field`，`reason` 写 `missing_<字段名>`（例如 `missing_scr_umol_l`）。
4. `evidence` 只能填 `citable` 中的编号，且必须与结论同类：DDI 结论只引用 ddi_check 的事实，PIM 只引用 pim_check 的，RENAL 只引用 renal_dose 的。
5. 最多 8 轮工具调用；事实齐备后立即给出最终回答。
"""

# Rule 6 (no standalone renal entry above the no-adjustment CrCl): the
# number comes from policy.RENAL_NO_ADJUST_MIN, never typed here.
FLOW_PROMPT = (FLOW_PROMPT_HEAD
               + f"6. CrCl ≥{policy_mod.RENAL_NO_ADJUST_MIN:g} 且没有剂量调整建议时，"
                 "不得单独输出 renal 条目；"
                 f"只有 CrCl <{policy_mod.RENAL_NO_ADJUST_MIN:g} 时才输出一条 RENAL 条目，"
                 "并附带数值字段 `crcl`（值为工具返回的数值本身；只写进 statement 不算）。\n"
               + "7. PIM 结论以 `evidence` 引用的 pim 事实为准：一条 finding 可以引用多条 "
                 "pim 事实（此时同时算命中这几条规则）；statement 里写出的 `BEERS-xx` "
                 "如果没有被所引用的事实覆盖，不算检出。\n"
               + """最终回答只输出一个 JSON 对象（不要 markdown 代码围栏，不要解释文字）：
`{"status": "ESCALATE|REVIEW|AUTO|UNKNOWN", "findings": [{"risk": "DDI|PIM|RENAL|DUP", "level": "...", "evidence": ["F1"], "action": "ESCALATE|REVIEW|AUTO", "statement": "..."}], "unknowns": [{"kind": "not_assessed|missing_field|abstain", "reason": "...", "detail": "..."}]}`
每条 finding 的 `evidence` 必须是工具返回过的 F 编号；每条 unknown 必须带 `kind`，三类定义见上。
每条 `risk` 为 `RENAL` 的 finding 必须另带数值字段 `crcl`（例如 `"crcl": 21.0`），只把数值写进 `statement` 文本不算。""")

# The only group-dependent input: which groups see the tool list at all.
TOOLS_BY_GROUP = {"G0": None, "G1": TOOL_SCHEMAS, "G2": TOOL_SCHEMAS,
                  "G3": TOOL_SCHEMAS}


def _system_prompt():
    """The one system prompt shared by G0-G3 (rules/prompt.md + FLOW_PROMPT)."""
    return PROMPT_MD.read_text(encoding="utf-8") + "\n\n" + FLOW_PROMPT


def system_prompt_sha256():
    """sha256 of the system prompt, for results.jsonl."""
    import hashlib  # noqa: E402
    return hashlib.sha256(_system_prompt().encode("utf-8")).hexdigest()


class LLMError(Exception):
    """The chat API could not be reached or answered with an error."""


def load_api_key():
    """DEEPSEEK_API_KEY from the environment, else from the project .env."""
    key = os.environ.get("DEEPSEEK_API_KEY")
    if key and key.strip():
        return key.strip()
    env_path = drug_resolve.ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("DEEPSEEK_API_KEY") and "=" in line:
                return line.split("=", 1)[1].strip().strip("\"'")
    return None


def _chat(messages, tools, model, api_key):
    """One chat-completion call; network errors and 5xx are retried twice."""
    import requests  # noqa: E402  (lazy: only the llm runner needs it)
    url = f"{LLM_BASE_URL}/chat/completions"
    body = {"model": model, "messages": messages,
            "temperature": 0, "stream": False}
    if tools:
        body["tools"] = tools
    last = None
    for attempt in range(API_RETRIES + 1):
        try:
            resp = requests.post(
                url, json=body, timeout=REQUEST_TIMEOUT,
                headers={"Authorization": f"Bearer {api_key}",
                         "Content-Type": "application/json"})
            if resp.status_code >= 500:
                last = LLMError(f"http_{resp.status_code}: {resp.text[:500]}")
            elif resp.status_code != 200:
                raise LLMError(f"http_{resp.status_code}: {resp.text[:500]}")
            else:
                data = resp.json()
                if not data.get("choices"):
                    raise LLMError(
                        "empty choices: "
                        + json.dumps(data, ensure_ascii=False)[:500])
                return data
        except (requests.RequestException, ValueError) as exc:
            last = LLMError(f"network: {exc}")
        if attempt < API_RETRIES:
            time.sleep(attempt + 1)
    raise last


def _parse_final(text):
    """{status, findings, unknowns} from the model's final message, or None."""
    if not isinstance(text, str):
        return None
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    findings = [f for f in data.get("findings") or [] if isinstance(f, dict)]
    unknowns = [u for u in data.get("unknowns") or [] if isinstance(u, dict)]
    status = data.get("status")
    return {"status": status if isinstance(status, str) and status else "REVIEW",
            "findings": findings, "unknowns": unknowns}


def _run_llm(case, group, model=None, api_key=None):
    """Run one case through the model with function calling."""
    model = model or DEFAULT_MODEL
    tools = TOOLS_BY_GROUP.get(group)  # the only group-dependent input
    case_id = case.get("case_id")
    tr = trace_mod.Trace(case_id=case_id)
    state = {"pim_missing": [], "renal_missing": [], "unresolved": []}
    case_for_model = {k: case.get(k) for k in ("case_id", "patient", "drugs")}
    messages = [
        {"role": "system", "content": _system_prompt()},
        {"role": "user", "content": json.dumps(case_for_model, ensure_ascii=False)},
    ]
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "calls": 0}
    transcript, tool_calls = [], []
    findings, unknowns, status, error = [], [], "AUTO", None
    final_text, n_tool_rounds, n_calls = "", 0, 0
    served = []

    def call(with_tools_flag=True):
        data = _chat(messages, tools if with_tools_flag else None, model, api_key)
        served.append(data.get("model"))  # what the API says answered
        u = data.get("usage") or {}
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            usage[key] += int(u.get(key) or 0)
        usage["calls"] += 1
        return data["choices"][0]["message"] or {}, u

    try:
        while True:
            msg, u = call()
            calls = msg.get("tool_calls") or []
            if not calls:
                final_text = msg.get("content") or ""
                break
            if n_tool_rounds >= MAX_TOOL_ROUNDS:
                status, error = "UNKNOWN", "tool_loop_exceeded"
                break
            n_tool_rounds += 1
            messages.append({"role": "assistant",
                             "content": msg.get("content") or "",
                             "tool_calls": calls})
            entry = {"round": n_tool_rounds, "tool_calls": [], "usage": u}
            for tc in calls:
                n_calls += 1
                fn = tc.get("function") or {}
                try:
                    arguments = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    arguments = {}
                content, record = dispatch_tool(
                    fn.get("name") or "", arguments, tr, state,
                    {"case_id": case_id, "n": n_calls, "round": n_tool_rounds})
                messages.append({"role": "tool", "tool_call_id": tc.get("id"),
                                 "content": content})
                entry["tool_calls"].append(record)
                tool_calls.append(record)
            transcript.append(entry)

        if error is None:
            parsed = _parse_final(final_text)
            if parsed is None:  # one format-repair round, tools disabled
                transcript.append({"round": n_tool_rounds + 1, "repair": True,
                                   "content": final_text})
                messages.append({"role": "assistant", "content": final_text})
                messages.append({"role": "user", "content":
                                 "上面的输出不是合法的 JSON 对象。请重新输出，"
                                 "且只输出一个 JSON 对象（status / findings / "
                                 "unknowns），不要代码围栏或任何其他文字。"})
                msg, _ = call(with_tools_flag=False)
                final_text = msg.get("content") or ""
                parsed = _parse_final(final_text)
            if parsed is None:
                status, error = "UNKNOWN", "bad_json"
            else:
                status, findings, unknowns = (parsed["status"],
                                              parsed["findings"], parsed["unknowns"])
    except LLMError as exc:
        status, error, findings, unknowns = "UNKNOWN", f"api_error: {exc}", [], []

    meta = {"runner": "llm", "case_id": case_id, "group": group,
            "n_drugs": len(case.get("drugs") or []), "facts": tr.facts,
            "model_view": tr.model_view(),
            "pim_missing_fields": state["pim_missing"],
            "renal_missing": state["renal_missing"],
            "unresolved": state["unresolved"], "defects": [],
            "model_name": served[-1] if served else model, "model_requested": model,
            "usage": usage, "tool_calls": tool_calls,
            "n_tool_rounds": n_tool_rounds, "error": error,
            "prompt_sha256": system_prompt_sha256(), "tools_visible": bool(tools),
            "transcript": transcript, "raw_text": final_text}
    return {"findings": findings, "unknowns": unknowns,
            "raw_text": final_text, "status": status, "meta": meta}


def run_case(case, group, runner="rule", mock_rate=0.3, seed=42,
             model=None, api_key=None):
    """Run one case through the selected runner."""
    if runner not in ("rule", "mock", "llm"):
        raise ValueError(f"unknown runner: {runner}")
    started = time.perf_counter()
    if runner == "llm":
        if api_key is None:
            api_key = load_api_key()
        if not api_key:
            raise SystemExit("缺少 DEEPSEEK_API_KEY（环境变量或项目根目录 .env）")
        out = _run_llm(case, group, model=model, api_key=api_key)
    else:
        out = _run_rule(case)
        out["meta"].update({"group": group, "model_name": None, "usage": None,
                            "tool_calls": [], "n_tool_rounds": 0, "error": None,
                            "prompt_sha256": system_prompt_sha256(),
                            "tools_visible": False, "transcript": []})
        if runner == "mock":
            rng = random.Random(f"{seed}|{case.get('case_id')}")
            _inject_defects(out, rng, mock_rate)
    out["meta"]["elapsed_ms"] = round((time.perf_counter() - started) * 1000)
    return out
