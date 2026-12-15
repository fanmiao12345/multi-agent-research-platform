# -*- coding: utf-8 -*-
"""
harness/state/ops.py —— 持久化操作账本（S4-08）

- op_key = job_id:action:action_version:params_hash —— 幂等键绑定业务动作与版本；
- 状态 pending → running → succeeded / failed；崩溃遗留的 running/pending
  启动时标记 unknown，绝不自动重放：只有 succeeded 已知成功才回放，
  unknown 必须先人工核实（返回 OperationUnknown 让调用方明确处理）；
- 不保存消息/密钥正文，只存结果文本与异常类型。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass

from src.harness.state.db import StateDb

PENDING = "pending"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
UNKNOWN = "unknown"

_STATES = (PENDING, RUNNING, SUCCEEDED, FAILED, UNKNOWN)


class OperationUnknown(RuntimeError):
    """崩溃遗留操作：结果未知，禁止自动重放，需人工核实。"""


def params_hash(params: dict) -> str:
    """对参数进行稳定 JSON 哈希，作为幂等键的一部分。"""
    return hashlib.sha1(
        json.dumps(params, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


@dataclass
class OpResult:
    """操作账本执行结果。

    ``mode`` 明确区分真正执行、成功回放、已知失败跳过和未知阻断；``result``
    对成功是结果文本，对失败是异常类型，避免保存异常正文。
    """
    result: str
    mode: str          # executed | replayed | skipped_failed | unknown
    op_key: str = ""


class OperationLedger:
    """单个 job 的副作用操作幂等账本。

    op_key 绑定 job/动作/版本/参数哈希；数据库事务保证同一进程竞争下只有
    一个插入者。失败的已知操作不会自动重试，未知状态会抛 OperationUnknown，
    让人工在恢复前核对外部副作用。
    """

    def __init__(self, db: StateDb, job_id: str):
        """绑定状态库和任务 id；不主动扫描未知操作。"""
        self.db = db
        self.job_id = job_id

    def _key(self, action: str, action_version: int, params: dict) -> str:
        """构造幂等键；参数键排序由 params_hash 保证稳定。"""
        return f"{self.job_id}:{action}:{action_version}:{params_hash(params)}"

    def execute_once(self, action: str, params: dict, func, *,
                     action_version: int = 1, keep_result: bool = True,
                     failure_is_unknown: bool = False) -> OpResult:
        """执行一次副作用操作；succeeded 的已知成功直接回放。

        func 抛错 → 记 failed（结果与异常类型），下次重放由调用方决定。
        原子插入 running 后才调用 func；正常返回转 succeeded。
        进程在 running 中崩溃会留下 unknown 前置条件，下次调用直接阻断。
        ``BaseException`` 只记录类型，不写入消息或调用栈。
        """
        op_key = self._key(action, action_version, params)
        now = self.db.now()
        with self.db.write_tx() as conn:
            cursor = conn.execute(
                "INSERT INTO operations(op_key, job_id, action, action_version, params_hash,"
                " status, result_json, error_type, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(op_key) DO NOTHING",
                (op_key, self.job_id, action, action_version, params_hash(params),
                 RUNNING, "", "", now, now))
            if cursor.rowcount != 1:
                row = conn.execute(
                    "SELECT status, result_json, error_type FROM operations WHERE op_key=?",
                    (op_key,)).fetchone()
                if row["status"] == SUCCEEDED:
                    return OpResult(result=row["result_json"], mode="replayed",
                                    op_key=op_key)
                if row["status"] == FAILED:
                    return OpResult(result=row["error_type"], mode="skipped_failed",
                                    op_key=op_key)
                raise OperationUnknown(
                    f"操作 {action} 处于 {row['status']}：进程可能中断，"
                    "结果未知，禁止自动重放，请核实后处理")
        try:
            result = str(func())
        except BaseException as e:  # noqa: BLE001 —— 只记录类型，不写异常正文
            with self.db.write_tx() as conn:
                conn.execute(
                    "UPDATE operations SET status=?, error_type=?, updated_at=? "
                    "WHERE op_key=?", (UNKNOWN if failure_is_unknown else FAILED,
                                       type(e).__name__, self.db.now(), op_key))
            if failure_is_unknown:
                raise
            return OpResult(result=type(e).__name__, mode="skipped_failed",
                            op_key=op_key)
        with self.db.write_tx() as conn:
            conn.execute(
                "UPDATE operations SET status=?, result_json=?, updated_at=? "
                "WHERE op_key=?", (SUCCEEDED, result if keep_result else "", self.db.now(), op_key))
        return OpResult(result=result, mode="executed", op_key=op_key)

    def mark_unknown(self) -> list[str]:
        """启动对账：running/pending → unknown（不自动重放）。返回受影响 op。"""
        rows = []
        with self.db.write_tx() as conn:
            for row in conn.execute(
                    "SELECT op_key FROM operations WHERE job_id=? AND status IN (?,?)",
                    (self.job_id, PENDING, RUNNING)):
                conn.execute(
                    "UPDATE operations SET status=?, updated_at=? WHERE op_key=?",
                    (UNKNOWN, self.db.now(), row["op_key"]))
                rows.append(row["op_key"])
        return rows

    def record(self, action: str, status: str, params: dict | None = None,
               result: str = "") -> str:
        """供非 func 形式显式记账（如外部动作完成回调）。

        ``status`` 受模块状态集合约束；使用 INSERT OR REPLACE 会覆盖同键历史，
        因此只适合一次性回调，不应拿来回放或掩盖已有 unknown。
        """
        assert status in _STATES
        op_key = self._key(action, 1, params or {})
        now = self.db.now()
        with self.db.write_tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO operations(op_key, job_id, action,"
                " action_version, params_hash, status, result_json, error_type,"
                " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (op_key, self.job_id, action, 1, params_hash(params or {}),
                 status, result, "", now, now))
        return op_key

    def list(self, *, limit: int = 200) -> list[dict]:
        """按写入倒序返回本任务操作行，供恢复审计和 UI 展示。"""
        rows = self.db.read(
            "SELECT op_key, action, action_version, status, result_json,"
            " error_type, created_at, updated_at FROM operations"
            " WHERE job_id=? ORDER BY rowid DESC LIMIT ?",
            (self.job_id, limit))
        return [dict(r) for r in rows]


def new_operation_id() -> str:
    """生成一次操作的可读唯一标识。"""
    return uuid.uuid4().hex
