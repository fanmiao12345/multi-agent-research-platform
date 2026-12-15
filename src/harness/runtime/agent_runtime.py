# -*- coding: utf-8 -*-
"""
harness/runtime/agent_runtime.py —— 统一 Agent Runtime（DEV_PLAN A2 / 17，扩展 29-30）

run(task, context) / stream(task, context, on_event)：同一份编排逻辑。
编排链：RuntimeContext → start_run(run.json) → Tracer(trace.jsonl) → Lifecycle
→ LangGraph 循环（Usage 就地累计）→ usage.json → RunOutcome。

demo：python -m src.harness.runtime.agent_runtime

Runtime 的职责是控制“Agent 周围”的边界，而不是替代 LangGraph：它先准备
技能、记忆、知识和权限，再构建图；图负责模型/工具循环，Runtime 负责
run.json、trace、usage、HITL、成本和终止收尾。所有运行最终都必须落一个
终态，即使上下文构建或图执行抛出异常也不能留下永久 running。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from config.settings import Settings
from src.graph.agent_loop import build_agent_graph
from src.graph.state import new_state
from src.harness.context.builder import compose_context
from src.harness.context.policy import ContextSource
from src.harness.memory.checkpointer import make_checkpointer, thread_config
from src.harness.memory.knowledge import KNOWLEDGE_DIR, retrieve as retrieve_knowledge
from src.harness.memory.long_term import KIND_SEMANTIC, LongTermStore
from src.harness.memory.policy import RESEARCH_REPAIR_SOURCE, contains_credentials, should_write
from src.harness.memory.semantic import remember_task_preferences
from src.harness.run_store import finish_run, start_run, update_run, write_json
from src.harness.runtime import termination
from src.harness.runtime.lifecycle import (COMPLETED, FAILED, CANCELLED, RUNNING,
                                         WAITING_HUMAN, RunRecord)
from src.harness.runtime.run_context import RuntimeContext
from src.harness.tools.executor import ToolExecutor
from src.harness.tools.registry import ToolRegistry
from src.harness.tracer import EV_RUN_END, EV_RUN_START, Tracer
from src.harness.usage import UsageTracker
from src.harness.model_gateway import ACTIVE_JOB, RUN_ID, ROLE, BudgetStop
from src.harness.skills.lifecycle import (SkillLifecycleError,
                                          SkillLifecycleManager)
from src.harness.skills.registry import SkillRegistry
from src.harness.skills.router import inject, route
from src.harness.tools.subagent import subagent_permission_scope


@dataclass
class RunOutcome:
    """一次 run/stream 的统一返回。

    ``workspace_dir`` 指向本次 run 产物目录，``usage_path`` 可能为空（写盘
    失败时仍有终态）；``root_job_id`` 只在 JobLedger scope 内存在，用于把
    子 run 归入同一根账本。对象只描述已结束结果，不持有运行时连接。
    """

    final_text: str
    run_id: str
    thread_id: str
    status: str
    termination_reason: str
    iterations: int
    messages: int
    workspace_dir: str
    usage_path: str = ""
    root_job_id: str = ""


def _merge_state(base: dict, update: dict) -> dict:
    """把一次节点更新合并进运行中的 state（对应 LangGraph 的 reducer 语义）。"""
    out = dict(base)
    for key, value in update.items():
        if key in out and isinstance(out[key], list) and isinstance(value, list):
            out[key] = out[key] + value          # append 型字段（messages 等）
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            merged = dict(out[key])
            merged.update(value)
            out[key] = merged                    # 嵌套 dict 浅合并
        else:
            out[key] = value                     # 标量 last-wins（iteration 等）
    return out


class AgentRuntime:
    """把任何 LLMAdapter 包装成有明确运行规范的 Agent。

    实例保存共享的模型、工具 executor、技能注册表、记忆存储和进程内
    checkpointer。创建后可在多个运行中复用；单次运行的状态在 ``_execute``
    局部变量中，不能把上一条任务的 messages/permissions 混入下一条。
    """

    def __init__(self, llm, settings: Settings | None = None, *,
                 tool_executor: ToolExecutor | None = None,
                 skill_registry: SkillRegistry | None = None,
                 memory_store: LongTermStore | None = None,
                 knowledge_root=None):
        """装配运行时依赖；未注入组件时使用项目默认实现。

        构造不会发起模型请求，但会创建/打开记忆存储需要的目录，并创建
        进程内 MemorySaver。工具权限默认来自 builtin registry，具体运行可用
        RuntimeContext 和技能进一步收紧。
        """
        self.llm = llm
        self.settings = settings or Settings()
        self.model_name = getattr(llm, "model_name", "")
        self.tool_executor = tool_executor or ToolExecutor(ToolRegistry.with_builtins())
        self.skill_registry = skill_registry or SkillRegistry()
        # Skill Harness 生命周期：discovered → activated → running → deactivated
        self.skill_lifecycle = SkillLifecycleManager(self.skill_registry)
        self.memory_store = memory_store
        self.knowledge_root = knowledge_root or KNOWLEDGE_DIR
        self._checkpointer = make_checkpointer()

    # ---- 公共 API ----
    def run_task(self, task: str, context: RuntimeContext | None = None,
                 system_extra: str = "", *, on_event=None, approval_handler=None) -> RunOutcome:
        """同步运行一次任务并返回统一 RunOutcome。

        ``on_event`` 可观察 run_start/node_end/final；``approval_handler``
        决定高风险工具是否获准。异常会落盘后继续向调用方抛出。
        """
        return self._execute(task, context, streaming=False, system_extra=system_extra,
                             on_event=on_event, approval_handler=approval_handler)

    def stream(self, task: str, context: RuntimeContext | None = None,
               on_event=None, *, approval_handler=None) -> RunOutcome:
        """流式执行：边跑边把节点/LLM/工具事件推给 on_event(ev: dict)。

        与 ``run_task`` 共用同一安全/预算/落盘实现，只是 Graph 使用 updates
        流式合并；最终仍返回完整 RunOutcome，不能把中途事件当作完成。
        """
        return self._execute(task, context, streaming=True, on_event=on_event,
                             approval_handler=approval_handler)

    @staticmethod
    def _split_current_turn(messages: list[dict], task: str) -> tuple[list[dict], list[dict]]:
        """以图状态中最新的本轮问题为界，分离旧历史和本轮工具往返。"""
        history = [m for m in messages if m.get("role") != "system"]
        for index in range(len(history) - 1, -1, -1):
            msg = history[index]
            if msg.get("role") == "user" and (msg.get("content") or "") == task:
                return history[:index], history[index + 1:]
        return history, []

    @staticmethod
    def _explicit_memory(task: str) -> tuple[bool, str]:
        """识别用户明确的“请记住…”指令并返回待记忆短文本。"""
        task = task.strip()
        for marker in ("请记住", "记住", "以后都", "今后都"):
            if task.startswith(marker):
                content = task[len(marker):].strip(" ：:，,。")
                if content:
                    return True, content
        return False, ""

    def _skill_lifecycle_cleanup(self, skill_name: str) -> None:
        """任务结束后把技能状态收回 deactivated（best-effort，不掩盖业务异常）。"""
        try:
            if self.skill_lifecycle.state_of(skill_name) == "running":
                self.skill_lifecycle.end_run(skill_name)
            if self.skill_lifecycle.state_of(skill_name) == "activated":
                self.skill_lifecycle.deactivate(skill_name)
        except Exception:  # noqa: BLE001
            pass

    # ---- 内部实现 ----
    def _execute(self, task: str, context: RuntimeContext | None,
                 streaming: bool, on_event=None, system_extra: str = "",
                 approval_handler=None) -> RunOutcome:
        """完成一次运行的准备、Graph 执行、产物写盘和清理。

        这是 Runtime 的核心协调函数：先创建 run/trace/usage，再解析技能和
        记忆，构造 Context Builder，最后通过 LangGraph 执行。HITL 回调是同步
        阻塞的；成本/迭代终止由图和预算组件给出。无论成功、预算停止还是异常，
        finally 都尝试写 usage、trace 结束事件和 run 终态。

        返回值只在正常返回路径产生；调用方不能把局部 result 或内部 state 当
        作跨任务缓存。异常正文不写进 run.json，只记录异常类型。
        """
        ctx = context or RuntimeContext.from_settings(self.settings)
        ws_root = Path(ctx.workspace_path)      # 兼容 str / Path
        ws_root.mkdir(parents=True, exist_ok=True)

        run = start_run(ws_root, user_input=task, model=self.model_name)
        update_run(run, mode=getattr(self.llm, "run_mode", "custom"),
                   provider=getattr(self.llm, "provider", "unknown"))
        ledger = ACTIVE_JOB.get()
        if ledger:
            update_run(run, root_job_id=ledger.job_id, parent_run_id=RUN_ID.get(), role=ROLE.get())
            ledger.register_run(run["run_id"])
        tracer = Tracer(run["dir"], run_id=run["run_id"], model=self.model_name)
        usage = UsageTracker(model=self.model_name)
        record = RunRecord(run_id=run["run_id"]).transition(RUNNING)
        initial = new_state(task, run_id=run["run_id"],
                            max_iterations=ctx.max_iterations)
        if system_extra:
            # 角色/技能人设注入：作为首条 system 消息进入本轮对话
            initial["messages"] = [{"role": "system", "content": system_extra}
                                   ] + initial["messages"]
        result = initial
        final_text = ""
        reason = termination.UNRECOVERABLE_ERROR
        status = FAILED
        error = None
        context_records: list[dict] = []

        # ---- 段落意图：运行前预算检查、技能选择与生命周期 ----
        # 真实技能 rerank 本身会消耗一次模型调用，必须先纳入本地预算并在
        # 进入既有 try/finally 前暂存预算异常，保证结束时仍能写入终态。
        preflight_error = None
        try:
            if usage.cost_limit_reached(ctx.max_cost):
                preflight_error = BudgetStop("本地运行预算已耗尽，尚未发起模型调用")
        except ValueError as exc:
            preflight_error = exc

        # 先确定本轮是否加载一个技能；激活失败只影响技能，不阻断通用任务。
        skill_decision = {"skill": None, "candidates": [], "reason": "技能未启用"}
        selected_skill = None
        skill_activated = False
        if ctx.skills_enabled and preflight_error is None:
            route_token = RUN_ID.set(run["run_id"])
            try:
                # 真实模式强制 LLM 二次判断；Mock/规则适配器仍走确定性路径。
                skill_decision = route(self.skill_registry, self.llm, task,
                                       top_k=5, allow_llm=True)
            except BudgetStop as exc:
                # 根账本预算熔断：暂存后交给下方既有 except/finally 统一收尾。
                preflight_error = exc
                skill_decision = {"skill": None, "candidates": [],
                                  "reason": f"技能路由预算停止：{exc}"}
            finally:
                RUN_ID.reset(route_token)

            rerank_error = skill_decision.pop("_error", None)
            rerank_usage = skill_decision.pop("_usage", None)
            rerank_latency = skill_decision.pop("_latency", 0.0)
            if rerank_error is not None:
                # 模型路由失败不再静默回退 recall@1；保留原异常交给统一
                # except/finally 落 failed 终态，并阻止后续主任务盲跑。
                preflight_error = rerank_error
            if rerank_usage is not None:
                usage.record(self.model_name, rerank_usage, rerank_latency)
                if preflight_error is None:
                    try:
                        if usage.cost_limit_reached(ctx.max_cost):
                            preflight_error = BudgetStop(
                                "技能路由后已达本地预算上限，尚未进入主任务")
                    except ValueError as exc:
                        preflight_error = exc
            if preflight_error is not None:
                skill_decision["skill"] = None
                skill_decision["reason"] += "；预算停止，未启用技能"

            if skill_decision.get("skill") and preflight_error is None:
                skill_name = skill_decision["skill"]
                try:
                    # 生命周期：依赖解析通过才激活；失败则本轮不带技能继续
                    self.skill_lifecycle.activate(skill_name)
                    skill_activated = True
                    selected_skill = self.skill_registry.get(skill_name)
                except SkillLifecycleError as e:
                    skill_decision["skill"] = None
                    skill_decision["reason"] = f"生命周期激活失败：{e}"
                    tracer.event("skill_lifecycle_error", node="context",
                                 skill=skill_name, error=str(e))
            if skill_activated and skill_decision.get("skill"):
                tracer.event("skill_lifecycle", node="context",
                             skill=skill_decision["skill"],
                             from_state="discovered", to_state="activated")
            tracer.event("skill_route", node="context",
                         selected=skill_decision.get("skill"),
                         reason=skill_decision.get("reason", ""),
                         candidates=[c.get("name") for c in skill_decision.get("candidates", [])])

        effective_permissions = frozenset(ctx.permissions)
        if selected_skill and selected_skill.allowed_tools:
            effective_permissions = effective_permissions.intersection(selected_skill.allowed_tools)

        # ---- 段落意图：显式/长期记忆与知识检索 ----
        # 只有显式“记住”才写语义记忆；召回内容作为 ContextSource 交给预算器挑选。
        explicit, explicit_text = self._explicit_memory(task)
        memories = []
        if ctx.memory_enabled and preflight_error is None:
            try:
                memory_store = self.memory_store or LongTermStore(ws_root / "memory_store.json")
                if explicit:
                    allowed, policy_reason = should_write(KIND_SEMANTIC, explicit=True)
                    sensitive = contains_credentials(explicit_text)
                    if allowed and not sensitive and len(explicit_text) <= 400:
                        source = f"explicit:{run['run_id']}"
                        memory_record = memory_store.remember(
                            KIND_SEMANTIC, explicit_text, source=source, deduplicate=True)
                        if memory_record.source == source:
                            tracer.event("memory_write", node="context", kind=KIND_SEMANTIC,
                                         reason=policy_reason, source=source)
                    elif sensitive:
                        tracer.event("memory_skip", node="context", reason="sensitive_content")
                memories = memory_store.search(
                    task, top_k=3, exclude_source_prefix=RESEARCH_REPAIR_SOURCE)
            except (OSError, ValueError, TypeError, AttributeError) as error:
                tracer.event("memory_error", node="context", error=type(error).__name__)
        knowledge = (retrieve_knowledge(task, root=self.knowledge_root, top_k=3)
                     if ctx.knowledge_enabled and preflight_error is None else [])

        # ---- 段落意图：上下文来源登记 ----
        # 这里只登记候选，不直接拼成无序大字符串；Builder 负责预算和来源策略。
        sources: list[ContextSource] = []
        if system_extra:
            sources.append(ContextSource(kind="instructions", content=system_extra))
        if selected_skill:
            sources.append(ContextSource(kind="skill", content=inject(selected_skill),
                                         meta={"name": selected_skill.name,
                                               "allowed_tools": selected_skill.allowed_tools}))
        if memories:
            sources.append(ContextSource(
                kind="memory", content="历史记忆供参考，当前任务要求优先。\n" + "\n".join(
                    f"- [{m.id}] {m.content}（来源：{m.source or '未标注'}）" for m in memories),
                policy="RETRIEVE_IF_RELEVANT"))
        if knowledge:
            sources.append(ContextSource(
                kind="evidence", content="项目知识仅供参考；当前任务要求与直接资料优先，"
                "发现版本冲突需显式说明。\n" + "\n".join(
                    f"- [{item['name']}] "
                    f"（{item.get('authority', 'unknown')} v{item.get('version', '?')}，"
                    f"{item.get('updated_at', '日期未知')}）{item['snippet']}"
                    for item in knowledge),
                policy="RETRIEVE_IF_RELEVANT"))
        if ctx.handoff_text:
            sources.append(ContextSource(kind="handoff", content=ctx.handoff_text))
        if effective_permissions:
            sources.append(ContextSource(kind="tools", content="本次允许工具：" +
                                         "、".join(sorted(effective_permissions))))
        tool_schemas = self.tool_executor.registry.to_openai_tools(only=sorted(effective_permissions))

        def compose_for_call(state):
            """为每一轮模型调用重新组装历史、handoff 和检索来源。"""
            current_task = state.get("user_task") or task
            history, current_turn_tail = self._split_current_turn(
                state.get("messages", []), current_task)
            user_kinds = ("memory", "evidence", "handoff")
            messages, stats = compose_context(
                current_task, sources, history=history,
                total_budget=ctx.context_budget,
                user_message_kinds=user_kinds,
                reserve_message_window=ctx.reserve_message_window,
                current_turn_tail=current_turn_tail,
                tool_schemas=tool_schemas, enforce_budget=True)
            context_records.append({
                "round": len(context_records) + 1,
                "skill": skill_decision.get("skill"),
                "skill_reason": skill_decision.get("reason", ""),
                "memory_ids": [m.id for m in memories],
                "knowledge": [item["name"] for item in knowledge],
                "knowledge_governance": [
                    {"name": item["name"], "authority": item.get("authority", ""),
                     "version": item.get("version", ""),
                     "updated_at": item.get("updated_at", ""),
                     "expires_at": item.get("expires_at", ""),
                     "resolution": item.get("resolution", "")}
                    for item in knowledge
                ],
                "stats": stats,
            })
            return messages, stats

        def request_approval(spec, arguments):
            """把 ToolExecutor 的审批请求转成 WAITING_HUMAN 生命周期等待。

            approval_handler 缺失时图不会使用本回调；回调必须返回布尔值。
            不管用户批准与否，finally 都把生命周期恢复到 RUNNING 交给图继续
            处理拒绝分支。
            """
            record.transition(WAITING_HUMAN)
            update_run(run, status="waiting_human")
            tracer.event("hitl_wait", node="tools", name=spec.name)
            try:
                approved = approval_handler(spec, arguments) is True
                tracer.event("hitl_decision", node="tools", name=spec.name,
                             action="approve" if approved else "reject")
                return approved
            finally:
                record.transition(RUNNING)
                update_run(run, status="running")

        run_token = RUN_ID.set(run["run_id"])
        operation_db = None
        try:
            # ---- 段落意图：构建图并执行 ----
            # 上下文 composer、工具权限、approval handler 都在调用前固定，
            # 避免中途策略改变导致同一轮看到不一致边界。
            tracer.event(EV_RUN_START, node="runtime", user_id=ctx.user_id,
                         model_profile=ctx.model_profile, status="running")
            if on_event:
                on_event({"type": "run_start", "run_id": run["run_id"]})
            if preflight_error is not None:
                raise preflight_error
            if skill_activated and skill_decision.get("skill"):
                self.skill_lifecycle.begin_run(skill_decision["skill"])
                tracer.event("skill_lifecycle", node="context",
                             skill=skill_decision["skill"],
                             from_state="activated", to_state="running")
            operation_ledger = None
            if any(spec.side_effect and spec.name in effective_permissions
                   for spec in self.tool_executor.registry.list()):
                from src.harness.state.db import StateDb
                from src.harness.state.ops import OperationLedger

                operation_db = StateDb(ws_root / "state.sqlite")
                operation_ledger = OperationLedger(operation_db, ledger.job_id if ledger else run["run_id"])
            app = build_agent_graph(
                self.llm, max_iterations=ctx.max_iterations, tracer=tracer,
                run_id=run["run_id"], tool_executor=self.tool_executor,
                permissions=effective_permissions, usage=usage, on_event=on_event,
                max_cost=ctx.max_cost,
                approval_handler=request_approval if approval_handler is not None else None,
                context_composer=compose_for_call,
                tool_allowlist=tuple(effective_permissions),
                operation_ledger=operation_ledger,
                context_budget=ctx.context_budget,
                checkpointer=(self._checkpointer if ctx.thread_id else None))
            graph_config = {"recursion_limit": ctx.max_iterations * 2 + 2}
            if ctx.thread_id:
                graph_config.update(thread_config(repr((str(ws_root.resolve()), ctx.thread_id))))
            with subagent_permission_scope(effective_permissions, context=ctx, parent_task=task):
                if streaming:
                    for chunk in app.stream(initial, config=graph_config,
                                            stream_mode="updates"):
                        for node, update in chunk.items():
                            result = _merge_state(result, update)
                            if on_event:
                                on_event({"type": "node_end", "node": node,
                                          "state_delta": sorted(update.keys())})
                else:
                    result = app.invoke(initial, config=graph_config)
            final_text = result["messages"][-1].get("content") or ""
            reason = result.get("termination_reason") or termination.SUCCESS
            tracer.event("final", node="runtime", content=final_text, reason=reason)
            if on_event:
                on_event({"type": "final", "content": final_text,
                          "reason": reason, "iterations": result.get("iteration", 0)})
            status = CANCELLED if reason == termination.BUDGET_EXCEEDED else COMPLETED
        except BudgetStop as e:
            # 预算停止是受控终止，不向上抛；交付最后已有的最终文本/说明。
            final_text = str(e)
            reason = termination.BUDGET_EXCEEDED
            status = CANCELLED
        except BaseException as e:
            # 外部异常可能含认证信息；产物只记录类型，原异常仍交给 Python 调用方。
            error = type(e).__name__
            reason = termination.UNRECOVERABLE_ERROR
            status = FAILED if isinstance(e, Exception) else CANCELLED
            if status == CANCELLED:
                reason = termination.HUMAN_STOP
            raise
        finally:
            # ---- 段落意图：终态与可观察产物收尾 ----
            # 每一步都嵌套 try/finally，优先保证终态能写；清理技能不会覆盖
            # 主业务异常。
            RUN_ID.reset(run_token)
            if operation_db is not None:
                operation_db.close()
            record.transition(status, reason)
            run.update(final_text=final_text, termination_reason=reason, error=error,
                       iterations=usage.llm_calls)
            if context_records:
                write_json(Path(run["dir"]) / "context.json", {
                    "schema_version": 1, "run_id": run["run_id"],
                    "thread_id": ctx.thread_id or None,
                    "skill": skill_decision, "records": context_records,
                    "memory_ids": [m.id for m in memories],
                    "knowledge": [item["name"] for item in knowledge],
                    "knowledge_governance": [
                        {"name": item["name"], "authority": item.get("authority", ""),
                         "version": item.get("version", ""),
                         "updated_at": item.get("updated_at", ""),
                         "expires_at": item.get("expires_at", ""),
                         "resolution": item.get("resolution", "")}
                        for item in knowledge
                    ],
                })
            # 终态在产物写完后可见；写入出错时也尝试保存终态，避免永久 running。
            try:
                usage_path = str(usage.write(Path(run["dir"]), run_id=run["run_id"]))
            finally:
                try:
                    tracer.event(EV_RUN_END, node="runtime", status=status, reason=reason,
                                 error=error, iterations=usage.llm_calls,
                                 messages=len(result["messages"]))
                finally:
                    finish_run(run, status.lower())
                    if skill_activated and skill_decision.get("skill"):
                        self._skill_lifecycle_cleanup(skill_decision["skill"])

        if ctx.memory_enabled and ledger is None and reason == termination.SUCCESS and not explicit:
            remember_task_preferences(ws_root, task, run["run_id"], store=self.memory_store)

        return RunOutcome(
            final_text=final_text, run_id=run["run_id"], thread_id=record.thread_id,
            status=record.status, termination_reason=reason,
            iterations=result.get("iteration", 0),
            messages=len(result["messages"]), workspace_dir=run["dir"],
            usage_path=usage_path, root_job_id=ledger.job_id if ledger else "")


def main() -> None:
    """用 MockLLM 跑一个可重复的 Runtime 演示。"""
    from src.llm.mock import MockLLM

    runtime = AgentRuntime(MockLLM())
    outcome = runtime.run_task("计算 27*43，然后告诉我结果",
                               RuntimeContext.from_settings(max_iterations=4))
    print(f"outcome  = {outcome}")
    print(f"最终回答 = {outcome.final_text}")
    print(f"终止原因 = {outcome.termination_reason}")
    print(f"usage    = {outcome.usage_path}")


if __name__ == "__main__":
    main()
