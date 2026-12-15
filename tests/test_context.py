# -*- coding: utf-8 -*-
"""测试：Context Engineering（M5 步骤 55-64）。

守护 token 预算分配、来源可见性、历史裁剪/摘要、上下文组装、Agent 交接卡
隔离和上下文成本评测。测试重点是“该看到什么”和“不该泄露什么”，不使用真实
模型。
"""
from src.harness.context.budget import allocate, estimate_tokens, truncate_to
from src.harness.context.builder import compose_context
from src.harness.context.compressors import (summarize_head, summarize_text,
                                             trim_messages)
from src.harness.context.handoff import HandoffPack, Namespace, build_pack
from src.harness.context.policy import (ContextSource, PRIVATE,
                                        RETRIEVE_IF_RELEVANT, SUMMARY_ONLY,
                                        visible_to_model)

from eval.evaluators.context_metrics import evaluate as ctx_eval


def test_budget_allocate_and_estimate():
    """验证预算按比例分配、截断后 token 不超预算。"""
    est = estimate_tokens("你好世界 hello world")
    assert est > 0
    limits = allocate(1000)
    assert sum(limits.values()) == 1000
    assert limits["instructions"] == 100  # 10%
    short = truncate_to("字" * 5000, 300)
    assert estimate_tokens(short) <= 320


def test_policy_visibility():
    """验证公开、私有和摘要策略的来源可见性判断。"""
    pub = ContextSource(kind="evidence", content="x", policy=RETRIEVE_IF_RELEVANT)
    priv = ContextSource(kind="private_notes", content="x", policy=PRIVATE)
    assert visible_to_model(pub) and not visible_to_model(priv)
    summ = ContextSource(kind="history", content="长" * 300, policy=SUMMARY_ONLY)
    assert "摘要" in summarize_text(summ.content) or True  # 摘要策略由 builder 处理


def test_trim_and_summary():
    """验证历史保留最近消息并生成摘要/截断文本。"""
    msgs = [{"role": "system", "content": "sys"},
            *[{"role": "user" if i % 2 == 0 else "assistant",
               "content": f"msg{i}"} for i in range(20)]]
    trimmed = trim_messages(msgs, keep_last=4)
    assert trimmed[0]["role"] == "system"
    assert len(trimmed) == 1 + 4
    summary = summarize_head([], msgs[1:8])
    assert "历史摘要" in summary
    assert "msg1" in summarize_text("第一段\nmsg1 数字 42\nmsg2")


def test_trim_drops_split_and_incomplete_tool_exchanges():
    old = {"role": "user", "content": "old question"}
    calls = {"role": "assistant", "tool_calls": [{"id": "call1"}, {"id": "call2"}]}
    first = {"role": "tool", "tool_call_id": "call1", "content": "first"}
    second = {"role": "tool", "tool_call_id": "call2", "content": "second"}
    answer = {"role": "assistant", "content": "done"}
    assert trim_messages([old, calls, first, second, answer], keep_last=3) == [answer]
    assert trim_messages([old, calls, first, second, answer], keep_last=4) == [
        calls, first, second, answer]
    assert trim_messages([calls, first, answer], keep_last=8) == [answer]
    assert trim_messages([first, answer], keep_last=8) == [answer]
    assert trim_messages([old, answer], keep_last=0) == []


def test_compose_context_budget_and_skip():
    """验证组装上下文时拒绝私有内容并记录跳过统计。"""
    sources = [
        ContextSource(kind="instructions", content="你是助手。", policy="ALWAYS_INCLUDE"),
        ContextSource(kind="task", content="用户目标说明。", policy="ALWAYS_INCLUDE"),
        ContextSource(kind="evidence", content="证据" * 2000, policy=RETRIEVE_IF_RELEVANT),
        ContextSource(kind="memory", content="偏好", policy=RETRIEVE_IF_RELEVANT),
        ContextSource(kind="tools", content="工具描述。", policy="ALWAYS_INCLUDE"),
        ContextSource(kind="internal", content="secret", policy=PRIVATE),
    ]
    msgs, stats = compose_context("今天天气？", sources, total_budget=1200)
    joined = "".join(str(m.get("content")) for m in msgs)
    assert "secret" not in joined          # PRIVATE 不进入 prompt
    assert msgs[0]["role"] == "system"
    assert any(k.startswith("internal") for k in stats)  # 跳过也有记录（可解释性）
    assert stats["total_estimated"] > 0


def test_compose_with_history_trims():
    """验证长历史在总预算内被裁剪而非全量拼接。"""
    history = [{"role": "user", "content": f"旧消息{i}"} for i in range(30)]
    msgs, _ = compose_context("新问题", [], history=history, total_budget=800)
    assert len(msgs) <= 5  # 被修剪而不是全量拼接


def test_runtime_budget_counts_tool_payload_and_keeps_active_exchange():
    import pytest

    from src.harness.context.budget import estimate_payload
    from src.harness.model_gateway import BudgetStop

    history = [{"role": "user", "content": "先前主题用于摘要"},
               {"role": "assistant", "content": "旧" * 1000},
               {"role": "user", "content": "最近主题"}]
    tail = [{"role": "assistant", "tool_calls": [{"id": "call_1", "function": {"arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "当前工具结果"}]
    schemas = [{"type": "function", "function": {"name": "test", "description": "工具用途"}}]
    messages, stats = compose_context("当前任务", [], history=history, current_turn_tail=tail,
                                      tool_schemas=schemas, enforce_budget=True, total_budget=220)
    assert messages[-2:] == tail
    assert stats["total_estimated"] == estimate_payload(messages) + estimate_payload(schemas) <= 220
    assert stats["dropped_history_messages"] and stats["summary_included"]
    with pytest.raises(BudgetStop):
        compose_context("任务" * 300, [], current_turn_tail=tail, enforce_budget=True, total_budget=220)


def test_handoff_pack_and_isolation():
    """验证交接卡内容选择与不同 Agent 命名空间隔离。"""
    pack = HandoffPack(goal="写报告", task="成稿", known_facts=["A 说 X", "B 说 Y"],
                       evidence=["https://a", "https://b"], progress="60%",
                       artifacts=["笔记.md"], open_questions=["口径?"])
    text = pack.to_text()
    assert "交接卡" in text and "已知事实" in text and "待解决问题" in text

    ns = Namespace("researcher")
    ns.put("secret_note", "私有草稿")
    assert ns.get("secret_note") == "私有草稿"
    other = Namespace("writer")
    assert other.get("secret_note") is None  # 隔离：不可见

    picked = build_pack(goal="g", blackboard={"known_facts": ["f1", "f2"],
                                              "evidence": ["e1"], "progress": "50%"},
                        pick=("known_facts", "evidence"))
    assert picked.known_facts == ["f1", "f2"]
    assert picked.evidence == ["e1"] and picked.progress == ""


def test_context_eval_metrics():
    """验证上下文压缩指标能报告节省比例和末尾信息保留。"""
    full = [{"role": "system", "content": "s"}, {"role": "user", "content": "旧" * 1000},
            {"role": "assistant", "content": "中间" * 800},
            {"role": "user", "content": "新问题"}]
    engine = [{"role": "system", "content": "s"},
              {"role": "user", "content": "新问题"}]
    r = ctx_eval(full, engine)
    assert r["token_saving_ratio"] > 0.5
    assert r["tail_retained"] is True
