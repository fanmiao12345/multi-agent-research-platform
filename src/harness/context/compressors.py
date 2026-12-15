# -*- coding: utf-8 -*-
"""
harness/context/compressors.py —— Context Compression（DEV_PLAN E4 / 步骤 58-61）

- trim_messages：消息修剪（保留 system + 最近 N 条）
- summarize_head：给"被剪掉"的老消息做滚动摘要（可选 LLM，Mock 用规则版）
- summarize_artifact / summarize_text：工件/长文本的轻量摘要
（工具结果压缩已由 tools/result_processor 承担：此处引用其语义）

实现要点：压缩必须可解释（摘要与原文本同时可见，绝不静默丢信息）。

架构位置与数据流：
- 上游：builder.compose_context（修剪对话历史）、各 Agent 节点（摘要旧观察）。
- 下游：summarize_head 在有 llm 时经 model_gateway 发一次 purpose="summary"
  的模型调用；规则版路径完全本地、零依赖，测试/离线环境走这条路。
- 双轨设计（LLM 版 + 规则版）是本模块的核心取舍：LLM 摘要质量高但要花钱、
  可能失败；规则版质量有限但确定性、零成本。规则版永远是兜底，绝不缺位。
"""

from __future__ import annotations

from functools import partial
from src.harness.model_gateway import model_call, BudgetStop

# 统一的摘要模型调用入口：固定 purpose/role 标签，网关可据此单独限流/统计
# （摘要调用是"二等公民"，预算紧张时优先被 BudgetStop 牺牲的正是它们）
call_model = partial(model_call, purpose="summary", role="summary")


def trim_messages(messages: list[dict], keep_last: int = 8) -> list[dict]:
    """保留 system 和历史尾部，仅保留请求与结果完全配对的工具调用。"""
    kept = [msg for msg in messages if msg.get("role") == "system"]
    if keep_last <= 0:
        return kept
    tail = [msg for msg in messages if msg.get("role") != "system"][-keep_last:]
    index = 0
    while index < len(tail):
        msg = tail[index]
        index += 1
        role = msg.get("role")
        if role == "tool":
            continue
        calls = msg.get("tool_calls") if role == "assistant" else None
        if not calls:
            kept.append(msg)
            continue
        start = index
        while index < len(tail) and tail[index].get("role") == "tool":
            index += 1
        results = tail[start:index]
        call_ids = {call.get("id") for call in calls}
        result_ids = {result.get("tool_call_id") for result in results}
        if (None not in call_ids and "" not in call_ids
                and len(calls) == len(results) == len(call_ids) and call_ids == result_ids):
            kept.extend([msg, *results])
    return kept


def summarize_head(messages: list[dict], dropped: list[dict], llm=None,
                   max_head_chars: int = 600) -> str:
    """把被 drop 的老消息压缩成一段摘要。llm=None → 规则版抽取。

    参数：dropped 是被 trim_messages 剪掉的老消息；messages 是剩余消息
    （当前实现未使用，保留参数形状以便滚动摘要接入调用方状态）。
    失败模式：LLM 调用抛 BudgetStop 时原样上抛——预算熔断必须让上层知道，
    静默降级会掩盖资源耗尽；其它异常吞掉并降级到规则版（摘要失败不是错误，
    拿到低质量摘要也比丢历史强）。
    """
    if llm is not None:
        # ---- LLM 版：把 dropped 前 20 条、每条截 200 字符喂给摘要模型 ----
        # 20 条 × 200 字符是摘要 prompt 自身的成本护栏：被压缩的内容本身
        # 也不能无限长，否则"压缩"反而成为新的预算漏洞
        prompt = ("请把下面的历史对话压缩成一段中文摘要（保留：主题、关键决定、"
                  "未完成事项、用户偏好），不要超过 300 字。\n\n" +
                  "\n".join(f"{m.get('role')}: {str(m.get('content'))[:200]}"
                            for m in dropped[:20]))
        try:
            reply = call_model(llm, [{"role": "user", "content": prompt}])
            return (reply.content or "").strip()
        except BudgetStop:
            raise
        except Exception:  # noqa: BLE001 —— 压缩失败走规则版
            pass
    # ---- 规则版兜底：逐条取前 80 字符拼接，硬截到 max_head_chars ----
    text = "；".join(str(m.get("content"))[:80] for m in dropped if m.get("content"))
    return f"[历史摘要] {text[:max_head_chars]}"


def summarize_text(text: str, max_chars: int = 800) -> str:
    """规则版文本摘要：保留首段 + 关键句（含数字/问号/结论词的句子）。

    启发式依据：研究类文本里数字（数据/年份）、问号（开放问题）、"结论/综上"
    前缀（结论句）承载绝大部分信息密度。空输入返回空串；总长硬截 max_chars。
    """
    paragraphs = [p.strip() for p in (text or "").splitlines() if p.strip()]
    if not paragraphs:
        return ""
    head = paragraphs[0]  # 首段默认保留：标题/主题句几乎总在这里
    key = []
    for p in paragraphs[1:]:
        if any(ch.isdigit() for ch in p) or "?" in p or "？" in p or p.startswith(("结论", "综上")):
            key.append(p)
        if len("\n".join(key)) > max_chars:
            break  # 关键句攒够即停，不扫完全文（长文档下省时间）
    return (head + ("\n" + "\n".join(key) if key else ""))[:max_chars]
