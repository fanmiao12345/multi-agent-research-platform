# -*- coding: utf-8 -*-
"""
harness/skills/router.py —— Skill Routing（步骤 52）

两级路由：BM25 Recall（recall.py）→ LLM Rerank → Skill Injection。
路由决策可观测：记录 candidates（含分数）、最终选择与理由（供 Trace/Eval）。
真实模式必须经 LLM 二次判断；LLM 失败、拒绝或输出非法时不启用技能。
Mock/离线路径仍取 recall 第一名，保证离线测试与演示不依赖网络。

架构位置：上游是 runtime/agent_runtime（任务开始时问"该用哪个技能"），
下游是 context 注入（inject() 产物进 system 提示词）与 lifecycle
（选中即 activate）。route() 返回 dict 而非裸技能名，就是把"候选与
理由"一并留给 Trace/Eval——路由质量是可评测对象，不只是内部细节。

失败边界：
    普通调用异常      → 不启用技能（skill=None），不静默回退召回第一
    输出非法/未知技能 → 不启用技能
    NO_SKILL          → 不启用技能
    BudgetStop        → 原样上抛，不能把预算熔断当普通失败吞掉
"""

from __future__ import annotations

from functools import partial
import time
from src.harness.model_gateway import model_call, BudgetStop

# 统一走 model_gateway 出口调模型：purpose/role 标记为 rerank，预算
# 分账与 Trace 才能把"路由用的小调用"与主对话分开统计
call_model = partial(model_call, purpose="rerank", role="rerank")

import re

from src.harness.skills.recall import recall
from src.harness.skills.registry import SkillRegistry

# 路由器提示词契约：只许输出 USE_SKILL:名字 或 NO_SKILL 一行，一次只
# 选一个——输出格式收得越窄，下方正则解析越可靠
ROUTER_SYSTEM = """你是技能路由器。根据用户问题，从候选技能里选一个最合适的启用。

规则：
1. 只从候选技能里选；都不合适就回答 NO_SKILL；
2. 某技能 description 与用户请求明显匹配且能帮上忙才选；
3. 一次只选一个。

只输出一行：USE_SKILL:技能名   或   NO_SKILL"""


def _candidate_lines(cands: list[dict]) -> str:
    """把候选列表拼成 "- 名字（候选分 N）" 多行文本（展示辅助）。

    当前只用名字与候选分，作为简洁的调试展示。
    """
    return "\n".join(f"- {c['name']}（候选分 {c['score']}）" for c in cands)


def route(registry: SkillRegistry, llm, question: str, top_k: int = 5,
          *, allow_llm: bool = True) -> dict:
    """两级路由主入口：recall 出候选 → 按需 LLM rerank 定夺。

    参数：
        registry  技能注册表（recall 打分与 rerank 查描述都要用它）
        llm       模型网关客户端；Mock/离线模式下不真正调模型
        question  用户任务文本
        top_k     送入 rerank 的候选数上限
        allow_llm：默认 True。真实模式必须走 LLM 二次判断；False 仅允许
                  显式用于离线/规则实验，真实模型传入 False 会直接报错
    返回：{"skill": 名字或 None, "candidates": [...], "reason": 文案}。
    真实 rerank 另带 ``_usage``/``_latency`` 供 Runtime 记入本次 usage。
    失败模式：真实 rerank 普通异常或非法输出均返回 skill=None（失败关闭，
    不回退召回第一）；仅 BudgetStop 原样上抛。
    """
    cands = recall(registry, question, top_k=top_k)
    if not cands:
        return {"skill": None, "candidates": [], "reason": "召回为空"}

    real_mode = getattr(llm, "run_mode", "") == "real"
    if real_mode and not allow_llm:
        raise ValueError("真实模式禁止关闭技能 LLM 二次判断")

    # 仅显式关闭或非真实适配器走确定性规则；真实模型必须经过下面的
    # LLM rerank，BM25 排名只负责提供候选，不直接决定是否启用。
    if not allow_llm or not real_mode:
        chosen = cands[0]
        return {"skill": chosen["name"],
                "candidates": cands,
                "reason": "召回命中词: " + "、".join(chosen["matched"][:5])}

    # ---- 段落意图：真 rerank——把候选元数据交给模型按契约选一个 ----
    # 候选行带 description/triggers/allowed_tools：路由模型据此同时判断
    # 适用场景与权限边界，避免只看名字误选。
    skill_lines = "\n".join(
        f"- {c['name']}：{skill.description}"
        f"；triggers={','.join(skill.triggers) or '无'}"
        f"；allowed_tools={','.join(skill.allowed_tools) or '无'}"
        for c in cands
        for skill in [registry.get(c["name"])]
        if skill is not None
    )
    t0 = time.perf_counter()
    try:
        reply = call_model(llm, [
            {"role": "system", "content": ROUTER_SYSTEM + "\n\n候选技能：\n" + skill_lines},
            {"role": "user", "content": question}],
            disable_thinking=True)
        text = reply.content or ""
    except BudgetStop:
        raise
    except Exception as exc:  # noqa: BLE001 —— 失败关闭，不回退规则第一名
        return {"skill": None, "candidates": cands,
                "reason": f"rerank 调用失败，不启用技能：{type(exc).__name__}",
                "_error": exc,
                "_usage": {}, "_latency": time.perf_counter() - t0}

    latency = time.perf_counter() - t0
    # ---- 段落意图：严格解析模型回复，失败关闭 ----
    # 只接受整行 USE_SKILL:候选名 或 NO_SKILL；解释文字里夹带技能名不再
    # 被宽松匹配误判。选择还必须属于本次 BM25 候选集，防止越候选幻觉。
    clean = text.strip()
    if clean == "NO_SKILL":
        return {"skill": None, "candidates": cands, "reason": "rerank 判定 NO_SKILL",
                "_usage": reply.usage or {}, "_latency": latency}
    m = re.fullmatch(r"USE_SKILL\s*[:：]\s*([A-Za-z0-9_-]+)", clean)
    candidate_names = {c["name"] for c in cands}
    if m and m.group(1) in candidate_names:
        return {"skill": m.group(1), "candidates": cands,
                "reason": "rerank 选择: " + m.group(1),
                "_usage": reply.usage or {}, "_latency": latency}
    return {"skill": None, "candidates": cands,
            "reason": "rerank 输出非法或选择了候选集外技能，不启用技能",
            "_usage": reply.usage or {}, "_latency": latency}


def inject(skill, level: str = "fullcontent") -> str:
    """把命中技能拼成可注入上下文的 system 片段（Skill Injection）。

    三层渐进式加载的前两层：
    - metadata     —— 只有名字+描述（召回/路由阶段可用，几乎不占 token）
    - fullcontent  —— 元数据 + 正文指令（命中后才用，默认值，行为同旧版）
    references 第三层不在这里拼：大块资料按需 registry.load_reference() 读取。

    参数：skill 为 Skill 对象；level 取 LEVEL_METADATA / LEVEL_FULLCONTENT。
    返回：以两个换行开头的文本块，调用方直接拼进 system 提示词。
    失败模式：未知 level 抛 ValueError——层级拼写错误应在开发期暴露，
    而不是被静默当成 fullcontent。
    """
    from src.harness.skills.types import LEVEL_FULLCONTENT, LEVEL_METADATA
    if level == LEVEL_METADATA:
        return f"\n\n[技能元数据：{skill.name}]（{skill.description}）"
    if level != LEVEL_FULLCONTENT:
        raise ValueError(f"未知加载层级 {level}（可用：metadata / fullcontent）")
    # "仅在本任务遵循以下说明"是作用域提示：指令只在本次任务内生效，
    # 提醒模型不要把技能说明泛化成全局行为
    return (f"\n\n[已启用技能：{skill.name}]（{skill.description}）\n"
            f"仅在本任务遵循以下说明：\n{skill.instructions}")
