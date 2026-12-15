"""根任务模型调用网关。先写调用意图再请求；账本不保存消息、密钥或响应正文。

架构位置（本模块是根任务所有模型调用的唯一关口）：
- 上游：AgentRuntime / 研究链 / 子任务驱动等，统一经 model_call() 发起调用；
- 下游：底层 llm 适配器（chat / chat_limited），落盘复用 run_store.write_json
  （request.json / ledger.json），成本估算复用 usage.estimate_cost_usd。

三个核心设计（教学要点）：
1. 意图先行：call() 先追加"status=started"条目并落盘，再发网络请求——
   进程中断时账本留下"发生过但结果未定"的调用记录而非凭空消失，
   完成后原位补上用量与成本。
2. 隐私与审计：账本条目只含元数据（模型/用途/token/成本/时延），
   不含消息、密钥、响应正文——敏感内容不落盘，审计链路仍然完整。
3. 预算预留（D2-02）：发请求前按估算冻结额度（reserve），完成后按实际结算
   （settle），确认未发请求则释放（release），两个并发申请不能超分同一份预算。

概念说明：
- JobLedger 是一个"根任务"（job 目录）的账本；同一 job 的调度/链/工具阶段
  调用共存于一份 ledger.json（D2-01，多阶段续接）；
- ACTIVE_JOB / RUN_ID / ROLE 是 contextvars：任意深度的调用点都能找到
  当前账本，而不必把 ledger 一路透传。
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
import inspect
from pathlib import Path
import json
import threading
import time
import uuid

from src.harness.run_store import write_json
from src.harness.usage import estimate_cost_usd

# contextvars 而非全局变量：并发/嵌套任务各持各的上下文，互不串账；
# default=None 意味着"不在任何根任务作用域内"，此时 model_call 裸调不记账
ACTIVE_JOB = ContextVar("active_job", default=None)
RUN_ID = ContextVar("model_run_id", default=None)
ROLE = ContextVar("model_role", default="agent")
# 价格表版本标记：估算价随时可能与官方脱节，账本带上版本便于事后复核口径
PRICE_VERSION = "legacy-estimates-b2-v1-unverified"


class BudgetStop(RuntimeError):
    """不能被规划/摘要的普通失败兜底吞掉。

    预算停止是"策略性停机"而非业务失败；若被宽泛的 except Exception
    当成普通错误吞掉，任务会在预算耗尽后继续花钱。调用方要么放行它
    向上传播，要么显式捕获后走降级收尾。
    """


@contextmanager
def job_scope(ledger):
    """把根账本绑到当前上下文（支持嵌套，退出恢复外层）。

    with 块内的 model_call() 自动记账到该 ledger；不在任何 job_scope 内时
    model_call 退化为裸 llm.chat（不记账、不限额），便于复用同一调用点。
    """
    token = ACTIVE_JOB.set(ledger)
    try:
        yield ledger
    finally:
        ACTIVE_JOB.reset(token)


@contextmanager
def role_scope(role):
    """临时覆盖调用角色（planner/worker/reviewer…），写入条目的 role 字段。

    角色是成本归因的关键维度——"哪个角色烧的钱"靠它事后统计。
    同样支持嵌套，退出恢复外层角色。
    """
    token = ROLE.set(role)
    try:
        yield
    finally:
        ROLE.reset(token)


class JobLedger:
    """一个根任务（job）的账本兼限流器。

    生命周期：编排器在调度前创建，贯穿 job 全程（同一 job 跨阶段/跨进程
    续写同一份 ledger.json，见 D2-01）。job_id 即目录名。
    字段：directory=job 目录；request=限额集（max_calls/max_output_tokens/
    max_seconds/max_cost/mode）；calls=调用条目；reservations=在途预算预留；
    stop_reason=首个触发的停机原因（粘性，先到先得不覆盖）。
    线程安全：进程内所有变更走 self.lock（RLock，同线程可重入）；
    跨进程靠"写前重读 + 原子文件替换"（_reload/write）达到最终一致。
    隐私不变式：条目只含元数据，绝不落消息、密钥或响应正文。
    """

    def __init__(self, directory: Path, request, *, clock=time.monotonic):
        """开启（或续接）一个 job 目录的账本。

        副作用：mkdir job 目录、写 request.json（限额快照 + 生效上限）与
        ledger.json（初始/续接状态）。clock 可注入假时钟供测试。
        """
        # ---- 段落意图：落定目录与限额请求（job_id 即目录名）----
        self.directory = directory
        # D1-02：目录可能由编排器"调度前预留"（只含 orchestration.json），
        # 防重复执行的检查在应用层 run() 入口（含执行产物即拒绝），这里允许复用。
        directory.mkdir(parents=True, exist_ok=True)
        self.request = request
        self.clock = clock
        # ---- 段落意图：唤醒感知时钟的参数（详细说明见 _clock）----
        # O-18：机器休眠/挂起时单调时钟照走，恢复后一次 check 即被 time_limit 误杀
        # （T10：有效模型时长约 29s、墙钟 elapsed=13970s）。单次模型调用受
        # timeout ≤ max_seconds 约束，超过 max_seconds+余量 的时钟间隔只可能是
        # 休眠/挂起——整段剔除，正常流逝照常累计。
        self._sleep_gap = max(float(request.max_seconds) + 60.0, 120.0)
        self._last_raw = clock()
        self._elapsed = 0.0
        self.started = self._clock()
        # ---- 段落意图：并发控制与账本容器（续接逻辑见下）----
        # B2在同一根任务内串行发起模型请求，避免费用/Token预留竞争。
        self.lock = threading.RLock()
        # D2-01：同一 job 目录的多阶段账本续接——调度、链、工具阶段的调用
        # 共存于一份根 ledger.json，逐笔可对应（不存在各自覆盖）。
        self.calls = []
        # D2-02：在途预算预留（发请求前冻结，完成后结算/释放；未知结果保守保留）。
        self.reservations = []
        # ---- 段落意图：续接旧账本（存在则继承，损坏则重来）----
        prior = directory / "ledger.json"
        if prior.exists():
            try:
                data = json.loads(prior.read_text(encoding="utf-8"))
                self.calls = list(data.get("calls", []))
                self.reservations = list(data.get("reservations", []))
            except ValueError:
                self.calls = []   # 损坏的历史账本不猜测，从头记录并保留告警位置
        # ---- 段落意图：运行状态字段与成本上限 ----
        self.run_ids = []
        self.closed = False
        self.stop_reason = None
        self.status = "running"
        # real 模式未显式给预算时给保守默认上限（$0.05）：教训是无上限+循环失控
        # 的代价极高；mock 模式价格为 0，不需要成本上限
        self.max_cost = request.max_cost if request.max_cost is not None else (0.05 if request.mode == "real" else None)
        # ---- 段落意图：落盘请求快照与初始账本 ----
        snapshot = request.snapshot() if hasattr(request, "snapshot") else asdict(request)
        # 请求本身也可审计：事后必须能回答"当时到底设了什么限额、生效值是多少"
        write_json(directory / "request.json", snapshot | {"effective_max_cost": self.max_cost})
        self.write()

    @property
    def job_id(self):
        # job_id 不单独存字段：目录名即身份，天然避免两处不一致
        return self.directory.name

    def _clock(self):
        """唤醒感知的预算时钟：相邻两次读数的间隔超过 sleep_gap 即视为休眠段，
        整段剔除；其余照常累计。返回修正后的累计运行秒数（原点=账本创建）。

        背景（O-18）：time_limit 限的是"有效模型时长"，不是墙钟——
        笔记本合盖休眠不应吞掉模型的剩余时间预算。
        """
        now = self.clock()
        delta = now - self._last_raw
        self._last_raw = now
        if delta <= self._sleep_gap:
            self._elapsed += delta
        return self._elapsed

    def _model_calls(self):
        """参与调用数/Token/未知统计的条目（child_run 汇总与 search 记账不计调用次数）。"""
        return [c for c in self.calls if c.get("kind") not in ("child_run", "search")]

    def summary(self):
        """组装账本全量视图（write 的载荷，也是 check 的判定依据）。

        关键字段口径：estimated_cost_usd 仅当所有模型调用定价与用量皆已知时
        才非 None，否则置 None 并配 unknown_usage_calls 让消费方自行判断可信度；
        reserved_usd 是在途未结算的预留额（check 时与已入账成本原子合并）。
        """
        model_calls = self._model_calls()
        # known 含 child_run/search（它们也花钱）；uncertain 只按模型调用计——
        # 汇总条目天然"用量已知"，不构成不可信因素
        known = sum(c.get("estimated_cost_usd") or 0 for c in self.calls)
        uncertain = sum(c.get("usage_complete") is not True or c.get("estimated_cost_usd") is None
                        for c in model_calls)
        return {"schema_version": 1, "root_job_id": self.job_id, "status": self.status,
                "stop_reason": self.stop_reason, "mode": self.request.mode,
                "run_ids": list(self.run_ids), "call_count": len(model_calls),
                "prompt_tokens": sum(c.get("prompt_tokens") or 0 for c in model_calls),
                "output_tokens": sum(c.get("completion_tokens") or 0 for c in model_calls),
                "known_estimated_cost_usd": known,
                "reserved_usd": self._reserved_total(),
                "reservations": self.reservations,
                "estimated_cost_usd": None if uncertain else known,
                "unknown_usage_calls": uncertain, "price_version": PRICE_VERSION,
                "elapsed_seconds": round(self._clock() - self.started, 4),
                "limits": {"max_calls": self.request.max_calls,
                           "max_output_tokens": self.request.max_output_tokens,
                           "max_seconds": self.request.max_seconds, "max_cost": self.max_cost},
                "calls": self.calls}

    def record_search(self, *, provider, query, urls=None, elapsed_seconds=0.0,
                      cost_usd=None, error=""):
        """D3-01：一次搜索调用的记账条目（kind=search；不计模型调用次数）。

        不占 call_limit 名额但成本计入总账（known 汇总含本类条目）——
        搜索也是真实开销，必须进入根预算视野。error 截断到 200 字符：
        报错信息可能极长，账本条目要控制体积。副作用：追加条目并落盘。
        """
        with self.lock:
            self._reload()
            self.calls.append({
                "call_id": uuid.uuid4().hex, "root_job_id": self.job_id,
                "kind": "search", "purpose": "search", "provider": provider,
                "query": query, "urls": list(urls or []), "error": error[:200],
                "elapsed_seconds": round(elapsed_seconds, 3),
                "estimated_cost_usd": cost_usd,
                "status": "failed" if error else "completed",
                "usage_complete": True, "prompt_tokens": 0, "completion_tokens": 0})
            self.write()

    def record_child_run(self, *, child_job_id, role, draft_level=None,
                         cost_usd=None, attempts=1):
        """D2-01：子任务运行的成本汇总入根账本（不计模型调用次数，费用计入根预算）。

        子任务有自己的 job 目录与账本，但预算主权在根：这里只记"汇总条目"
        （token 明细留在子账本），根预算据此感知子任务花费。
        draft_level/attempts 保留写作分档与重试信息，供复盘"哪一档烧钱"。
        副作用：追加条目并落盘。
        """
        with self.lock:
            self.calls.append({
                "call_id": uuid.uuid4().hex, "root_job_id": self.job_id,
                "child_job_id": child_job_id, "kind": "child_run",
                "purpose": "child_run", "role": role or "child",
                "status": "completed", "usage_complete": True,
                "draft_level": draft_level, "attempts": attempts,
                "estimated_cost_usd": cost_usd,
                "prompt_tokens": 0, "completion_tokens": 0})
            self.write()

    # ---- D2-02：原子预留 / 结算 / 释放 --------------------------------------
    def _reload(self):
        """合并其他账本句柄对同一文件的变动（写前重读；文件原子替换保证不撕裂）。

        多个句柄/进程指向同一 job 目录时，各自内存里的 calls 只是副本；
        写前重读是"先合并再追加"的关键一步，否则后写者会覆盖掉先写者的条目。
        损坏（ValueError）时静默放弃重读：内存副本此刻往往比文件更完整，
        随后的 write 会把完整状态写回，相当于自愈。
        """
        prior = self.directory / "ledger.json"
        if prior.exists():
            try:
                data = json.loads(prior.read_text(encoding="utf-8"))
                self.calls = list(data.get("calls", []))
                self.reservations = list(data.get("reservations", []))
            except ValueError:
                pass

    def _reserved_total(self):
        # 只统计 status=reserved（在途）的预留：已结算的金额已进 calls 的 known，
        # 再算一遍会双计
        return sum(r["cost_usd"] for r in self.reservations
                   if r["status"] == "reserved")

    def reserve(self, cost_usd, *, purpose, ref_id=""):
        """发请求前原子冻结预算；余量不足立即 BudgetStop（两个并发申请不能超分）。

        防超分的核心公式：已入账 known + 在途 active + 本次申请 > 上限 => 拒绝。
        返回预留 id（供 settle/release 配对）。1e-9 是浮点累加误差容差——
        美元尺度下可忽略，但能防止"恰好等于上限"被误拒。
        副作用：追加预留条目并立即落盘（预留状态也随崩溃存活）。
        """
        with self.lock:
            self._reload()
            active = self._reserved_total()
            known = sum(c.get("estimated_cost_usd") or 0 for c in self.calls)
            if self.max_cost is not None and (
                    self.max_cost <= 0
                    or known + active + cost_usd > self.max_cost + 1e-9):
                # 零预算没有任何可预留额度：零预算零请求
                self.stop_reason = self.stop_reason or "cost_limit"
                self.write()
                raise BudgetStop(
                    f"根任务预算预留失败：已用 {known:.4f} + 在途 {active:.4f}，"
                    f"需预留 {cost_usd:.4f}，上限 {self.max_cost}")
            rid = uuid.uuid4().hex
            self.reservations.append({"id": rid, "cost_usd": cost_usd,
                                      "purpose": purpose, "ref_id": ref_id,
                                      "status": "reserved"})
            self.write()
            return rid

    def settle(self, reservation_id, actual_cost_usd, *, child_job_id="",
               role="child", draft_level=None, attempts=1):
        """完成后结算：实际费用入账；未知（None）按预留额保守入账并标记不完整。

        失败且确认未花费时以 actual_cost_usd=0 结算；不能把预留"重置"回可用额度
        之后又当作未发生——一切以入账条目为准。

        预留 id 不存在或已非 reserved 时静默返回（幂等：重复结算不重复入账）。
        conservative=True 标记"按预留额虚高入账"的条目，复盘时一眼可辨。
        副作用：改预留状态、追加 child_run 入账条目并落盘。
        """
        with self.lock:
            self._reload()
            # ---- 段落意图：找到目标预留并翻状态（找不到即幂等返回）----
            reserved_amount = None
            for r in self.reservations:
                if r["id"] == reservation_id and r["status"] == "reserved":
                    # settled_unknown = 结果未知：额度不退，按预留额保守占用
                    r["status"] = ("settled" if actual_cost_usd is not None
                                   else "settled_unknown")
                    r["actual_cost_usd"] = actual_cost_usd
                    reserved_amount = r["cost_usd"]
                    break
            if reserved_amount is None:
                return
            # ---- 段落意图：入账（未知实费时按预留额入账，宁高勿低）----
            entry_cost = (actual_cost_usd if actual_cost_usd is not None
                          else reserved_amount)
            self.calls.append({
                "call_id": uuid.uuid4().hex, "root_job_id": self.job_id,
                "child_job_id": child_job_id, "kind": "child_run",
                "purpose": "child_run", "role": role,
                "status": "completed", "usage_complete": actual_cost_usd is not None,
                "conservative": actual_cost_usd is None,
                "draft_level": draft_level, "attempts": attempts,
                "estimated_cost_usd": entry_cost,
                "prompt_tokens": 0, "completion_tokens": 0})
            self.write()

    def release(self, reservation_id):
        """释放预留（确认未发出请求时使用）；已结算/未知的不允许释放。

        只有 reserved 状态可翻成 released——settled/settled_unknown 的钱
        已经（或可能已经）花掉，释放它们等于凭空回收预算。幂等：重复释放
        无效果。副作用：改状态并落盘。
        """
        with self.lock:
            self._reload()
            for r in self.reservations:
                if r["id"] == reservation_id and r["status"] == "reserved":
                    r["status"] = "released"
                    break
            self.write()

    def write(self):
        # 全量 summary 原子替换：账本文件任何时刻读出来都是完整自洽的一版，
        # 即使略微落后于内存也无妨（下一次 write 补上）
        write_json(self.directory / "ledger.json", self.summary())

    def check(self, llm=None, *, new_call=True):
        """统一停机判定（call() 每次请求前调用；也可在非调用时机手动巡检）。

        停机原因（首个命中生效；stop_reason 粘性，先到者不被覆盖）：
        job_closed / time_limit（唤醒感知时钟）/ call_limit（new_call=True 才查，
        巡检时机不应因"将要发起调用"的口径误停）/ output_token_limit /
        cost_limit（已入账 + 在途预留原子合并判定）/ usage_unknown（存在用量
        未知的调用）/ price_unknown（真实模式定价未知，成本可控性无从谈起）。
        命中即：落盘 stop_reason 并抛 BudgetStop。llm 传入时顺带校验其定价
        （mock 免检——价格恒为 0）。
        """
        # ---- 段落意图：按优先级收集停机原因（先到先得）----
        s = self.summary()
        model_calls = self._model_calls()
        reason = self.stop_reason
        if self.closed:
            reason = reason or "job_closed"
        elif self._clock() - self.started >= self.request.max_seconds:
            reason = reason or "time_limit"
        elif new_call and len(model_calls) >= self.request.max_calls:
            reason = reason or "call_limit"
        elif s["output_tokens"] >= self.request.max_output_tokens:
            reason = reason or "output_token_limit"
        elif self.max_cost is not None and (s["known_estimated_cost_usd"]
                                            + self._reserved_total()) >= self.max_cost:
            reason = reason or "cost_limit"
        elif any(c.get("usage_complete") is not True for c in model_calls):
            reason = reason or "usage_unknown"
        elif self.max_cost is not None and (s["unknown_usage_calls"] or (llm is not None
                and getattr(llm, "run_mode", None) != "mock"
                and estimate_cost_usd(llm.model_name, 0, 0) is None)):
            reason = reason or "price_unknown"
        # ---- 段落意图：命中即持久化原因并硬停 ----
        if reason:
            self.stop_reason = reason
            self.write()
            raise BudgetStop("根任务已停止：" + reason)

    def register_run(self, run_id):
        """登记与本 job 关联的 run_id（ledger.json 与 run 目录 trace/usage 可互查）。"""
        with self.lock:
            self.run_ids.append(run_id)
            self.write()

    def call(self, llm, messages, tools, purpose, role, *, disable_thinking=False):
        """根任务模型调用的唯一入口：先写调用意图，再发请求，事后原位结算。

        流程：check 预算（可抛 BudgetStop）→ 追加 status=started 条目并落盘
        （意图先行）→ 发请求（chat_limited 适配器会吃到剩余输出 token 预算与
        剩余时间预算）→ 按用量原位更新条目。
        失败模式：适配器异常会先把条目标为 failed 再重抛——mock 失败记为
        已知零成本；真实失败记 call_failed_usage_unknown（"是否被计费"无法
        确定，保守停机）。BaseException 连 KeyboardInterrupt 也记账后重抛，
        中断现场不丢账。返回值：llm 适配器的回复对象（非账本数据）。
        """
        with self.lock:
            # ---- 段落意图：预算预检 + 写调用意图（意图先行）----
            self.check(llm)
            mock = getattr(llm, "run_mode", None) == "mock"
            entry = {"call_id": uuid.uuid4().hex, "root_job_id": self.job_id,
                     "run_id": RUN_ID.get(), "role": role or ROLE.get(), "purpose": purpose,
                     "provider": getattr(llm, "provider", "unknown"), "model": llm.model_name,
                     "mode": getattr(llm, "run_mode", "custom"), "status": "started",
                     "usage_complete": False, "estimated_cost_usd": None}
            self.calls.append(entry)
            self.write()  # 失败时不发请求；进程中断时保留未确定的调用意图。
            started = self._clock()
            try:
                # ---- 段落意图：发请求（把全局限额折算成本次调用的局部限额）----
                if hasattr(llm, "chat_limited"):
                    # 剩余输出额度 = 上限 - 已产出，让适配器在自己那侧截断，
                    # 而不是超了再在这里报停
                    remaining = self.request.max_output_tokens - self.summary()["output_tokens"]
                    options = dict(messages=messages, tools=tools, max_tokens=remaining,
                        timeout=max(0.001, self.request.max_seconds - (self._clock() - self.started)))
                    # Q4-D1：适配器不支持该参数时静默降级（只多花 token，不影响正确性）；
                    # 用签名检查而非 try/TypeError，避免吞掉适配器内部的类型错误。
                    if disable_thinking and _accepts_disable_thinking(llm.chat_limited):
                        options["disable_thinking"] = True
                    reply = llm.chat_limited(**options)
                else:
                    # 旧适配器无 chat_limited：退化为不限额调用，靠 check 事后兜底
                    reply = llm.chat(messages, tools=tools)
                # ---- 段落意图：用量结算，原位补全条目 ----
                usage = reply.usage or {}
                # 用量完整性：非负整数且非 bool（bool 是 int 子类，会伪装成 0/1）
                complete = all(isinstance(usage.get(k), int) and not isinstance(usage[k], bool)
                               and usage[k] >= 0 for k in ("prompt_tokens", "completion_tokens"))
                # mock 缺用量按 0 处理（无真实消耗）；真实缺用量保持 None——
                # 三态（值/0/None）分别对应 确定/免费/未知
                prompt = usage.get("prompt_tokens") if complete else (0 if mock else None)
                output = usage.get("completion_tokens") if complete else (0 if mock else None)
                entry.update(status="completed", usage_complete=complete or mock,
                             prompt_tokens=prompt, completion_tokens=output,
                             estimated_cost_usd=0.0 if mock else estimate_cost_usd(llm.model_name, prompt, output) if complete else None)
                return reply
            except BaseException as e:
                # ---- 段落意图：失败记账（区分 mock 与真实的可确定性）----
                entry.update(status="failed", error_type=type(e).__name__)
                if mock:
                    # Mock 适配器失败没有真实消耗：已知零成本，不污染未知用量账
                    entry.update(usage_complete=True, prompt_tokens=0,
                                 completion_tokens=0, estimated_cost_usd=0.0)
                else:
                    self.stop_reason = "call_failed_usage_unknown"
                raise
            finally:
                # ---- 段落意图：无论成败都补时延并落盘（崩溃也留痕）----
                entry["elapsed_seconds"] = round(self._clock() - started, 4)
                self.write()

    def finish(self, status):
        """关闭账本（status 落档；closed 置位后 check 一律以 job_closed 停机）。"""
        with self.lock:
            self.status = status
            self.closed = True
            self.write()


def check_root_budget(*, new_call=False):
    """任意位置可用的预算巡检入口（如长工具链中途）：从 contextvars 取当前账本。

    不在任何 job_scope 内时静默跳过（无账本=不限额）。默认 new_call=False：
    巡检不占用"新调用"口径，避免 call_limit 被非调用时机误触发。
    """
    ledger = ACTIVE_JOB.get()
    if ledger:
        with ledger.lock:
            ledger.check(new_call=new_call)


def _accepts_disable_thinking(func) -> bool:
    """适配器显式声明 disable_thinking 参数，或用 **kwargs 透传时才下发该参数。

    签名检查发生在调用前，失败模式下限明确；相比 try/TypeError 探测，
    不会把适配器内部真正的类型错误误判为"参数不支持"。
    """
    params = inspect.signature(func).parameters
    if "disable_thinking" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _assemble_messages(messages: list[dict], *, total_budget: int = 6000,
                       tools=None) -> tuple[list[dict], dict]:
    """D4-01：非工具续轮的模型调用统一过 Context Builder。

    AgentRuntime 已完成组装的消息带 <<CONTEXT>> 标记或包含 tool 配对时原样跳过；
    研究链等普通 system/user 提示词会原样重组并经过统一的限窗/修剪逻辑。

    返回 (消息列表, 组装统计)；统计 dict 用 already_assembled/context_assembled
    标记走了哪条路径，供调用方记录与调试。纯函数，不改入参。
    """
    from src.harness.context.budget import estimate_payload

    if estimate_payload(messages) + (estimate_payload(tools) if tools else 0) > total_budget:
        raise BudgetStop(f"模型请求超过 {total_budget} 的上下文估算预算")
    if not messages:
        return messages, {}
    # ---- 段落意图：识别"已组装"的消息，跳过重复组装 ----
    # 工具续轮的消息序列含 role=tool 或 tool_calls 配对，重组会破坏配对关系，
    # 必须原样透传；<<CONTEXT>> 标记是 AgentRuntime 组装完成的印章
    if any(m.get("role") == "tool" or m.get("tool_calls") for m in messages):
        return messages, {"already_assembled": 1}
    if any("<<CONTEXT>>" in str(m.get("content") or "") for m in messages):
        return messages, {"already_assembled": 1}
    # ---- 段落意图：定位最后一条 user 消息，切出 system / 历史 / 当前轮 ----
    last_user = -1
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") == "user":
            last_user = index
            break
    if last_user < 0:
        # 没有 user 趈息（如纯 system 预热调用）无从重组，原样透传
        return messages, {}
    system_parts = [str(m.get("content") or "") for m in messages[:last_user]
                    if m.get("role") == "system"]
    history = [m for m in messages[:last_user] if m.get("role") != "system"]
    # ---- 段落意图：交给 Context Builder 统一限窗/修剪（延迟导入避免环）----
    from src.harness.context.builder import compose_context
    assembled, stats = compose_context(
        str(messages[last_user].get("content") or ""), [], history=history,
        total_budget=total_budget, base_system="\n\n".join(system_parts),
        tool_schemas=tools, enforce_budget=True)
    return assembled, {"context_assembled": 1, **stats}


def model_call(llm, messages, tools=None, *, purpose="agent", role=None,
               disable_thinking=False, context_budget=None, assembled=False):
    """推荐给各链路的统一调用点：先过 Context Builder，再视作用域记账。

    不在 job_scope 内（无账本）时退化为裸 llm.chat——调用方无需分支判断，
    这是 contextvars 设计带来的好处：同一份代码在"受管/裸跑"两种环境通用。
    """
    if assembled:
        from src.harness.context.budget import estimate_payload

        if (estimate_payload(messages) + (estimate_payload(tools) if tools else 0)
                > (context_budget or 12000)):
            raise BudgetStop("模型请求超过运行时上下文估算预算")
    else:
        messages, _ = _assemble_messages(messages, tools=tools,
                                         total_budget=context_budget or 6000)
    ledger = ACTIVE_JOB.get()
    if ledger is None:
        return llm.chat(messages, tools=tools)
    return ledger.call(llm, messages, tools, purpose, role,
                       disable_thinking=disable_thinking)
