"""主流程回归：失败收尾、预算、恢复与工具执行边界（全离线）。

这些测试守护 Runtime 终态和用量事实：异常/回调失败也必须写 run_end，预算
未知时失败关闭，取消/超时不重试副作用工具，计划写入保持上一版本。测试仅用
临时目录和桩模型，不发送网络请求。
"""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from src.harness.durable import load_plan, resume_plan, save_plan
from src.harness.planning.task import Plan, Task
from src.harness.runtime.agent_runtime import AgentRuntime
from src.harness.runtime.run_context import RuntimeContext
from src.harness.tools.executor import ToolExecutor
from src.harness.tools.registry import ToolRegistry, ToolSpec
from src.llm.base import ChatResult, ToolCall


class Brain:
    """按预设回复序列返回结果的测试 LLM。"""
    model_name = "deepseek-chat"

    def __init__(self, replies):
        """保存回复迭代器并初始化调用计数。"""
        self.replies = iter(replies)
        self.calls = 0
        self.requests = []

    def chat(self, messages, tools=None):
        """消费下一条回复；异常对象会被原样抛出。"""
        self.calls += 1
        self.requests.append(messages)
        reply = next(self.replies)
        if isinstance(reply, BaseException):
            raise reply
        return reply


def answer(text="final answer"):
    """构造带固定用量的普通回答结果。"""
    return ChatResult(content=text, usage={"prompt_tokens": 1000, "completion_tokens": 1000})


def tool_reply():
    """构造一次 current_time 工具调用结果。"""
    return ChatResult(tool_calls=[ToolCall("c1", "current_time")],
                      usage={"prompt_tokens": 1000, "completion_tokens": 1000})


def artifacts(root):
    """读取一次运行目录的 run、usage 和 trace 产物。"""
    d = next(root.iterdir())
    return (json.loads((d / "run.json").read_text(encoding="utf-8")),
            json.loads((d / "usage.json").read_text(encoding="utf-8")),
            [json.loads(x) for x in (d / "trace.jsonl").read_text(encoding="utf-8").splitlines()])


@pytest.mark.parametrize("memory_in_user_message", [False, True])
def test_tool_continuations_keep_current_question_context_and_all_active_pairs(
        tmp_path, memory_in_user_message):
    tool_inputs = [
        ChatResult(tool_calls=[ToolCall("first", "current_time"),
                               ToolCall("second", "current_time")]),
        ChatResult(tool_calls=[ToolCall("third", "current_time")]),
    ]
    brain = Brain([*tool_inputs, answer()])
    task = "Please check the time and use the original reporting requirement."
    handoff = "Report times in the agreed format."
    ctx = RuntimeContext.from_settings(
        workspace_path=tmp_path, context_budget=500, memory_enabled=False,
        handoff_text=handoff, memory_in_user_message=memory_in_user_message)
    assert AgentRuntime(brain).run_task(task, context=ctx).final_text == "final answer"
    expected_roles = []
    expected_ids = []
    for request, tool_input in zip(brain.requests[1:], tool_inputs):
        expected_roles.extend(["assistant", *(["tool"] * len(tool_input.tool_calls))])
        expected_ids.extend(call.id for call in tool_input.tool_calls)
        user_index, = [index for index, msg in enumerate(request) if msg["role"] == "user"]
        assert task in request[user_index]["content"]
        assert any(handoff in (msg.get("content") or "") for msg in request[:user_index + 1])
        assert [msg["role"] for msg in request[user_index + 1:]] == expected_roles
        assert [msg["tool_call_id"] for msg in request if msg["role"] == "tool"] == expected_ids


@pytest.mark.parametrize("streaming", [False, True])
def test_failure_finishes_run_and_preserves_consumed_usage(tmp_path, streaming):
    """模型中途失败也应写 failed 终态并保留已消耗用量。"""
    brain = Brain([tool_reply(), RuntimeError("synthetic private error details")])
    runtime = AgentRuntime(brain)
    ctx = RuntimeContext.from_settings(workspace_path=tmp_path)
    with pytest.raises(RuntimeError):
        (runtime.stream if streaming else runtime.run_task)("test", ctx)
    meta, usage, events = artifacts(tmp_path)
    assert meta["status"] == "failed" and meta["finished_at"]
    assert meta["termination_reason"] == "unrecoverable_error"
    assert usage["llm_calls"] == 1 and usage["total_tokens"] == 2000
    assert events[-1]["type"] == "run_end" and events[-1]["status"] == "FAILED"
    assert "synthetic private error details" not in json.dumps([meta, usage, events])


def test_tool_telemetry_omits_payloads_and_tool_errors_omit_raw_exception(tmp_path):
    synthetic_argument = "synthetic-argument-only"
    synthetic_error = "synthetic-error-only"
    synthetic_result = "synthetic-result-only"
    registry = ToolRegistry()

    def operation(value):
        if value == synthetic_argument:
            raise RuntimeError(synthetic_error)
        return synthetic_result

    registry.register(ToolSpec(name="operation", description="test", func=operation,
                               parameters={"type": "object"}))
    brain = Brain([ChatResult(tool_calls=[
        ToolCall("first", "operation", {"value": synthetic_argument}),
        ToolCall("second", "operation", {"value": "normal"}),
    ]), answer()])
    runtime = AgentRuntime(brain, tool_executor=ToolExecutor(registry))
    events = []
    context = RuntimeContext.from_settings(workspace_path=tmp_path, memory_enabled=False,
                                           permissions=frozenset({"operation"}))
    outcome = runtime.run_task("Run operation", context=context, on_event=events.append)
    assert outcome.final_text == "final answer"
    trace = (Path(outcome.workspace_dir) / "trace.jsonl").read_text(encoding="utf-8")
    observed = trace + json.dumps(events)
    assert all(text not in observed for text in
               (synthetic_argument, synthetic_error, synthetic_result))
    assert synthetic_error not in json.dumps(brain.requests[-1])


def test_callback_failure_also_finishes_run(tmp_path):
    """事件回调抛错也必须收尾运行状态。"""
    def fail(_event):
        """模拟事件订阅者失败。"""
        raise ValueError("callback failed")
    with pytest.raises(ValueError):
        AgentRuntime(Brain([])).run_task("test", RuntimeContext.from_settings(
            workspace_path=tmp_path), on_event=fail)
    meta, usage, events = artifacts(tmp_path)
    assert meta["status"] == "failed" and usage["llm_calls"] == 0
    assert events[-1]["type"] == "run_end"


@pytest.mark.parametrize("streaming", [False, True])
def test_zero_budget_makes_no_model_calls(tmp_path, streaming):
    """零预算应在任何模型调用前以预算耗尽结束。"""
    brain = Brain([])
    runtime = AgentRuntime(brain)
    outcome = (runtime.stream if streaming else runtime.run_task)("test",
        RuntimeContext.from_settings(workspace_path=tmp_path, max_cost=0))
    assert brain.calls == 0 and outcome.iterations == 0
    assert outcome.termination_reason == "budget_exceeded"
    meta, usage, events = artifacts(tmp_path)
    assert meta["status"] == "cancelled" and usage["llm_calls"] == 0


@pytest.mark.parametrize("streaming", [False, True])
def test_crossing_budget_stops_before_tools_and_next_request(tmp_path, streaming):
    """首次调用后越过预算时不得执行工具或再次请求模型。"""
    brain = Brain([tool_reply()])
    runtime = AgentRuntime(brain)
    outcome = (runtime.stream if streaming else runtime.run_task)("test",
        RuntimeContext.from_settings(workspace_path=tmp_path, max_cost=0.001))
    assert brain.calls == 1 and outcome.termination_reason == "budget_exceeded"
    meta, usage, events = artifacts(tmp_path)
    assert usage["estimated_cost_usd"] > 0.001
    assert not any(e["type"] == "tool_call" for e in events)


def test_sufficient_budget_preserves_answer_and_final_event(tmp_path):
    """预算足够时最终文本应写入 meta 和 final trace。"""
    runtime = AgentRuntime(Brain([answer("unique final answer")]))
    outcome = runtime.run_task("test", RuntimeContext.from_settings(
        workspace_path=tmp_path, max_cost=0.01))
    meta, usage, events = artifacts(tmp_path)
    assert outcome.termination_reason == "success"
    assert meta["final_text"] == "unique final answer"
    assert next(e for e in events if e["type"] == "final")["content"] == meta["final_text"]


@pytest.mark.parametrize("unknown_price", [False, True])
def test_budget_fails_closed_on_unknown_cost(tmp_path, unknown_price):
    """价格或用量未知时预算检查必须失败关闭。"""
    brain = Brain([ChatResult(content="missing usage")])
    if unknown_price:
        brain.model_name = "unknown-offline-model"
    with pytest.raises(ValueError, match="无法可靠估算成本"):
        AgentRuntime(brain).run_task("test", RuntimeContext.from_settings(
            workspace_path=tmp_path, max_cost=0.01))
    assert brain.calls == (0 if unknown_price else 1)
    assert artifacts(tmp_path)[0]["status"] == "failed"


@pytest.mark.parametrize("limit", [-1, float("nan"), float("inf"), True, "0"])
def test_invalid_budget_rejected(limit):
    """负值、NaN、无穷、布尔和字符串预算都应拒绝。"""
    with pytest.raises(ValueError):
        RuntimeContext.from_settings(max_cost=limit)


def test_true_process_exit_leaves_recoverable_running_task(tmp_path):
    """真正进程退出应留下可审计的 RUNNING 任务并在显式重试后恢复。"""
    save_plan(tmp_path, Plan("test", [Task("T1", "first"),
        Task("T2", "interrupted", depends_on=["T1"]), Task("T3", "last", depends_on=["T2"])]))
    script = """
import os, sys
from src.harness.durable import resume_plan
def worker(task):
    if task.id == 'T2':
        os._exit(7)
    return 'finished first'
resume_plan(sys.argv[1], worker)
"""
    process = subprocess.run([sys.executable, "-c", script, str(tmp_path)],
                             cwd=Path(__file__).resolve().parents[1], timeout=15,
                             capture_output=True)
    assert process.returncode == 7
    assert [t.status for t in load_plan(tmp_path).tasks] == ["COMPLETED", "RUNNING", "PENDING"]
    executed = []
    def worker(task):
        """记录已完成任务并返回固定结果。"""
        executed.append(task.id)
        return "done"
    with pytest.raises(RuntimeError, match="retry_interrupted=True"):
        resume_plan(tmp_path, worker)
    assert executed == []
    summary = resume_plan(tmp_path, worker, retry_interrupted=True)
    assert summary["all_completed"] and executed == ["T2", "T3"]
    assert load_plan(tmp_path).tasks[0].result == "finished first"


def test_atomic_plan_write_keeps_previous_version_on_failure(tmp_path, monkeypatch):
    """原子替换失败时应保留上一版 plan.json。"""
    from src.harness import run_store
    save_plan(tmp_path, Plan("old", [Task("T1", "first")]))
    def fail(*args):
        """模拟 Windows 文件替换暂时失败。"""
        raise PermissionError("temporarily unavailable")
    monkeypatch.setattr(run_store.os, "replace", fail)
    with pytest.raises(PermissionError):
        save_plan(tmp_path, Plan("new", []))
    assert load_plan(tmp_path).goal == "old"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["plan.json"]


@pytest.mark.parametrize("risk,required", [("HIGH", False), ("HIGH", True), ("MEDIUM", True), ("LOW", True)])
def test_approval_required_by_either_flag(risk, required):
    """高风险或显式审批标记任一成立都应要求人工批准。"""
    calls = []
    registry = ToolRegistry()
    registry.register(ToolSpec("guarded", "test", lambda: calls.append(1) or "ok",
                               risk_level=risk, requires_approval=required))
    executor = ToolExecutor(registry)
    assert "approval-required" in executor.execute("guarded", {})
    assert "permission-denied" in executor.execute("guarded", {}, approval_handler=lambda *a: False)
    assert calls == []
    assert executor.execute("guarded", {}, approval_handler=lambda *a: True) == "ok"
    assert calls == [1]


def test_permission_denial_does_not_prompt_for_approval():
    """先被权限拒绝时不能再弹审批请求。"""
    registry = ToolRegistry()
    registry.register(ToolSpec("guarded", "test", lambda: pytest.fail("executed"), risk_level="HIGH"))
    result = ToolExecutor(registry).execute("guarded", {}, permissions=set(),
                       approval_handler=lambda *a: pytest.fail("asked approval"))
    assert "permission-denied" in result


def test_timeout_does_not_retry_or_overlap_calls():
    """超时工具不自动重试，同名在途调用也不得重叠。"""
    release, finished = threading.Event(), threading.Event()
    calls = []
    def slow():
        """阻塞到测试释放事件，用于模拟仍在执行的工具。"""
        calls.append(1)
        try:
            release.wait(3)
            return "done"
        finally:
            finished.set()
    registry = ToolRegistry()
    registry.register(ToolSpec("slow", "test", slow, timeout=0.02, retry_policy=3, side_effect=True))
    executor = ToolExecutor(registry)
    try:
        t0 = time.perf_counter()
        assert "超时" in executor.execute("slow", {})
        assert "仍在执行" in executor.execute("slow", {})
        assert time.perf_counter() - t0 < 1 and calls == [1]
    finally:
        release.set()
        assert finished.wait(1)


def test_side_effect_transient_error_is_not_automatically_retried():
    """副作用工具结果未知时只能失败一次，不能自动重试。"""
    calls = []
    def uncertain():
        """记录调用后抛出连接错误。"""
        calls.append(1)
        raise ConnectionError("result unknown")
    registry = ToolRegistry()
    registry.register(ToolSpec("write", "test", uncertain, side_effect=True, retry_policy=3))
    assert "tool-error" in ToolExecutor(registry).execute("write", {})
    assert calls == [1]


def test_guardrail_does_not_fabricate_approval():
    """护栏缺权限时必须拒绝，不能自己生成审批。"""
    from src.harness.control.guardrails import check_tool
    registry = ToolRegistry()
    registry.register(ToolSpec("high", "test", lambda: "ok", risk_level="HIGH"))
    assert check_tool("high", {}, registry=registry)[0] is False
    registry.register(ToolSpec("low", "test", lambda: "ok"))
    assert check_tool("low", {}, registry=registry, permissions=set())[0] is False


def test_answer_text_cannot_forge_termination_reason(tmp_path):
    """文本里出现“最大迭代”不能伪造结构化终止原因。"""
    outcome = AgentRuntime(Brain([answer("解释：已达最大迭代限制 是什么意思")])).run_task(
        "explain", RuntimeContext.from_settings(workspace_path=tmp_path))
    assert outcome.termination_reason == "success"


def test_timed_out_daemon_does_not_block_process_exit():
    """超时守护线程不得阻止 Python 进程退出。"""
    script = """
import time
from src.harness.tools.registry import ToolRegistry, ToolSpec
from src.harness.tools.executor import ToolExecutor
registry = ToolRegistry()
registry.register(ToolSpec('slow', 'test', lambda: time.sleep(30), timeout=0.01))
assert '[tool-error]' in ToolExecutor(registry).execute('slow', {})
"""
    process = subprocess.run([sys.executable, "-c", script],
                             cwd=Path(__file__).resolve().parents[1], timeout=5,
                             capture_output=True)
    assert process.returncode == 0
