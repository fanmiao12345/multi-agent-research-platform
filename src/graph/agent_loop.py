# -*- coding: utf-8 -*-
"""
graph/agent_loop.py —— 最小 Tool Calling Loop（DEV_PLAN A0.6/A0.7：步骤 12/13）

Graph 结构（条件路由）：

    START
      ↓
    agent ──(无工具请求)──▶ END
      │
   (请求工具，未超限)
      ↓
    tools ──────────────▶ agent
      │
   (请求工具，但已达 max_iterations) ──▶ timeout ──▶ END

学习点：ReAct / Tool Calling / Conditional Routing / Agent Loop / Termination。

架构位置：这是全项目唯一的核心循环图。上游 harness/runtime/agent_runtime.py
（AgentRuntime）与 tests/ 调用 build_agent_graph 组装后 invoke；下游依赖
src.llm（大脑 Adapter）、harness/tools（ToolRegistry + ToolExecutor）、
src.builtin_tools（缺省工具 schema）、harness.model_gateway（预算护栏）。

一轮数据流：agent_node 取 messages →（可选）context_composer 注入上下文 →
model_call 调大脑 → 无工具请求则路由 END；有请求且未超限则路由 tools_node
执行并回填 role=tool 消息 → 回到 agent_node，直到模型给出纯文本收尾。

终止共三条路径：模型不再要工具（正常 END）、iteration 达到 max_iterations
（timeout 节点礼貌收尾）、预算超限（budget_stop 软停或 check_root_budget
抛 BudgetExhausted/CircuitOpen 硬停）——后两条是 Harness「护栏」教学点。

demo：python -m src.graph.agent_loop
"""

from __future__ import annotations

import json
import time

from langgraph.graph import END, START, StateGraph

from src.builtin_tools import TOOL_SCHEMAS
from src.graph.state import AgentState
from src.harness.tools.executor import TOOL_ERROR, ToolExecutor
from src.harness.tools.registry import ToolRegistry
from src.llm.base import LLMAdapter
from src.harness.model_gateway import model_call, check_root_budget


def _assistant_payload(reply) -> dict:
    """把 Adapter 的 ChatResult 转成 OpenAI 风格 assistant 消息。

    参数 reply：src.llm.base.ChatResult（content 与 tool_calls 二选一）。
    返回：可直接 append 进 messages 的 dict；有工具请求时附 tool_calls 字段
    （id / type / function 三段式）。注意协议约定：arguments 在消息里必须是
    JSON 字符串——tools_node 回读时会再 json.loads 还原成 dict，序列化只发生
    在这一层传输边界。ensure_ascii=False 保留中文可读性，便于 Trace 与调试。
    纯函数，无副作用。
    """
    msg = {"role": "assistant", "content": reply.content}
    if reply.tool_calls:
        msg["tool_calls"] = [
            {"id": c.id, "type": "function",
             "function": {"name": c.name, "arguments": json.dumps(
                 c.arguments, ensure_ascii=False)}}
            for c in reply.tool_calls
        ]
    return msg


def build_agent_graph(llm: LLMAdapter, max_iterations: int = 5,
                      tracer=None, run_id: str = "",
                      tool_executor: ToolExecutor | None = None,
                      permissions: set | frozenset | None = None,
                      usage=None, on_event=None, checkpointer=None,
                      max_cost=None, approval_handler=None,
                      context_composer=None, tool_allowlist=None, operation_ledger=None,
                      context_budget=None) -> object:
    """用闭包把 llm / 限制 / tracer / 工具执行器 / 用量统计 / 事件回调绑进 graph。

    工具执行默认走 ToolExecutor（ToolRegistry 内置两工具）；传 permissions 后
    Executor 会做权限检查（RuntimeContext.permissions 接入点，步骤 24）。
    usage：UsageTracker（步骤 29）；on_event：实时事件回调（步骤 30 streaming）。
    checkpointer：LangGraph Checkpointer（步骤 66）——同一实例、同一 thread
    跨调用保持 State；MemorySaver 不跨进程持久化。

    设计动机（教学点）：LangGraph 的 Node 只接收 state，无法传额外参数——
    因此所有可选能力（追踪 / 预算 / 事件流 / 上下文组装 / 审批）都通过
    工厂参数闭包捕获，Graph 拓扑保持不变。参数全部可空：全部缺省时就是
    与 hello_graph 同构的「最小闭环」，便于逐项加能力做教学演示。

    其余参数：
        tool_executor：传入则从它的注册表导出 schema（支持动态注册工具）；
            缺省退回内置两工具的 TOOL_SCHEMAS。
        tool_allowlist：只导出白名单内的工具 schema（配合 profile 组装，
            让模型只看见该角色可用的工具）。
        approval_handler：敏感工具的人工审批回调，透传给 ToolExecutor。
        max_cost：单次运行成本上限，与 usage 配合实现预算软停。

    返回：compile 后的 LangGraph Runnable，可多次 invoke。构造本身无副作用；
    invoke 时由 tracer / usage / run_store 产生落盘副作用。
    """
    # ---- 段落意图：确定工具执行器与导出给模型的 schema ----
    # 关键不变式：导出的 schema 必须与实际可执行的集合一致——模型只会
    # 请求它「看得见」的工具，两边不一致就是执行期「没有名为 xx 的工具」。
    executor = tool_executor or ToolExecutor(ToolRegistry.with_builtins())
    if tool_executor:
        only = list(tool_allowlist) if tool_allowlist is not None else None
        schemas = executor.registry.to_openai_tools(only=only)
    else:
        schemas = TOOL_SCHEMAS

    # 预算软停的统一出口：不抛异常，用一条 assistant 消息礼貌收尾并标记
    # termination_reason=budget_exceeded，让 Run 完整落盘而非半途崩溃
    # （区别于 check_root_budget 的硬停抛错路径）。
    def budget_stop(iteration: int) -> dict:
        if tracer:
            tracer.event("loop_guard", node="agent", reason="budget_exceeded")
        return {"messages": [{"role": "assistant", "content": "（已达估算预算上限，任务已停止）"}],
                "iteration": iteration, "termination_reason": "budget_exceeded"}

    def agent_node(state: AgentState) -> dict:
        """一轮「思考」：调一次大脑，产出 assistant 消息与轮次 +1。

        数据流：state.messages →（可选重组上下文）→ model_call →
        ChatResult → 转成 assistant 消息增量返回。本节点不执行工具。
        副作用：一次 LLM 请求（Mock 为零成本）；tracer / usage 落盘记账。
        失败模式：预算软停见两处 cost_limit_reached 分支；根任务账本
        超限/熔断时 check_root_budget 直接抛错硬停。
        """
        # ---- 段落意图：预算前置检查 ----
        # 进本轮先查成本上限：已超限就软停，省掉一次注定无意义的模型调用。
        if usage is not None and usage.cost_limit_reached(max_cost):
            return budget_stop(state.get("iteration", 0))
        # ---- 段落意图：组装本轮输入消息 ----
        # 默认原样使用 state.messages；有 context_composer 时重组输入
        # （注入记忆/证据等，附加块以 <<CONTEXT>> 标记挂在 user 消息上，
        # 见 harness/context/builder.py），但写回 State 的仍是原始流。
        call_messages = state["messages"]
        context_stats = {}
        if context_composer is not None:
            call_messages, context_stats = context_composer(state)
            if tracer:
                tracer.event("context_build", node="agent", **context_stats)
        # ---- 段落意图：调用大脑并记账 ----
        # model_call 统一走网关：存在 ACTIVE_JOB 账本时计入预算/熔断统计，
        # 否则退化为直连 llm.chat。iteration 在此 +1，是超限判断的计数基准。
        t0 = time.perf_counter()
        reply = model_call(llm, call_messages, tools=schemas, context_budget=context_budget,
                           assembled=context_composer is not None)
        latency = time.perf_counter() - t0
        iteration = state.get("iteration", 0) + 1
        if usage is not None:
            usage.record(getattr(llm, "model_name", ""), reply.usage, latency)
        check_root_budget()  # 硬护栏：根任务账本超限/熔断时在此抛 BudgetExhausted/CircuitOpen
        if tracer:
            tracer.event("llm_call", node="agent",
                         model=getattr(llm, "model_name", ""), round=iteration,
                         tool_request=[c.name for c in reply.tool_calls],
                         latency=latency,
                         input_tokens=(reply.usage or {}).get("prompt_tokens"),
                         output_tokens=(reply.usage or {}).get("completion_tokens"))
        # ---- 段落意图：实时事件流（可选）----
        # on_event 与 tracer 分工：tracer 写 Run 目录（事后审计），
        # on_event 推给调用方（实时 streaming 展示）；两者字段刻意不同。
        if on_event:
            on_event({"type": "llm", "round": iteration, "model": getattr(llm, "model_name", ""),
                      "content": reply.content,
                      "tool_requests": [c.name for c in reply.tool_calls],
                      "latency": round(latency, 4)})
        # ---- 段落意图：后置预算检查并返回增量 ----
        # 调用本身可能把成本推过上限（这次结果已产生、已记账），下一轮前软停。
        if usage is not None and usage.cost_limit_reached(max_cost):
            return budget_stop(iteration)
        return {"messages": [_assistant_payload(reply)], "iteration": iteration}

    def tools_node(state: AgentState) -> dict:
        """执行本轮模型请求的全部工具，把结果以 role=tool 消息回填。

        数据流：messages 尾部最近一条带 tool_calls 的 assistant 消息 →
        逐个 executor.execute → 结果转成 tool 消息增量返回（由 messages
        的 append Reducer 合并）。副作用：工具自身的副作用（内置两工具
        无）；tracer/on_event 记账。失败模式：工具异常由 Executor 转文本
        结果（不抛错，模型可据错误文本自纠）；根预算超限在工具前后抛错。
        """
        # 执行上一条 assistant 消息里请求的全部工具，结果作为 role=tool 消息回填
        # ---- 段落意图：定位当前轮的工具请求 ----
        # 倒序找最近一条带 tool_calls 的 assistant 消息；reversed + 末尾 break
        # 保证只回应当前这一轮，历史轮次的请求不会被重复执行。
        tool_msgs = []
        for m in reversed(state["messages"]):
            if m.get("role") == "assistant" and m.get("tool_calls"):
                # ---- 段落意图：逐个执行工具 ----
                # 每个调用前 new_call=True 计一次「待执行调用」配额、执行后再
                # 复查一次：工具执行也可能烧钱（如付费搜索），两道闸门防超支。
                for tc in m["tool_calls"]:
                    check_root_budget(new_call=True)
                    name = tc["function"]["name"]
                    args = tc["function"].get("arguments") or "{}"
                    try:
                        arguments = json.loads(args) if isinstance(args, str) else args
                    except json.JSONDecodeError:
                        # 模型输出的 arguments 是不可信 JSON：解析失败降级为
                        # 空 dict 继续执行，让工具自己报「参数不对」而不是崩掉 Loop
                        arguments = {}
                    t0 = time.perf_counter()
                    result = executor.execute(name, arguments, permissions=permissions,
                                              approval_handler=approval_handler,
                                              operation_ledger=operation_ledger)
                    check_root_budget()
                    latency = time.perf_counter() - t0
                    tool_msgs.append({"role": "tool", "tool_call_id": tc["id"],
                                      "content": result})
                    if tracer:
                        tracer.event("tool_call", node="tools",
                                     name=name, tool_call_id=tc["id"],
                                     latency=latency)
                        tracer.event("tool_result", node="tools",
                                     name=name, tool_call_id=tc["id"], result_chars=len(result),
                                     latency=latency, failed=result.startswith(TOOL_ERROR))
                    if on_event:
                        on_event({"type": "tool", "name": name, "result_chars": len(result),
                                  "latency": round(latency, 4)})
                break  # 只回应当前这一轮
        # ---- 段落意图：埋点并返回增量 ----
        # 只返回本轮新增的 tool 消息；messages 通道由 Reducer 追加合并，
        # 无需（也不允许）返回全量历史。
        if tracer:
            tracer.event("state_update", node="tools",
                         added_tool_messages=len(tool_msgs))
        return {"messages": tool_msgs}

    # 迭代熔断：还想继续但已达 max_iterations 时，补一条面向用户的说明并
    # 标记 termination_reason=max_iterations——显式告知比静默截断更能让
    # 调用方知道发生了什么（Run 落盘结论也依赖这个字段）。
    def timeout_node(state: AgentState) -> dict:
        note = {"role": "assistant",
                "content": f"（已达最大迭代限制 {state.get('max_iterations')} 轮，任务未完成）"}
        if tracer:
            tracer.event("loop_guard", node="timeout", reason="max_iterations")
        return {"messages": [note], "termination_reason": "max_iterations"}

    def should_continue(state: AgentState) -> str:
        """条件路由：看最后一条消息是否还想要工具。

        返回 "end"（纯文本收尾）/ "tools"（继续执行）/ "timeout"（迭代熔断）。
        判断依据是 messages[-1]——append Reducer 保证最新消息总在尾部。
        边界说明：iteration 已在 agent_node 里 +1，因此用 >= 比较；恰好用完
        最后一轮后若仍要工具就熔断，不会多跑一轮。max_iterations 缺省 5
        与 new_state 的默认一致，防御直接 invoke 不带初始 State 的用法。
        """
        last = state["messages"][-1]
        wants = bool(last.get("tool_calls"))
        if not wants:
            return "end"
        if state.get("iteration", 0) >= state.get("max_iterations", 5):
            return "timeout"
        return "tools"

    # ---- 段落意图：组装并编译图 ----
    # 拓扑见模块 docstring；条件边的三个出口与 should_continue 的三个返回值
    # 一一对应（LangGraph 要求映射表显式列出全部可能出口）。
    graph = StateGraph(AgentState)
    graph.add_node("agent", agent_node)
    graph.add_node("tools", tools_node)
    graph.add_node("timeout", timeout_node)
    graph.add_edge(START, "agent")
    graph.add_edge("tools", "agent")
    graph.add_edge("timeout", END)
    graph.add_conditional_edges(
        "agent", should_continue, {"tools": "tools", "timeout": "timeout", "end": END})
    if checkpointer is not None:
        return graph.compile(checkpointer=checkpointer)   # 66：进程内 thread 状态
    return graph.compile()


def main() -> None:
    """demo：先用 MockLLM 验证“工具调用 → 循环终止”整条链路。

    流程：start_run 建 Run 目录 → Tracer 落事件 → MockLLM 命中「计算」
    关键词请求 calculator → tools 执行回填 → MockLLM 看到工具结果收尾 →
    finish_run 标记 completed。全程离线、确定性，可作冒烟脚本：
    python -m src.graph.agent_loop
    副作用：在 Run 目录写 Trace 与状态文件（见 harness/run_store）。
    """
    from src.harness.run_store import finish_run, start_run
    from src.harness.tracer import Tracer
    from src.llm.mock import MockLLM

    question = "计算 27*43，然后告诉我结果"
    run = start_run(user_input=question, model="mock-rule-v1")
    tracer = Tracer(run["dir"])
    app = build_agent_graph(MockLLM(), max_iterations=5, tracer=tracer,
                            run_id=run["run_id"])
    result = app.invoke({"messages": [{"role": "user", "content": question}],
                         "iteration": 0, "max_iterations": 5})
    final = result["messages"][-1]["content"]
    print(f"run_id = {run['run_id']}")
    print(f"轮数   = {result['iteration']}")
    print(f"最终   = {final}")
    finish_run(run, "completed")
    print(f"产物   = {run['dir']}")


if __name__ == "__main__":
    main()
