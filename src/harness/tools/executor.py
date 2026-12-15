# -*- coding: utf-8 -*-
"""
harness/tools/executor.py —— Tool Executor（DEV_PLAN D3 / 步骤 24）

统一执行链：
    Schema Validation → Permission Check → Risk/Approval Check
    → Retry（仅 transient）→ Timeout → Execute → Output 文本化
任何一步失败都返回带前缀的文本，绝不抛异常打断 Agent 循环（模型可据此调整）。

在架构中的位置：
- 上游：AgentRuntime 的工具调用循环把 (name, arguments) 交给 execute()；
- 下游：查 registry 拿 ToolSpec、经 control.policy 做权限/审批裁决、
  经 result_processor 把返回值压成安全长度，并向 model_gateway
  透传 BudgetStop（预算熔断信号）。

关键不变式：
- 除 BudgetStop 外，execute() 对调用方永远"返回字符串"而非抛错。
  三个前缀常量（TOOL_ERROR 等）是模型与评测系统之间的错误协议。
- 带 side_effect 的工具永不自动重试：重试等于把副作用执行两次。
- 超时不是强杀：worker 线程是 daemon，超时后调用可能仍在后台跑完，
  因此同名工具在上一次调用结束前禁止再次启动（见 _call_with_timeout）。
"""

from __future__ import annotations

import time
import threading
from concurrent.futures import Future
from contextvars import copy_context
from src.harness.model_gateway import BudgetStop

from src.harness.control.policy import allowed as _policy_allowed
from src.harness.control.policy import requires_approval as _requires_approval
from src.harness.tools.registry import ToolRegistry
from src.harness.tools.result_processor import process as _process_result
from src.harness.tools.schema import validate_arguments

# 结果/错误前缀约定（模型和评测都靠它识别）
TOOL_ERROR = "[tool-error]"
TOOL_PERMISSION_DENIED = "[tool-permission-denied]"
TOOL_APPROVAL_REQUIRED = "[tool-approval-required]"


class ToolTimeoutError(TimeoutError):
    """等待已超时，但后台调用可能仍在执行；禁止自动重试。

    继承 TimeoutError 有双重意义：对外它"是"一种超时（可被上游按
    TimeoutError 捕获），对内 execute() 用 isinstance 单独识别它并
    立刻放弃重试——因为旧的调用还在后台持有资源，再启动一次同名
    调用只会叠加风险。
    """


def classify_error(e: Exception) -> str:
    """把异常粗略分类（transient/permission/validation/permanent）供重试决策。

    分类只影响"是否重试"，不影响错误文本本身：transient（网络/
    超时/连接类）才有重试价值——同样的请求换个时刻可能成功；
    permission / validation 是确定性失败，重试必然同样结果；
    认不出的其余异常保守归为 permanent，一律不重试。
    urllib.error 延迟导入：仅分类网络异常时才需要它。
    """
    import urllib.error
    if isinstance(e, PermissionError):
        return "permission"
    if isinstance(e, (ValueError, TypeError)):
        return "validation"
    if isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError)):
        return "transient"
    return "permanent"


class ToolExecutor:
    """按统一执行链运行注册表中的工具。

    线程安全性：execute() 可被多线程并发调用；_pending 的读写始终
    持 _lock，保证"同名工具互斥"判断的原子性。不同名工具之间没有
    互斥，天然可以并行——互斥的对象是"同一个工具的共享外部状态"。
    """

    def __init__(self, registry: ToolRegistry):
        self.registry = registry
        self._pending: dict[str, Future] = {}   # 工具名 → 在途 Future（同名互斥用）
        self._lock = threading.Lock()           # 只保护 _pending 的并发访问

    def execute(self, name: str, arguments: dict, *,
                permissions: set | frozenset | None = None,
                approver=None, approval_handler=None, operation_ledger=None) -> str:
        """执行工具并返回文本。approver：None 且工具 requires_approval → 拒绝。

        参数：
            name / arguments：模型给出的工具名与参数对象。
            permissions：允许的工具名集合；None 表示调用方不做权限
                收敛，交给 policy 按默认规则裁决。
            approver：已有的审批凭证（Truthy = 已批准）。
            approval_handler：可选回调 (spec, arguments) → bool，在
                执行前同步征求用户批准；返回非 True 一律视为拒绝。

        返回：成功为处理后的结果文本；失败为 TOOL_ERROR /
            TOOL_PERMISSION_DENIED / TOOL_APPROVAL_REQUIRED 之一开头。
        失败模式：工具不存在 / 参数非 dict / 校验不过 / 未授权 /
            审批拒绝 / 重试耗尽，全部返回文本；唯一例外是 BudgetStop
            直接上抛——预算熔断必须中断整个循环，不能被当成普通
            工具错误吞掉。
        """
        # ---- 段落意图：查表 + 1) Schema Validation ----
        # 数据来源：registry 查 spec；schema.py 校验 arguments。
        # "工具不存在"的文本里附上可用工具清单，给模型改重试的线索。
        spec = self.registry.get(name)
        if spec is None:
            return f"{TOOL_ERROR} 没有名为 {name} 的工具。可用：{', '.join(t.name for t in self.registry.list())}"

        # 1) Schema Validation
        if not isinstance(arguments, dict):
            return f"{TOOL_ERROR} 参数必须是 object（工具：{name}）"
        err = validate_arguments(spec.parameters, arguments)
        if err:
            return f"{TOOL_ERROR} 参数校验失败：{err}（工具：{name}）"

        # ---- 段落意图：2)+3) Permission / Risk / Approval（统一走 control.policy）----
        # 三道闸门依次过：调用方的显式权限集 → 审批 handler 同步征求 →
        # policy 综合裁决。权限与审批是两个概念：权限回答"这个 Agent
        # 能用哪些工具"（相对稳定），审批回答"这一次具体调用放不放行"
        # （逐次把关）。缺审批凭证且无法当场征求时，返回
        # TOOL_APPROVAL_REQUIRED 而非 DENIED——前者是"可以补手续"。
        if permissions is not None and name not in permissions:
            return f"{TOOL_PERMISSION_DENIED} 未授权调用 {name}"
        if _requires_approval(spec) and not approver and approval_handler is not None:
            if approval_handler(spec, dict(arguments)) is not True:
                return f"{TOOL_PERMISSION_DENIED} 用户未批准工具 {name}"
            approver = True
        ok, reason = _policy_allowed(spec, permissions, approver)
        if not ok:
            if _requires_approval(spec) and not approver:
                return f"{TOOL_APPROVAL_REQUIRED} {reason}"
            return f"{TOOL_PERMISSION_DENIED} {reason}（工具：{name}）"

        # ---- 段落意图：4) Retry（仅 transient）→ 5) Timeout → 6) Execute → 7) 结果处理 ----
        # 循环次数 = retry_policy + 1（首次尝试 + 至多 N 次重试）。
        # 四种情况立即放弃重试：超时（后台可能还在跑）、有副作用
        # （重试=重复执行副作用）、非 transient 分类（重试无意义）、
        # 重试额度用尽。
        last_err: Exception | None = None
        for attempt in range(spec.retry_policy + 1):
            try:
                def invoke():
                    if spec.timeout:
                        return self._call_with_timeout(spec, arguments, spec.timeout)
                    return spec.func(**arguments)

                if spec.side_effect and operation_ledger is not None:
                    from src.harness.state.ops import OperationUnknown
                    try:
                        action = operation_ledger.execute_once(
                            name, arguments, invoke, keep_result=False, failure_is_unknown=True)
                    except OperationUnknown:
                        return f"{TOOL_ERROR} 副作用操作结果未知，需人工核实，未重复执行"
                    if action.mode == "replayed":
                        return "该副作用操作已成功执行，未重复执行"
                    if action.mode == "skipped_failed":
                        return f"{TOOL_ERROR} 该副作用操作之前失败，未重复执行"
                    result = action.result
                else:
                    result = invoke()
                # 7) 结果处理：成功路径同样要压缩，防大结果撑爆上下文
                return _process_result(name, result)
            except BudgetStop:
                raise  # 预算熔断不属于工具错误，必须穿透到 Agent 循环层
            except Exception as e:  # noqa: BLE001 —— 统一文本化
                last_err = e
                kind = classify_error(e)
                if (isinstance(e, ToolTimeoutError) or spec.side_effect
                        or kind != "transient" or attempt >= spec.retry_policy):
                    break
                time.sleep(0.1 * (attempt + 1))  # 线性退避：0.1s、0.2s…（量纲：秒）
        if isinstance(last_err, ToolTimeoutError):
            return f"{TOOL_ERROR} 工具 {name} 超时或上次调用仍在执行，请勿重复启动"
        return (f"{TOOL_ERROR} 工具 {name} 执行失败"
                f"（第 {attempt + 1} 次尝试失败，错误分类：{classify_error(last_err)}）")

    def _call_with_timeout(self, spec, arguments: dict, timeout: float) -> object:
        """在 daemon 线程里执行 spec.func，至多等待 timeout 秒（量纲：秒）。

        同名互斥：进入即检查该工具是否有未完成的在途调用，有则抛
        ToolTimeoutError 拒绝启动——Python 无法强杀线程，超时的旧调用
        可能还在共享外部状态（文件/网络连接），放行并发等于赌竞态。
        超时语义：fut.result(timeout=...) 到点抛 TimeoutError，转成
        ToolTimeoutError 后 execute() 不会再重试（见 break 条件）。
        """
        # daemon 不阻塞进程退出；它不提供强制终止或副作用撤销能力。
        # ---- 段落意图：持锁完成"同名互斥检查 + 登记新 Future" ----
        # 检查与登记必须是原子操作，否则两个线程可能同时通过检查、
        # 互相覆盖 _pending 里的登记，互斥即失效。
        with self._lock:
            previous = self._pending.get(spec.name)
            if previous is not None and not previous.done():
                raise ToolTimeoutError(f"工具 {spec.name} 的上次调用仍在执行，禁止重复启动")
            fut = Future()
            self._pending[spec.name] = fut

        # ---- 段落意图：worker 线程承载真正的工具调用 ----
        # copy_context() 把当前 contextvars（如 subagent 的深度/权限）
        # 带进新线程，保证 contextvars 驱动的护栏在工具线程里依然生效；
        # BaseException 连 KeyboardInterrupt 也记账，避免主线程拿到
        # 永远挂起的 Future。
        def worker():
            try:
                fut.set_result(spec.func(**arguments))
            except BaseException as e:
                fut.set_exception(e)

        threading.Thread(target=copy_context().run, args=(worker,), daemon=True).start()
        # ---- 段落意图：限时等待结果 ----
        # from None 切断异常链：外层只关心"这个工具超时了"，
        # 不需要看到 concurrent.futures 的内部 TimeoutError 细节。
        try:
            return fut.result(timeout=timeout)
        except TimeoutError:
            raise ToolTimeoutError(
                f"工具 {spec.name} 超时：超过 {timeout}s 未返回；后台调用可能仍在执行，未自动重试") from None
