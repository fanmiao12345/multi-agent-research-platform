# -*- coding: utf-8 -*-
"""D6-07：子智能体工具——最多二层嵌套、数量/去重/权限继承。

本模块把"派工"这个编排动作做成一个普通工具（delegate_subagent）：
模型像调用 calculator 一样调用它，就能临时拉起一个子 Agent 执行
子任务并取回结果。作为工具，它同样过 Registry/Executor 的统一链路
（风险 MEDIUM、side_effect=True → Executor 永不自动重试，派工失败
让模型自己决定换路或收窄任务）。

护栏（全部内建在工具函数里，模型无法绕过）：
- 深度：_DEPTH 记录嵌套层级，超过 max_depth（默认 2）即拒绝——
  根任务为第 0 层，孙代不可再派，防递归爆炸；
- 总量：单轮派生总数受 max_total（默认 12）封顶；
- 同题去重：任务文本归一化后查 seen，重复派工直接拒绝（防自激
  循环烧预算）；
- 权限继承：subagent_permission_scope 把父 Agent 的有效工具权限
  传给子运行，子 Agent 不能越权调用；
- 熔断：IterationBudget 连续失败 3 次即 open，后续派生全部拒绝。

实现选型：深度/状态/权限都走 contextvars 而非模块级全局变量——
每个子 Agent 是独立运行上下文，contextvars 随线程/任务正确隔离，
避免并发派工时互相污染计数与权限。
"""
from __future__ import annotations

import contextvars
import re

from src.harness.budget_control import IterationBudget
from src.harness.model_gateway import role_scope, BudgetStop
from src.harness.tools.registry import RISK_MEDIUM, ToolRegistry, ToolSpec

# 可派生角色白名单：与角色化编排（researcher/organizer/...）对齐，
# agent 是通用兜底角色。名单外的 role 直接拒绝，防模型自造角色。
ALLOWED_ROLES = ("researcher", "organizer", "writer", "editor", "agent")
_DEPTH = contextvars.ContextVar("subagent_depth", default=0)       # 当前嵌套深度，根任务 = 0
_STATE = contextvars.ContextVar("subagent_state", default=None)    # 本轮派工共享的去重/计数/熔断状态
_PERMISSIONS = contextvars.ContextVar("subagent_permissions", default=None)  # 父级权限快照
_PARENT = contextvars.ContextVar("subagent_parent", default=(None, ""))


class _SubagentState:
    """一轮任务内所有派工共享的状态（经 _STATE 上下文变量传播）。

    字段：
        seen：已派工任务的归一化 key 集合，同题去重依据；
        count：已派生次数，对 max_total 封顶；
        budget：IterationBudget 一物两用——派生总数上限 + 连续失败
            熔断器（连续失败 3 次 open）。
    生命周期：由 subagent_permission_scope 进入时创建、退出时销毁；
    调用方没套 scope 时，delegate_subagent 会惰性建一个仅本次调用
    有效的状态（计数跨调用不共享，护栏降级为单次生效）。
    """

    def __init__(self, max_total: int = 12):
        self.seen: set[str] = set()
        self.count = 0
        # 父级迭代预算 = 派生总数上限；同时带熔断器（连续失败 3 次即 open）
        self.budget = IterationBudget(max_iterations=max_total,
                                      max_consecutive_failures=3)


def _normalize_task(task: str) -> str:
    """把任务文本压成去重 key：小写 + 剥掉中英文空白与标点。

    目标是"换个标点/空格的同一任务也算重复"；只做字符级归一，
    不做近义改写判断——那需要模型参与，成本高且不稳定。
    """
    return re.sub(r"[\s，。；：、！？,. ; : ! ?\n\t]+", "", (task or "").lower())


class subagent_permission_scope:
    """把当前 Agent 的有效工具权限传给 delegate_subagent 子运行。

    用作 with 上下文管理器：进入时把权限快照（frozenset，防中途被
    改）与新建的 _SubagentState 挂到 contextvars，退出时恢复原值。
    两个职责：子运行读 _PERMISSIONS 实现权限继承（只能用父级允许
    的工具）；同一轮 with 内的所有派工共享同一个 _STATE，计数与
    去重才连贯。__exit__ 里 reset 顺序与 set 相反（状态先清、权限
    后清），保证异常路径下上下文也能完整还原。
    """

    def __init__(self, permissions, *, context=None, parent_task=""):
        self.permissions = frozenset(permissions or ())
        self.token = None
        self.state_token = None
        self.parent = (context, parent_task)
        self.parent_token = None

    def __enter__(self):
        self.token = _PERMISSIONS.set(self.permissions)
        self.state_token = _STATE.set(_STATE.get() or _SubagentState())
        self.parent_token = _PARENT.set(self.parent)
        return self

    def __exit__(self, exc_type, exc, tb):
        _PARENT.reset(self.parent_token)
        _STATE.reset(self.state_token)
        _PERMISSIONS.reset(self.token)


def build_delegate_spec(runtime, allowed_roles: tuple = ALLOWED_ROLES, *,
                        max_depth: int = 2, max_total: int = 12) -> ToolSpec:
    """把一个 AgentRuntime 包装成受控 delegate_subagent 工具。

    闭包捕获 runtime 与三个限额参数，返回的 ToolSpec 注册进 Registry
    后即可被模型经 function-calling 调用。max_depth=2 表示允许
    根(0)→子(1)→孙(2) 两层派工；max_total=12 是单轮派生总数上限。
    """

    def delegate_subagent(role: str, task: str, budget: int = 5) -> str:
        """delegate_subagent 工具本体（模型可见的参数签名就在这里）。

        失败一律返回带原因/标签的文本（[depth-limit]/[duplicate]/
        [count-limit]/[circuit-open]），让模型读到拒绝理由后改写任务
        或换路；唯一例外是 BudgetStop 直接上抛终止整轮。
        """
        # ---- 段落意图：入参快速校验（角色白名单 / 任务非空） ----
        if role not in allowed_roles:
            return (f"错误：不支持的子智能体角色 {role}（可用：{', '.join(allowed_roles)}）")
        if not (task or "").strip():
            return "错误：子任务描述不能为空"
        # ---- 段落意图：护栏之一——嵌套深度 ----
        # 深度计数在进入子运行前读取（depth），子运行内部再派工时
        # _DEPTH 已被置为 depth+1，孙代自然看到更大的值。
        depth = _DEPTH.get()
        if depth >= max_depth:
            return f"[depth-limit] 子智能体嵌套深度超限（已到第 {depth} 层，最多 {max_depth} 层）"
        # ---- 段落意图：护栏之二/三——同题去重 + 派生总量 ----
        # 调用方没套 permission_scope 时惰性建 state（state_token 非
        # None 标记"是我建的，退出时要还"）；每个拒绝分支都先 reset
        # 再返回，不留脏上下文。注意顺序：先记账（seen/count）再查
        # 熔断——即使本轮被熔断拒绝，这次"意图"也已计入去重集。
        state = _STATE.get()
        state_token = None
        if state is None:
            state = _SubagentState()
            state_token = _STATE.set(state)
        key = _normalize_task(task)
        if key and key in state.seen:
            if state_token is not None:
                _STATE.reset(state_token)
            return "[duplicate] 检测到同题重复派生，已拒绝（防止自激循环）"
        if state.count + 1 > max_total:
            if state_token is not None:
                _STATE.reset(state_token)
            return f"[count-limit] 子智能体派生总数超过上限 {max_total}"
        if key:
            state.seen.add(key)
        state.count += 1

        # IterationBudget：父级熔断器。连续失败达到阈值 → open，
        # 之后所有派生拒绝（防止自激空转烧预算）；换路降级由上层 try_reclose()。
        parent_budget = state.budget
        if parent_budget.state == "open" or parent_budget.exhausted:
            if state_token is not None:
                _STATE.reset(state_token)
            return ("[circuit-open] 子智能体派生预算耗尽或连续失败已触发熔断，"
                    f"本轮拒绝继续派生（累计失败 {parent_budget.total_failures} 次）")

        # ---- 段落意图：构造子运行上下文并执行 ----
        # 权限继承落点：父级权限快照塞进 kwargs，RuntimeContext 透传
        # 给子 Agent 的工具执行；budget 是子任务自己的迭代上限
        # （max(1,…) 防模型传 0/负数把它关死），与 max_total 是两级
        # 限额——一个管单个子任务的循环深度，一个管整轮派工总量。
        from src.harness.runtime.run_context import RuntimeContext

        permissions = _PERMISSIONS.get()
        kwargs = {"max_iterations": max(1, int(budget))}
        if permissions is not None:
            kwargs["permissions"] = permissions
        parent, parent_task = _PARENT.get()
        role_prompt = ""
        if parent is None:
            ctx = RuntimeContext.from_settings(**kwargs)
        else:
            from src.agents.profiles import PROFILES
            from src.harness.context.compressors import summarize_text

            profile = PROFILES.get(role)
            if profile is not None:
                role_prompt = profile.prompt
                kwargs["permissions"] = frozenset(permissions or ()).intersection(profile.tools)
            handoff = summarize_text(parent.handoff_text, max_chars=600)
            parent_goal = summarize_text(parent_task, max_chars=400)
            ctx = parent.with_updates(**kwargs, thread_id="",
                                      handoff_text=f"父任务目标：{parent_goal}\n{handoff}".strip())
        depth_token = _DEPTH.set(depth + 1)
        try:
            # role_scope 把子 Agent 的模型调用标记到当前角色，
            # 预算/Trace 才能按角色分账
            with role_scope(role):
                role_options = {"system_extra": role_prompt} if role_prompt else {}
                outcome = runtime.run_task(f"[{role} 子任务] {task}", context=ctx, **role_options)
            # ---- 段落意图：结果记账——成功/失败喂给熔断器 ----
            # 终止原因属于"没做成"（预算耗尽/不可恢复错误/一般错误）
            # 记失败，其余记成功；budget_exceeded 额外上抛 BudgetStop
            # ——子任务烧穿预算意味着父级也该立刻收敛，不再继续。
            parent_budget.consume(1)
            if outcome.termination_reason in ("budget_exceeded", "unrecoverable_error",
                                              "error"):
                parent_budget.record_failure()
            else:
                parent_budget.record_success()
            if outcome.termination_reason == "budget_exceeded":
                raise BudgetStop("根任务限制已触发")
            return (f"（子智能体 {role} 完成，层级={depth + 1}，状态={outcome.status}，"
                    f"原因={outcome.termination_reason}）\n{outcome.final_text}")
        except BudgetStop:
            raise
        except Exception:  # noqa: BLE001 —— 失败也记账，喂给熔断器
            parent_budget.record_failure()
            raise
        finally:
            # 无论成败都还原深度与惰性 state，防止上下文泄漏到下一调用
            _DEPTH.reset(depth_token)
            if state_token is not None:
                _STATE.reset(state_token)

    # 之所以标 RISK_MEDIUM + side_effect=True：派工会真实消耗模型预算
    # 并产生子运行记录（外显副作用），Executor 因此不会对它自动重试
    # ——重复派工的风险由同题去重与总量上限兜住。
    return ToolSpec(
        name="delegate_subagent",
        description="临时派生子智能体执行一个子任务，等它完成后把结果带回。"
                    "role 可选 researcher/organizer/writer/editor/agent；task 是子任务描述；"
                    "budget 是子任务最大迭代轮数。最多二层嵌套，同题不重复派工。",
        func=delegate_subagent,
        parameters={"type": "object",
                    "properties": {
                        "role": {"type": "string", "description": "子智能体角色"},
                        "task": {"type": "string", "description": "子任务描述"},
                        "budget": {"type": "integer", "description": "最大轮数，默认 5"},
                    },
                    "required": ["role", "task"]},
        tags=("subagent", "orchestration"),
        risk_level=RISK_MEDIUM,
        side_effect=True)


def register_subagent_tool(registry: ToolRegistry, runtime, **kwargs) -> str:
    """把 delegate 工具注册进 registry；返回工具名。

    kwargs 透传 build_delegate_spec（allowed_roles / max_depth /
    max_total），返回名字方便调用方在 permissions 白名单里引用。
    """
    spec = build_delegate_spec(runtime, **kwargs)
    registry.register(spec)
    return spec.name
