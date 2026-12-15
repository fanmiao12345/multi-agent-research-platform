# -*- coding: utf-8 -*-
"""
harness/state/queue.py —— 有界任务队列与持久化租约（S4-03/06）

- 提交即落库（queued）；领取 = 单条原子 UPDATE（WHERE 子查询 LIMIT 1），
  只有 queued / interrupted，或"租约已过期的 running / waiting_human /
  cancel_requested"能被领取 → 禁止两个执行者同时恢复同一任务（进程内由
  写锁串行，跨进程由 UPDATE 原子性兜底）；
- D8-04：缺关键条件的任务用 HOLD_FOR_INPUT（waiting_input）挂起——它不是
  可领取状态，用户补充后 requeue 回 queued 才由 worker 执行；
- 领取后租约需心跳续期；进程崩溃后租约过期 → startup_scan 标记 interrupted；
- 取消分两段：queued 直接 cancelled（stopped）；运行中只置 cancel_requested
  （requested），由执行边界检查后收敛为 cancelled/partial（S4-06）。

租约时间使用数据库时钟样式的 Unix 秒；lease_expires 小于当前时间才表示可
接管。所有领取/释放/心跳都以任务 id + owner 做条件更新，调用者不能仅凭
内存判断自己仍拥有租约。数据库是唯一权威状态源，Worker 重启先扫描租约。
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass

from src.harness.state import states
from src.harness.state.db import StateDb

_ELIGIBLE = ("status IN (?, ?) OR "
             "(status IN (?, ?, ?) AND lease_expires < ?)")

# D8-04 待输入挂起状态：队列级状态，不进入 states.ALL 状态机；worker 不领取，
# 用户补充后由 requeue 回到 queued（Web/CLI 都按这个词展示"待补充"）。
HOLD_FOR_INPUT = "waiting_input"


@dataclass
class QueueClaim:
    """一次成功领取的快照，也是执行者持有租约的凭据。

    字段复制 queue 行中的请求与上下文，后续执行不依赖可变内存；
    ``status`` 统一为 running，``previous_status`` 保留领取前状态用于判断
    这是普通执行、崩溃恢复还是重启前的人工等待。
    """
    job_id: str
    session_id: str
    kind: str
    stage: str
    request_json: str
    status: str
    cancel_requested: bool
    lease_owner: str
    message: str = ""
    parent_job_id: str = ""
    plan_version: int = 1
    # 领取前的队列状态（running/interrupted/queued/...），供恢复入口区分
    # “中断任务”和“重启前仍在等待审批”的任务，避免把后者自动重放。
    previous_status: str = ""

    def as_dict(self) -> dict:
        """转换为不含 request_json 的公开摘要，供 API/报告使用。"""
        return {"job_id": self.job_id, "session_id": self.session_id,
                "kind": self.kind, "stage": self.stage, "status": self.status,
                "cancel_requested": self.cancel_requested,
                "lease_owner": self.lease_owner, "message": self.message,
                "parent_job_id": self.parent_job_id,
                "plan_version": self.plan_version,
                "previous_status": self.previous_status}


class JobQueue:
    """SQLite 支撑的有界任务队列。

    实例只包裹共享 StateDb，不缓存领取结果。提交、领取、心跳、释放和扫描
    各自使用短事务；跨进程竞争由带条件的 UPDATE 解决。调用者必须在执行结束
    或放弃时 ``release`` 或重新排队，否则只能等待租约过期后由启动扫描接管。
    """

    def __init__(self, db: StateDb):
        """绑定一个共享状态库。"""
        self.db = db

    # ---- 提交 ------------------------------------------------------------
    def submit(self, *, job_id: str | None = None, session_id: str = "",
               kind: str = "agent", request: dict, stage: str = "",
               parent_job_id: str = "", plan_version: int = 1,
               waiting_input: bool = False) -> str:
        """持久化一个新任务并返回 job_id。

        调用方可传入预生成 id（编排根任务/改稿需要），否则自动生成；重复 id
        转为明确 StateDbError，不能静默覆盖。请求快照必须可 JSON 序列化，
        需要补充信息时直接以 waiting_input 入库；否则为 queued。租约字段清零。
        """
        job_id = job_id or ("job_" + uuid.uuid4().hex)
        import json
        now = self.db.now()
        try:
            with self.db.write_tx() as conn:
                conn.execute(
                    "INSERT INTO jobs(job_id, session_id, kind, status, stage,"
                    " request_json, parent_job_id, plan_version, stage_history_json,"
                    " cancel_requested, lease_owner, lease_expires,"
                    " error, message, created_at, updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,'[]',0,'',0,'','',?,?)",
                    (job_id, session_id, kind, HOLD_FOR_INPUT if waiting_input else states.QUEUED, stage,
                     json.dumps(request, ensure_ascii=False), parent_job_id,
                     int(plan_version), now, now))
        except Exception as e:
            from src.harness.state.db import StateDbError
            if "UNIQUE" in str(e).upper():
                raise StateDbError(f"任务已存在，禁止重复提交：{job_id}") from e
            raise
        return job_id

    # ---- 领取/租约 -------------------------------------------------------
    def claim(self, owner: str, *, lease_seconds: float = 120.0,
              limit: int = 1) -> list[QueueClaim]:
        """原子领取最多 ``limit`` 条可执行任务并写入租约。

        候选优先按创建时间；每条都先查候选，再用带原状态和租约条件的 UPDATE
        抢占。UPDATE 未命中说明被其他执行者抢先，继续下一条。正常 queued /
        interrupted 可领，running/waiting_human/cancel_requested 仅在租约过期
        时可领。返回的 claim 是执行者后续释放的依据。
        """
        now = self.db.now()
        rows = []
        for _ in range(limit):
            with self.db.write_tx() as conn:
                candidate = conn.execute(
                    "SELECT job_id, session_id, kind, stage, request_json,"
                    " status, cancel_requested, parent_job_id, plan_version"
                    " FROM jobs WHERE "
                    + _ELIGIBLE + " ORDER BY created_at, rowid LIMIT 1",
                    (states.QUEUED, states.INTERRUPTED,
                     states.RUNNING, states.WAITING_HUMAN,
                     states.CANCEL_REQUESTED, now)).fetchone()
                if candidate is None:
                    break
                updated = conn.execute(
                    "UPDATE jobs SET status=?, lease_owner=?, lease_expires=?,"
                    " updated_at=? WHERE job_id=? AND status IN (?,?,?,?,?) "
                    "AND lease_expires < ?",
                    (states.RUNNING, owner, now + lease_seconds, now,
                     candidate["job_id"], states.QUEUED, states.INTERRUPTED,
                     states.RUNNING, states.WAITING_HUMAN,
                     states.CANCEL_REQUESTED, now))
                if updated.rowcount != 1:
                    continue  # 被其他执行者抢先：跳过该候选
            rows.append(QueueClaim(
                job_id=candidate["job_id"], session_id=candidate["session_id"],
                kind=candidate["kind"], stage=candidate["stage"],
                request_json=candidate["request_json"],
                status=states.RUNNING,
                cancel_requested=bool(candidate["cancel_requested"]),
                lease_owner=owner,
                parent_job_id=candidate["parent_job_id"] or "",
                plan_version=int(candidate["plan_version"] or 1),
                previous_status=candidate["status"]))
        return rows

    def heartbeat(self, owner: str, job_id: str, *, lease_seconds: float) -> bool:
        """延长仍有效的租约；过期的租约不能复活。"""
        with self.db.write_tx() as conn:
            now = self.db.now()
            cursor = conn.execute(
                "UPDATE jobs SET lease_expires=?, updated_at=? WHERE job_id=? "
                "AND lease_owner=? AND lease_expires>=? AND status IN (?, ?, ?)",
                (now + lease_seconds, now, job_id, owner, now,
                 states.RUNNING, states.WAITING_HUMAN, states.CANCEL_REQUESTED))
            return cursor.rowcount == 1

    def update_claim_stage(self, owner: str, job_id: str, stage: str) -> bool:
        """只允许持有有效租约的执行者写入运行阶段。"""
        with self.db.write_tx() as conn:
            now = self.db.now()
            cursor = conn.execute(
                "UPDATE jobs SET stage=?, updated_at=? WHERE job_id=? "
                "AND lease_owner=? AND lease_expires>=? AND status IN (?, ?, ?)",
                (stage, now, job_id, owner, now,
                 states.RUNNING, states.WAITING_HUMAN, states.CANCEL_REQUESTED))
            return cursor.rowcount == 1

    def release(self, owner: str, job_id: str, *, to: str,
                stage: str = "", error: str = "", message: str = "") -> None:
        """执行者主动交回终态（partial 也是终态）；迁移必须合法。

        只有持有租约的执行者能释放。迁移先按状态机验证，再清空租约并写结束
        原因；错误文本由调用方截断，不能携带密钥/响应正文。
        """
        states.validate(to)
        with self.db.write_tx() as conn:
            now = self.db.now()
            current = conn.execute(
                "SELECT status FROM jobs WHERE job_id=? AND lease_owner=? AND lease_expires>=?",
                (job_id, owner, now)).fetchone()
            if current is None:
                raise states.StateError(
                    f"无法结束任务 {job_id}：执行租约已失效或任务不存在")
            if states.is_terminal(current["status"]):
                raise states.StateError(f"任务 {job_id} 已是终态 {current['status']}")
            states.transition(current["status"], to)
            cursor = conn.execute(
                "UPDATE jobs SET status=?, stage=?, lease_owner='',"
                " lease_expires=0, error=?, message=?, updated_at=?"
                " WHERE job_id=? AND lease_owner=? AND lease_expires>=? AND status=?",
                (to, stage, error, message, now, job_id, owner, now, current["status"]))
            if cursor.rowcount != 1:
                raise states.StateError(f"无法结束任务 {job_id}：执行租约或状态已改变")

    def update_progress(self, job_id: str, *, stage: str = "",
                       plan_version: int | None = None, message: str = "") -> None:
        """持久化阶段/计划版本，并追加可审计的阶段历史。

        损坏的历史 JSON 会被当作空历史重建，避免单次展示故障阻止进度更新；
        这不是数据修复，原始损坏信息不会回写。任务不存在抛 LookupError。
        """
        import json
        now = self.db.now()
        with self.db.write_tx() as conn:
            row = conn.execute(
                "SELECT stage_history_json FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise LookupError(job_id)
            try:
                history = json.loads(row["stage_history_json"] or "[]")
            except ValueError:
                history = []
            if stage:
                history.append({"stage": stage, "at": now})
            if plan_version is None:
                conn.execute(
                    "UPDATE jobs SET stage=?, stage_history_json=?, message=?, updated_at=? WHERE job_id=?",
                    (stage or "", json.dumps(history, ensure_ascii=False), message, now, job_id))
            else:
                conn.execute(
                    "UPDATE jobs SET stage=?, plan_version=?, stage_history_json=?, message=?, updated_at=? WHERE job_id=?",
                    (stage or "", int(plan_version), json.dumps(history, ensure_ascii=False), message, now, job_id))

    def merge_request(self, job_id: str, patch: dict) -> None:
        """把补充答案等字段浅合并进持久化请求快照。

        先读取再 update，属于展示/输入合并用途；调用方应保证 patch 不覆盖
        关键安全边界。任务不存在抛 LookupError，损坏 request_json 从空对象
        恢复会导致原字段丢失，因此调用前应确认快照可用。
        """
        import json
        with self.db.write_tx() as conn:
            row = conn.execute(
                "SELECT request_json FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise LookupError(job_id)
            try:
                payload = json.loads(row["request_json"] or "{}")
            except ValueError:
                payload = {}
            payload.update(patch or {})
            conn.execute(
                "UPDATE jobs SET request_json=?, updated_at=? WHERE job_id=?",
                (json.dumps(payload, ensure_ascii=False), self.db.now(), job_id))

    # ---- D8-04 待输入挂起 / 补充后回队 -----------------------------------
    def hold_for_input(self, job_id: str) -> None:
        """缺关键条件：把刚提交的 queued 任务挂起为 waiting_input，避免 worker 抢先执行。"""
        with self.db.write_tx() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET status=?, updated_at=? WHERE job_id=? AND status=?",
                (HOLD_FOR_INPUT, self.db.now(), job_id, states.QUEUED))
            if cursor.rowcount != 1:
                raise states.StateError(
                    f"任务 {job_id} 不在 queued，不能挂起为待输入")

    def enqueue_recovery(self, job_id: str) -> bool:
        """显式重新提交可恢复的研究任务；一次请求只能获得一次入队机会。"""
        with self.db.write_tx() as conn:
            now = self.db.now()
            cursor = conn.execute(
                "UPDATE jobs SET status=?, stage='recovery_queued', cancel_requested=0,"
                " lease_owner='', lease_expires=0, error='', message='', updated_at=?"
                " WHERE job_id=? AND kind='research' AND status IN (?, ?, ?, ?)"
                " AND lease_owner='' AND error!='approval_not_persistent'",
                (states.QUEUED, now, job_id, states.FAILED, states.PARTIAL,
                 states.CANCELLED, states.INTERRUPTED))
            return cursor.rowcount == 1

    def requeue(self, job_id: str, *, stage: str = "queued", message: str = "") -> None:
        """补充信息后回到队列：waiting_input/queued → queued，等 worker 领取。"""
        with self.db.write_tx() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET status=?, stage=?, message=?, updated_at=?"
                " WHERE job_id=? AND status IN (?, ?)",
                (states.QUEUED, stage, message, self.db.now(), job_id,
                 HOLD_FOR_INPUT, states.QUEUED))
            if cursor.rowcount != 1:
                raise states.StateError(
                    f"任务 {job_id} 不在等待补充状态，不能重新入队")

    # ---- 取消（S4-06 分两段） ---------------------------------------------
    def request_cancel(self, job_id: str) -> dict:
        """queued/waiting_input → 直接 cancelled（stopped）；运行中 → 只记 cancel_requested。"""
        with self.db.write_tx() as conn:
            row = conn.execute(
                "SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise LookupError(f"任务不存在：{job_id}")
        # 尚未开始/等待补充的任务没有执行边界，可以立即标记终态。
        if row["status"] in (states.QUEUED, HOLD_FOR_INPUT):
            with self.db.write_tx() as conn:
                conn.execute(
                    "UPDATE jobs SET status=?, updated_at=? WHERE job_id=?",
                    (states.CANCELLED, self.db.now(), job_id))
            return {"status": "stopped", "state": states.CANCELLED}
        if states.is_terminal(row["status"]):
            return {"status": "already_final", "state": row["status"]}
        # 运行中只发信号；已经中断的任务不再改写为运行中取消状态。
        with self.db.write_tx() as conn:
            conn.execute(
                "UPDATE jobs SET cancel_requested=1, status=?, updated_at=? "
                "WHERE job_id=? AND status NOT IN (?,?,?,?,?)",
                (states.CANCEL_REQUESTED, self.db.now(), job_id,
                 states.COMPLETED, states.FAILED, states.CANCELLED,
                 states.PARTIAL, states.INTERRUPTED))
        return {"status": "requested", "state": states.CANCEL_REQUESTED}

    def resume_after_stop(self, job_id: str, *, outcome: str,
                          stage: str = "", message: str = "") -> None:
        """执行边界看到 cancel_requested 后收敛为终态（S4-06 的"已停止"）。"""
        if outcome not in (states.CANCELLED, states.PARTIAL, states.COMPLETED):
            raise states.StateError(
                f"停止后的收敛结果只能是 cancelled/partial/completed：{outcome}")
        with self.db.write_tx() as conn:
            row = conn.execute(
                "SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise LookupError(job_id)
            if states.is_terminal(row["status"]):
                raise states.StateError(
                    f"任务 {job_id} 已是终态 {row['status']}，不能重复收敛")
            conn.execute(
                "UPDATE jobs SET status=?, stage=?, lease_owner='',"
                " lease_expires=0, message=?, updated_at=? WHERE job_id=?",
                (outcome, stage, message, self.db.now(), job_id))

    # ---- 启动扫描（S4-03） ------------------------------------------------
    def startup_scan(self, *, lease_seconds: float = 120.0) -> list[dict]:
        """收敛重启时需要人工或可恢复的任务；有效租约的 running 不碰。

        waiting_human → failed（审批状态不跨进程保留，启动即失效，必须人工重新发起）；
        running / cancel_requested 仅在租约过期后 → interrupted。
        ``lease_seconds`` 参数保留给调用约定；判断接管时使用当前数据库时间，
        不会把启动扫描变成无条件抢占。
        """
        now = self.db.now()
        rows = []
        with self.db.write_tx() as conn:
            # 审批是进程内状态：服务启动时所有 waiting_human 都不能继续等待。
            for row in conn.execute(
                    "SELECT job_id FROM jobs WHERE status=?",
                    (states.WAITING_HUMAN,)):
                conn.execute(
                    "UPDATE jobs SET status=?, lease_owner='', lease_expires=0,"
                    " error=?, message=?, updated_at=? WHERE job_id=?",
                    (states.FAILED, "approval_not_persistent",
                     "重启扫描：审批状态不跨进程保留，请人工重新发起",
                     now, row["job_id"]))
                rows.append({"job_id": row["job_id"]})
            for row in conn.execute(
                    "SELECT job_id FROM jobs WHERE status IN (?,?) "
                    "AND lease_expires < ? ORDER BY created_at",
                    (states.RUNNING, states.CANCEL_REQUESTED, now)):
                conn.execute(
                    "UPDATE jobs SET status=?, lease_owner='', lease_expires=0,"
                    " updated_at=? WHERE job_id=? AND lease_expires < ?",
                    (states.INTERRUPTED, now, row["job_id"], now))
                rows.append({"job_id": row["job_id"]})
        return rows

    # ---- 查看 ------------------------------------------------------------
    def get(self, job_id: str) -> dict | None:
        """读取完整任务行（含请求快照）；不存在返回 None。"""
        rows = self.db.read(
            "SELECT * FROM jobs WHERE job_id=?", (job_id,))
        return dict(rows[0]) if rows else None

    def list(self, *, limit: int = 100) -> list[dict]:
        """按最近创建顺序返回任务摘要，不返回 request_json 正文。"""
        rows = self.db.read(
            "SELECT job_id, session_id, kind, status, stage, cancel_requested,"
            " error, message, created_at, updated_at FROM jobs"
            " ORDER BY created_at DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]


def _clock() -> float:
    """模块级时钟钩子，保留给测试/未来队列策略替换。"""
    return time.time()
