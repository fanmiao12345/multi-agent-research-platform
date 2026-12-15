# -*- coding: utf-8 -*-
"""
harness/memory/long_term.py —— Long-term Store（DEV_PLAN F2-F3 / 步骤 67-70）

跨 Thread 保存：remember / search / update / forget。
记忆类型（kind）：
    semantic    事实 / 用户偏好 / 领域知识
    episodic    历史任务 / 失败经验 / 成功路径
    procedural  工作规则 / 操作方法 / 成功策略

持久化：JSON 文件（默认 workspaces/memory_store.json，随运行目录忽略提交）。
记录带 source / confidence / created_at / updated_at / expires_at（F4 字段）。

架构位置：本模块是长期记忆的"存储层"，被 layers.py（三层门面）当作
唯一持久化后端；上游不该直接绕过 layers 写这里。设计取舍：
- JSON 单文件而非数据库——个人规模（百~千条）下可读可 diff 可手改，
  代价是每次写都全量重写文件（_flush），不适合高频写入；
- 简单子串检索在本模块（够回显/调试用），语义检索由 layers + vector_store
  在这份数据之上叠加；
- id 用 uuid4 前 8 位：碰撞概率在千条量级下可忽略，换来可读的短 id。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from src.harness.context.compressors import summarize_text
from src.harness.run_store import write_json
from src.harness.skills.recall import tokenize

KIND_SEMANTIC = "semantic"
KIND_EPISODIC = "episodic"
KIND_PROCEDURAL = "procedural"
ALL_KINDS = (KIND_SEMANTIC, KIND_EPISODIC, KIND_PROCEDURAL)


@dataclass
class MemoryRecord:
    """一条长期记忆。字段既是内存属性也是 JSON 落盘格式（to_dict/from_dict）。

    时间戳统一用 "%Y-%m-%dT%H:%M:%S" 本地时间文本——不带时区/毫秒，
    牺牲精度换取可读与手改友好（ISO 字符串可直接字典序比较判过期）。
    """

    id: str
    kind: str
    content: str
    source: str = ""              # 记忆来源（哪个会话/工具/文件），溯源用
    confidence: float = 1.0       # 置信度 0~1，调用方自行解释
    created_at: str = ""
    updated_at: str = ""
    expires_at: str = ""          # ISO；空 = 永不过期
    # 遗忘曲线字段（Ebbinghaus 式检索强度模型）：
    #   retrievability = exp(-间隔天数 / stability)，每次被召回 stability 翻倍（强化）
    stability: float = 1.0        # 量纲"天"；1→2→4→…，翻到 365 封顶
    last_access: str = ""         # ISO；空 = 从未召回（用 created_at 兜底）

    def is_expired(self, now: str | None = None) -> bool:
        """是否过了 expires_at；无过期时间恒 False。now 可注入便于测试。"""
        if not self.expires_at:
            return False
        # ISO 文本字典序比较 == 时间先后比较（同一格式下成立）
        return (now or time.strftime("%Y-%m-%dT%H:%M:%S")) > self.expires_at

    def to_dict(self) -> dict:
        """序列化为 JSON 行格式（字段白名单——新增字段要记得同步这里）。"""
        return {k: getattr(self, k) for k in
                ("id", "kind", "content", "source", "confidence",
                 "created_at", "updated_at", "expires_at",
                 "stability", "last_access")}

    @classmethod
    def from_dict(cls, d: dict) -> "MemoryRecord":
        """从 JSON dict 重建记录；缺字段一律取默认值，不抛错。

        这是"手改文件也能加载"的容错边界：旧版本文件、删掉的键、
        写坏的数字都退回默认而不是让整个记忆库加载失败。
        """
        rec = cls(**{k: d.get(k, "") for k in
                     ("id", "kind", "content", "source", "confidence",
                      "created_at", "updated_at", "expires_at")})
        # 旧文件没有这两个字段时安静取默认值（向后兼容）
        # or 1.0：脏数据 stability=0/None 也兜住，避免除零让记录永不可检索
        rec.stability = float(d.get("stability", 1.0) or 1.0)
        rec.last_access = d.get("last_access", "")
        return rec

    def reinforce(self, factor: float = 2.0, cap: float = 365.0) -> None:
        """被召回一次：稳定性按因子增强（上限 cap 天），刷新最近访问时间。

        纯内存修改，由 LongTermStore.reinforce 统一落盘，
        批量强化时避免每条记录写一次文件。max(0.1,·) 防脏数据负/零值。
        """
        self.stability = min(cap, max(0.1, self.stability) * factor)
        self.last_access = _now()
        self.updated_at = self.last_access


def _now() -> str:
    """当前本地时间戳文本（全模块统一格式，便于字典序比较与解析）。"""
    return time.strftime("%Y-%m-%dT%H:%M:%S")


class LongTermStore:
    """长期记忆的 JSON 文件存储。每次读最新快照，写入串行并原子替换。"""

    def __init__(self, path: str | Path | None = None):
        from config.settings import PROJECT_ROOT

        self.path = (Path(path) if path else PROJECT_ROOT / "workspaces" / "memory_store.json").resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self, *, for_write: bool = False) -> list[MemoryRecord]:
        """读失败时返回空结果。写入遇到破损文件时保留原件。"""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                raise ValueError("记忆库格式无效")
            return [MemoryRecord.from_dict(record) for record in data]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, TypeError, AttributeError):
            if for_write:
                raise
            return []

    @contextmanager
    def _write_lock(self):
        """独立锁文件覆盖从读旧快照到替换新快照的完整过程。"""
        with self.path.with_suffix(self.path.suffix + ".lock").open("a+b") as lock:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            yield

    def _flush(self, records: list[MemoryRecord]) -> None:
        write_json(self.path, [record.to_dict() for record in records])

    def remember(self, kind: str, content: str, *, source: str = "",
                 confidence: float = 1.0, expires_at: str = "",
                 deduplicate: bool = False) -> MemoryRecord:
        """新增记录。启用去重时返回同类型、同内容的有效记录。"""
        if kind not in ALL_KINDS:
            raise ValueError(f"kind 必须是 {ALL_KINDS} 之一，收到 {kind}")
        with self._write_lock():
            records = self._load(for_write=True)
            if deduplicate:
                normalized = " ".join(content.split()).casefold()
                for existing in records:
                    if (existing.kind == kind and not existing.is_expired()
                            and " ".join(existing.content.split()).casefold() == normalized):
                        return existing
            now = _now()
            record = MemoryRecord(id=uuid.uuid4().hex[:8], kind=kind, content=content,
                                  source=source, confidence=confidence, expires_at=expires_at,
                                  created_at=now, updated_at=now)
            records.append(record)
            self._flush(records)
            return record

    def get(self, record_id: str) -> MemoryRecord | None:
        return next((record for record in self._load() if record.id == record_id), None)

    def update(self, record_id: str, **changes) -> MemoryRecord | None:
        """更新白名单里的字段。找不到记录时返回 None。"""
        with self._write_lock():
            records = self._load(for_write=True)
            record = next((record for record in records if record.id == record_id), None)
            if record is None:
                return None
            for key in ("content", "confidence", "expires_at", "source"):
                if key in changes:
                    setattr(record, key, changes[key])
            record.updated_at = _now()
            self._flush(records)
            return record

    def forget(self, record_id: str) -> bool:
        with self._write_lock():
            records = self._load(for_write=True)
            remaining = [record for record in records if record.id != record_id]
            if len(remaining) == len(records):
                return False
            self._flush(remaining)
            return True

    def list(self, kind: str | None = None, include_expired: bool = False) -> list[MemoryRecord]:
        now = _now()
        return [record for record in self._load()
                if (kind is None or record.kind == kind)
                and (include_expired or not record.is_expired(now))]

    def reinforce(self, hits: list[MemoryRecord]) -> list[MemoryRecord]:
        """强化仍存在且内容未变的命中记录，避免恢复并发删除或覆盖编辑。"""
        if not hits:
            return []
        with self._write_lock():
            records = self._load(for_write=True)
            by_id = {record.id: record for record in records if not record.is_expired()}
            refreshed = []
            for hit in hits:
                current = by_id.get(hit.id)
                if current is not None and current.content == hit.content:
                    current.reinforce()
                    refreshed.append(current)
            if refreshed:
                self._flush(records)
            return refreshed

    def search(self, query: str, kind: str | None = None, top_k: int = 5,
               *, reinforce: bool = False, exclude_source_prefix: str = "") -> list[MemoryRecord]:
        """按不同词项的查询覆盖率排序，检索默认只读。"""
        terms = set(tokenize(query))
        if not terms or top_k <= 0:
            return []
        scored = []
        for record in self.list(kind):
            if exclude_source_prefix and record.source.startswith(exclude_source_prefix):
                continue
            coverage = len(terms.intersection(tokenize(record.content))) / len(terms)
            if coverage:
                exact = query.strip().casefold() in record.content.casefold()
                scored.append((coverage, exact, record.confidence, record.updated_at, record))
        scored.sort(key=lambda item: item[:4], reverse=True)
        hits = [entry[-1] for entry in scored[:top_k]]
        return self.reinforce(hits) if reinforce else hits

    def summarize(self, kind: str | None = None) -> str:
        """把某类记忆折叠成一段摘要（episodic 的历史任务回顾用）。

        max_chars=1200：摘要预算（字符数），超过由 compressors 截断/概括——
        历史任务回顾注入上下文时不能把 token 吃光。
        """
        return summarize_text("\n".join(r.content for r in self.list(kind)), max_chars=1200)
