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

KIND_SEMANTIC = "semantic"
KIND_EPISODIC = "episodic"
KIND_PROCEDURAL = "procedural"
ALL_KINDS = (KIND_SEMANTIC, KIND_EPISODIC, KIND_PROCEDURAL)


@dataclass
class MemoryRecord:
    id: str
    kind: str
    content: str
    source: str = ""
    confidence: float = 1.0
    created_at: str = ""
    updated_at: str = ""
    expires_at: str = ""          # ISO；空 = 永不过期
    # 遗忘曲线字段（Ebbinghaus 式检索强度模型）：
    #   retrievability = exp(-间隔天数 / stability)，每次被召回 stability 翻倍（强化）
    stability: float = 1.0
    last_access: str = ""         # ISO；空 = 从未召回（用 created_at 兜底）

    def is_expired(self, now: str | None = None) -> bool:
        if not self.expires_at:
            return False
        return (now or time.strftime("%Y-%m-%dT%H:%M:%S")) > self.expires_at

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in
                ("id", "kind", "content", "source", "confidence",
                 "created_at", "updated_at", "expires_at",
                 "stability", "last_access")}

    @classmethod
    def from_dict(cls, d: dict) -> "MemoryRecord":
        rec = cls(**{k: d.get(k, "") for k in
                     ("id", "kind", "content", "source", "confidence",
                      "created_at", "updated_at", "expires_at")})
        # 旧文件没有这两个字段时安静取默认值（向后兼容）
        rec.stability = float(d.get("stability", 1.0) or 1.0)
        rec.last_access = d.get("last_access", "")
        return rec

    def reinforce(self, factor: float = 2.0, cap: float = 365.0) -> None:
        """被召回一次：稳定性按因子增强（上限 cap 天），刷新最近访问时间。"""
        self.stability = min(cap, max(0.1, self.stability) * factor)
        self.last_access = _now()
        self.updated_at = self.last_access


def _now() -> str:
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
               *, reinforce: bool = True, exclude_source_prefix: str = "") -> list[MemoryRecord]:
        """按字符重叠查找，可选强化命中记录。"""
        if not query.strip():
            return []
        scored = []
        for record in self.list(kind):
            if exclude_source_prefix and record.source.startswith(exclude_source_prefix):
                continue
            score = 3 if query.lower() in record.content.lower() else 0
            score += sum(1 for token in query if token.strip() and token in record.content)
            if score:
                scored.append((score, record))
        scored.sort(key=lambda item: item[0], reverse=True)
        hits = [record for _, record in scored[:top_k]]
        return self.reinforce(hits) if reinforce else hits

    def summarize(self, kind: str | None = None) -> str:
        """把某类记忆折叠成一段摘要（episodic 的历史任务回顾用）。"""
        return summarize_text("\n".join(r.content for r in self.list(kind)), max_chars=1200)
