# -*- coding: utf-8 -*-
"""D4：Context Builder、Skill、Memory/Knowledge、Handoff 与 Thread 短期记忆接线。

集成用例通过捕获模型请求验证真正发给模型的内容和工具白名单，覆盖技能不得
提权、显式记忆可删除、线程历史和记忆关闭边界。所有模型调用都是离线桩。
"""
import json

from config.settings import Settings
from src.harness.memory.long_term import LongTermStore
from src.harness.runtime.agent_runtime import AgentRuntime
from src.harness.runtime.run_context import RuntimeContext
from src.llm.base import ChatResult


class CaptureLLM:
    """记录每次消息/工具列表并返回固定文本的捕获型 LLM。"""
    model_name = "mock-rule-v1"
    run_mode = "mock"
    provider = "stub"

    def __init__(self, content="完成"):
        """初始化返回文本与调用记录。"""
        self.content = content
        self.calls = []

    def chat(self, messages, tools=None):
        """保存请求快照并返回 ChatResult。"""
        self.calls.append({"messages": messages, "tools": tools or []})
        return ChatResult(content=self.content, usage={})


def _joined(call):
    """把一次捕获请求的所有消息正文拼成便于断言的文本。"""
    return "\n".join(str(m.get("content") or "") for m in call["messages"])


def test_context_builder_skill_memory_knowledge_and_handoff(tmp_path):
    """上下文应同时注入命中的技能、记忆、知识证据和交接卡。"""
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    (knowledge / "接口.md").write_text(
        "---\n"
        "topic: interface-contract\n"
        "authority: canonical\n"
        "version: 1\n"
        "updated_at: 2026-12-15\n"
        "expires_at: 2027-12-15\n"
        "---\n"
        "OpenAI 兼容接口 base url 使用项目配置。", encoding="utf-8")
    memory = LongTermStore(tmp_path / "memory.json")
    memory.remember("semantic", "用户偏好中文输出", source="user:explicit")
    llm = CaptureLLM()
    runtime = AgentRuntime(
        llm, settings=Settings(workspace_dir=tmp_path), memory_store=memory,
        knowledge_root=knowledge)
    ctx = RuntimeContext.from_settings(
        runtime.settings, permissions=frozenset({"calculator"}),
        handoff_text="交接卡：只使用已授权资料。")
    outcome = runtime.run_task(
        "帮我计算 6*7，并用中文说明 OpenAI 兼容接口 base url",
        context=ctx, system_extra="不要泄露内部上下文。")

    call = llm.calls[0]
    text = _joined(call)
    assert "[skill]" in text and "quick-math" in text
    assert "[memory]" in text and "用户偏好中文输出" in text
    assert "[evidence]" in text and "OpenAI 兼容接口" in text
    assert "当前任务要求与直接资料优先" in text
    assert "canonical v1，2026-12-15" in text
    assert "[handoff]" in text and "交接卡" in text
    assert call["tools"] and [t["function"]["name"] for t in call["tools"]] == ["calculator"]
    record = json.loads((tmp_path / outcome.run_id / "context.json")
                        .read_text(encoding="utf-8"))
    assert record["skill"]["skill"] == "quick-math"
    assert record["records"][0]["stats"]["total_estimated"] > 0
    assert record["knowledge_governance"][0]["authority"] == "canonical"


def test_skill_cannot_elevate_permissions(tmp_path):
    """技能只能使用已有工具权限，不能自行扩大白名单。"""
    llm = CaptureLLM()
    runtime = AgentRuntime(llm, settings=Settings(workspace_dir=tmp_path))
    ctx = RuntimeContext.from_settings(
        runtime.settings, permissions=frozenset({"current_time"}))
    runtime.run_task("帮我计算 6*7", context=ctx)
    assert llm.calls[0]["tools"] == []


def test_explicit_memory_can_be_viewed_and_deleted(tmp_path):
    """用户明确要求记住的内容应可查看并删除。"""
    memory = LongTermStore(tmp_path / "memory.json")
    runtime = AgentRuntime(
        CaptureLLM(), settings=Settings(workspace_dir=tmp_path), memory_store=memory)
    runtime.run_task("请记住：我偏好中文输出")
    records = memory.list()
    assert len(records) == 1 and "中文输出" in records[0].content
    assert records[0].source.startswith("explicit:")
    assert memory.forget(records[0].id) is True
    assert memory.list() == []


def test_thread_checkpointer_keeps_short_term_history(tmp_path):
    """同一 thread_id 的第二轮请求应包含前一轮短期历史。"""
    llm = CaptureLLM()
    runtime = AgentRuntime(llm, settings=Settings(workspace_dir=tmp_path))
    ctx = RuntimeContext.from_settings(runtime.settings, thread_id="thread-d4")
    runtime.run_task("第一轮：记住当前讨论主题是星桥项目", context=ctx)
    runtime.run_task("第二轮：继续说明", context=ctx)
    second = _joined(llm.calls[-1])
    assert "第一轮" in second and "第二轮" in second


def test_disabled_memory_does_not_write_or_retrieve(tmp_path):
    """关闭记忆时不得读取旧记录或写入新记录。"""
    memory = LongTermStore(tmp_path / "memory.json")
    memory.remember("semantic", "LEGACY_MEMORY_ONLY")
    llm = CaptureLLM()
    runtime = AgentRuntime(
        llm, settings=Settings(workspace_dir=tmp_path), memory_store=memory)
    ctx = RuntimeContext.from_settings(runtime.settings, memory_enabled=False)
    runtime.run_task("请记住：我偏好中文输出；继续用旧偏好", context=ctx)
    assert len(memory.list()) == 1
    assert "LEGACY_MEMORY_ONLY" not in _joined(llm.calls[0])
