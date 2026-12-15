# -*- coding: utf-8 -*-
"""
application/pipeline/material.py —— 素材包阶段（S3-05）

- 模型按主题组织证据、指出冲突与缺口；程序校验 evidence_id 全部真实存在；
- 冲突不得被模型"解决"：status 强制 open，出现 resolved/closed 一律改回并记 issue
  （不允许无依据消解矛盾，材料缺什么如实列 gap）；
- 转载/重复来源由程序从来源登记直接生成（不占模型调用）。

素材包会送入提纲和写作提示，因此只保留已验证 id 与人类可读来源名；冲突即使
模型给出 resolved/closed 也会被强制保持 open 并留下 issue。
"""
from __future__ import annotations

from src.application.pipeline.model import MaterialPack, StageError
from src.application.pipeline.prompts import build_material_messages
from src.harness.model_gateway import model_call
from src.harness.structured import extract_json

def _bounded_list(value, limit, label, issues):
    if not isinstance(value, list):
        return []
    if len(value) > limit:
        issues.append({"severity": "warn", "code": "limit",
                       "message": f"{label}超过 {limit} 项，已截断"})
    return value[:limit]


def run_material_stage(llm, goal: str, evidence_items: list[dict],
                       labels: dict[str, str] | None = None) -> tuple[MaterialPack, list[dict]]:
    """返回 (素材包, issues)；模型输出结构非法抛 StageError。

    labels：source_id → 可读来源名；用于把证据列表渲染给模型，避免内部 id
    被抄进素材包 statement（Q3-01 第 2 批根因，见 prompts.format_evidence_block）。
    主题/要点/冲突都限量并做 id 校验；无效条目按 warn/error 记录后丢弃。最多
    尝试两次结构化解析，仍失败不留半成品。
    """
    from src.application.pipeline.prompts import format_evidence_block
    known = {item["evidence_id"] for item in evidence_items}
    block = format_evidence_block(evidence_items, labels)
    data = None
    raw = ""
    for attempt in (1, 2):
        messages = build_material_messages(goal, block)
        if attempt == 2:
            messages = messages[:1] + [{
                "role": "system",
                "content": "上一次输出无法解析为 JSON。这次只输出一个紧凑、完整的 JSON"
                           "对象（topics≤6、每主题 points≤6），不要围栏与解释。"}] \
                + messages[1:]
        reply = model_call(llm, messages,
                           purpose="material_pack", role="material",
                           disable_thinking=True)
        raw = reply.content or ""
        data = extract_json(raw)
        if data is not None:
            break
    issues: list[dict] = []
    if not data:
        raise StageError("material", "素材包输出不是合法 JSON 对象")
    topics = _bounded_list(data.get("topics"), 10, "素材主题", issues)
    pack = MaterialPack()
    for topic in topics:
        if not isinstance(topic, dict):
            issues.append({"severity": "warn", "code": "format",
                           "message": "素材主题不是对象，已跳过"})
            continue
        name = str(topic.get("name") or "").strip()[:80]
        points = []
        for point in _bounded_list(topic.get("points"), 8, "主题要点", issues):
            if not isinstance(point, dict):
                continue
            evidence_id = str(point.get("evidence_id") or "").strip()
            statement = str(point.get("statement") or "").strip()
            if evidence_id not in known:
                issues.append({"severity": "error", "code": "citation",
                               "message": "素材引用了不存在的证据，已丢弃"})
                continue
            if not statement or len(statement) > 60:
                issues.append({"severity": "warn", "code": "format",
                               "message": f"{evidence_id} 的陈述为空或超过 60 字符，已丢弃"})
                continue
            points.append({"evidence_id": evidence_id, "statement": statement})
        if name or points:
            pack.topics.append({"name": name or "（未命名主题）", "points": points})
    # 冲突：只允许 open（S3-05 无依据消解矛盾禁令）
    for conflict in _bounded_list(data.get("conflicts"), 5, "冲突", issues):
        if not isinstance(conflict, dict):
            continue
        statement = str(conflict.get("statement") or "").strip()[:120]
        raw_ids = _bounded_list(conflict.get("evidence_ids"), 8, "冲突证据", issues)
        ids = list(dict.fromkeys(x for x in raw_ids if isinstance(x, str)))
        if not statement or len(ids) < 2 or any(x not in known for x in ids):
            issues.append({"severity": "warn", "code": "format",
                           "message": "冲突条目缺少表述或证据 id 无效，已丢弃"})
            continue
        status = str(conflict.get("status") or "open").strip().lower()
        if status not in ("open",):
            issues.append({"severity": "error", "code": "conflict",
                           "message": f"模型试图无依据消解冲突 {ids}，已保留为 open"})
        pack.conflicts.append({"statement": statement, "evidence_ids": ids,
                               "status": "open"})
    for gap in _bounded_list(data.get("gaps"), 5, "缺口", issues):
        if not isinstance(gap, dict):
            continue
        question = str(gap.get("question") or "").strip()[:120]
        if question:
            pack.gaps.append({"question": question,
                              "missing": str(gap.get("missing") or "").strip()[:120]})
    return pack, issues


def fill_duplicates(pack: MaterialPack, sources_index: list[dict]) -> list[dict]:
    """从来源登记补重复/转载清单（S3-05：程序判定，不消耗模型调用）。

    Q3-01 第 2 批：duplicate_of 原本是内部 source_id（src_xxxx），渲染进素材包后
    被写进交付正文（o03「粘贴文本 2 与 src_010915e256 实质相同」）。现在统一换成
    可读来源名，交给模型的两侧都是人能看懂的名字。
    该函数只修改传入 pack 的 duplicates 字段并返回列表，不读正文、不调用模型。
    """
    labels = {}
    for record in sources_index:
        key = record.get("source_id") or ""
        labels[key] = record.get("display") or record.get("file_name") or "该来源"
    dupes = []
    for record in sources_index:
        if record.get("status") == "duplicate" and record.get("duplicate_of"):
            dupes.append({"display": record.get("display") or "该来源",
                          "duplicate_of": labels.get(record["duplicate_of"],
                                                     "同一来源的另一份材料")})
    pack.duplicates = dupes
    return dupes


def render_material(pack: MaterialPack) -> str:
    """把素材包渲染成人可读的 Markdown 检查点文本。

    开放冲突、缺口和重复来源分别成节；没有主题时也保留总标题，便于后续
    提纲阶段读取稳定的阶段产物。
    """
    lines = ["# 素材包", ""]
    for topic in pack.topics:
        lines.append(f"## {topic['name']}")
        if not topic["points"]:
            lines.append("- （该主题暂无已核实证据）")
        for point in topic["points"]:
            lines.append(f"- [{point['evidence_id']}] {point['statement']}")
        lines.append("")
    if pack.conflicts:
        lines.append("## 冲突（均为开放状态，未获新证据前不作裁决）")
        for conflict in pack.conflicts:
            lines.append(f"- {conflict['statement']}（证据："
                         f"{', '.join(conflict['evidence_ids'])}）")
        lines.append("")
    if pack.gaps:
        lines.append("## 待补问题（缺口）")
        for gap in pack.gaps:
            tail = f"——缺少：{gap['missing']}" if gap.get("missing") else ""
            lines.append(f"- {gap['question']}{tail}")
        lines.append("")
    if pack.duplicates:
        lines.append("## 重复来源（转载按同一份证据处理）")
        for dup in pack.duplicates:
            lines.append(f"- {dup['display']} 与 {dup['duplicate_of']} 实质相同")
        lines.append("")
    return "\n".join(lines)
