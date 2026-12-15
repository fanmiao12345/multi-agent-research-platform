# -*- coding: utf-8 -*-
"""真实模式技能路由：BM25 只召回候选，LLM 必须完成二次判断。"""

import json

import pytest

from config.settings import Settings
from src.application.request import TaskRequest
from src.harness.runtime.agent_runtime import AgentRuntime
from src.harness.runtime.run_context import RuntimeContext
from src.harness.model_gateway import JobLedger, job_scope
from src.harness.skills.registry import SkillRegistry
from src.harness.skills.router import route
from src.llm.base import ChatResult


class SequencedRealLLM:
    """按顺序返回真实模式回复；异常元素原样抛出，供失败关闭测试。"""

    model_name = "deepseek-chat"
    run_mode = "real"
    provider = "stub"

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def chat(self, messages, tools=None):
        self.calls.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return ChatResult(content=reply, usage={"prompt_tokens": 10,
                                                "completion_tokens": 2})


def _joined(messages):
    return "\n".join(str(item.get("content") or "") for item in messages)


def test_real_router_must_call_llm_and_accepts_non_first_candidate():
    """真实模式必须调用 rerank，并尊重模型在候选中的最终选择。"""
    llm = SequencedRealLLM(["USE_SKILL:survey-design"])
    decision = route(SkillRegistry(), llm, "调研资料研究写作报告", top_k=5)

    assert len(llm.calls) == 1
    assert decision["candidates"][0]["name"] == "deep-dive"
    assert decision["skill"] == "survey-design"
    prompt = _joined(llm.calls[0])
    assert "triggers=" in prompt and "allowed_tools=" in prompt
    assert decision["_usage"]["prompt_tokens"] == 10


@pytest.mark.parametrize("reply", [
    "NO_SKILL",
    "USE_SKILL:deep-dive",       # 真实存在，但不在数学查询候选集中
    "我建议 quick-math",          # 解释文字不能宽松触发选择
    RuntimeError("router down"),  # 模型调用失败不回退 recall 第一名
])
def test_real_router_fails_closed_without_valid_model_approval(reply):
    """拒绝、越候选、格式非法或调用异常都不得自动启用技能。"""
    llm = SequencedRealLLM([reply])
    decision = route(SkillRegistry(), llm, "帮我计算 27*43")

    assert decision["skill"] is None
    assert len(llm.calls) == 1


def test_real_mode_rejects_explicit_rule_only_bypass():
    """真实模型调用方不能用 allow_llm=False 静默绕过二次判断。"""
    with pytest.raises(ValueError, match="二次判断"):
        route(SkillRegistry(), SequencedRealLLM([]), "计算 6*7", allow_llm=False)


def test_runtime_reranks_before_task_and_records_usage(tmp_path):
    """Runtime 在真实任务前先 rerank，并把两次调用都记入该 run。"""
    llm = SequencedRealLLM(["USE_SKILL:quick-math", "完成"])
    runtime = AgentRuntime(llm, settings=Settings(workspace_dir=tmp_path))
    ctx = RuntimeContext.from_settings(
        runtime.settings, memory_enabled=False, knowledge_enabled=False)

    outcome = runtime.run_task("计算 6*7", context=ctx)

    assert outcome.final_text == "完成"
    assert len(llm.calls) == 2
    assert "你是技能路由器" in _joined(llm.calls[0])
    assert "已启用技能：quick-math" in _joined(llm.calls[1])
    run_dir = tmp_path / outcome.run_id
    usage = json.loads((run_dir / "usage.json").read_text(encoding="utf-8"))
    context = json.loads((run_dir / "context.json").read_text(encoding="utf-8"))
    assert usage["llm_calls"] == 2
    assert context["skill"]["skill"] == "quick-math"
    assert "_usage" not in context["skill"] and "_error" not in context["skill"]


def test_runtime_no_skill_decision_does_not_inject_skill(tmp_path):
    """LLM 返回 NO_SKILL 时即使 BM25 有候选，主任务也不注入技能。"""
    llm = SequencedRealLLM(["NO_SKILL", "完成"])
    runtime = AgentRuntime(llm, settings=Settings(workspace_dir=tmp_path))
    ctx = RuntimeContext.from_settings(
        runtime.settings, memory_enabled=False, knowledge_enabled=False)

    outcome = runtime.run_task("计算 6*7", context=ctx)

    assert outcome.final_text == "完成"
    assert len(llm.calls) == 2
    assert "已启用技能" not in _joined(llm.calls[1])


def test_runtime_router_error_fails_run_without_main_model_call(tmp_path):
    """rerank 异常必须失败关闭，既不能回退规则第一名，也不能继续主任务。"""
    llm = SequencedRealLLM([RuntimeError("router exploded"), "不应调用"])
    runtime = AgentRuntime(llm, settings=Settings(workspace_dir=tmp_path))
    ctx = RuntimeContext.from_settings(
        runtime.settings, memory_enabled=False, knowledge_enabled=False)

    with pytest.raises(RuntimeError, match="router exploded"):
        runtime.run_task("计算 6*7", context=ctx)

    assert len(llm.calls) == 1
    run_dir = next(path for path in tmp_path.iterdir() if path.is_dir())
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert run["status"] == "failed"


def test_root_zero_budget_blocks_rerank_and_finishes_run(tmp_path):
    """真实 rerank 受根账本约束；零预算时不发请求且 Run 仍落取消终态。"""
    llm = SequencedRealLLM(["不应调用"])
    ledger = JobLedger(tmp_path / "job", TaskRequest("计算 6*7", mode="real",
                                                     max_cost=0))
    runtime = AgentRuntime(llm, settings=Settings(workspace_dir=tmp_path))
    ctx = RuntimeContext.from_settings(
        runtime.settings, memory_enabled=False, knowledge_enabled=False)

    with job_scope(ledger):
        outcome = runtime.run_task("计算 6*7", context=ctx)

    assert outcome.termination_reason == "budget_exceeded"
    assert len(llm.calls) == 0 and ledger.calls == []
