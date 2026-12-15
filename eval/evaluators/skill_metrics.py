# -*- coding: utf-8 -*-
"""
eval/evaluators/skill_metrics.py —— Skill Eval（DEV_PLAN D9 / 步骤 53）

按 kind 分组统计路由正确率：
- positive：期望命中该技能（route.skill == skill）
- negative：期望不命中（skill 为 None）
- confusion：两技能都像，按 label 判定（命中 label 视为正确）

Mock 大脑下是“recall@1 正确率”；真实模型下是“rerank 正确率”。
"""

from __future__ import annotations

import json
from pathlib import Path

from src.harness.skills.registry import SkillRegistry

CASES_PATH = Path(__file__).resolve().parent.parent / "datasets" / "skill_cases_v1.json"


def load_cases() -> list[dict]:
    """读取技能路由评测案例的 cases 数组。"""
    return json.loads(CASES_PATH.read_text(encoding="utf-8"))["cases"]


def evaluate(registry: SkillRegistry, llm, cases: list[dict] | None = None) -> dict:
    """按 positive/negative/confusion 统计技能路由正确率。

    每个案例调用真实 ``route`` 决策，并记录 expected/got/ok 和截断原因。
    分组准确率只在组内有案例时计算；overall 汇总所有案例。Mock 与真实模型
    共用本函数，报告中的大脑类型由上游记录，不能把 recall@1 当真实语义质量。
    """
    from src.harness.skills.recall import recall
    from src.harness.skills.router import route

    cases = cases or load_cases()
    rows = []
    stats = {}
    candidate_hits = {"top5": 0, "all_ranked": 0}
    expected_total = rerank_calls = 0
    rerank_time = 0.0
    rerank_tokens = 0
    for case in cases:
        decision = route(registry, llm, case["question"])
        got = decision["skill"]
        kind = case["kind"]
        if case["skill"]:
            expected_total += 1
            candidate_hits["top5"] += int(any(entry["name"] == case["skill"]
                                               for entry in decision["candidates"]))
            candidate_hits["all_ranked"] += int(any(entry["name"] == case["skill"]
                for entry in recall(registry, case["question"], top_k=len(registry.list()))))
        if "_latency" in decision:
            rerank_calls += 1
            rerank_time += decision["_latency"]
            usage = decision.get("_usage") or {}
            rerank_tokens += (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0)
        if kind == "positive":
            ok = got == case["skill"]
        elif kind == "negative":
            ok = got is None
        else:  # confusion
            ok = got == case["skill"]
        rows.append({"id": case["id"], "kind": kind, "expected": case["skill"],
                     "got": got, "ok": ok, "reason": decision["reason"][:60]})
        stats.setdefault(kind, {"total": 0, "ok": 0})
        stats[kind]["total"] += 1
        stats[kind]["ok"] += int(ok)

    out = {}
    for kind, v in stats.items():
        out[kind] = {**v, "accuracy": v["ok"] / v["total"] if v["total"] else None}
    total = sum(v["total"] for v in stats.values())
    ok_all = sum(v["ok"] for v in stats.values())
    out["overall"] = {"total": total, "ok": ok_all,
                      "accuracy": ok_all / total if total else None}
    out["rows"] = rows
    out["candidate_recall"] = {"labeled": expected_total, **{
        name: count / expected_total if expected_total else None for name, count in candidate_hits.items()}}
    out["rerank"] = {"calls": rerank_calls, "elapsed_seconds": round(rerank_time, 3),
                     "reported_tokens": rerank_tokens}
    return out
