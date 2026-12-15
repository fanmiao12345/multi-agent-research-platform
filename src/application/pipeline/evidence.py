# -*- coding: utf-8 -*-
"""
application/pipeline/evidence.py —— 证据提取与持久化（S3-04）

流程顺序：
1. 逐来源调用模型给出 (fact, tag, quote)；
2. 程序先校验：quote 必须逐字存在于来源全文（找到偏移），tag ∈ {F,I,U}；
   校验失败的条目丢弃并记 issue（绝不让未定位摘录进入证据库）；
3. 定位：quote 起点所在段落（与 storage.sources.split_segments 同一口径）；
4. 稳定编号 E-001…写入 job_dir/evidence.json（只追加，修订不覆盖）。

evidence.json 是正文引用/审校/谱系的权威索引；引用无法逐字定位的模型输出
不能进入库。长来源按有界窗口抽取，仅接受当前窗口内可定位的摘录。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from src.application.pipeline.model import EvidenceItem, StageError
from src.application.pipeline.prompts import build_evidence_messages
from src.harness.model_gateway import model_call
from src.harness.run_store import write_json
from src.harness.storage.sources import split_segments
from src.harness.structured import extract_json

MAX_QUOTE = 80
MAX_FACT = 60
MAX_ITEMS_PER_SOURCE = 8
MAX_WINDOWS = 4
SOURCE_TEXT_BUDGET = 4_000

_ID_RE = re.compile(r"^E-\d{3}$")
# 兼容 [E-001] 及全角/括号变体（【E-001】、（E-001）…）→ 统一按 E-001 计
_CITE_RE = re.compile(r"[\[【（(]\s*(E-\d{3})\s*[\]】）)]")


class EvidenceStore:
    """job_dir/evidence.json：证据是任务的正式中间产物，以文件为权威。"""

    def __init__(self, job_dir: Path):
        """设置任务目录下的 evidence.json 路径，不立即创建文件。"""
        self.path = Path(job_dir) / "evidence.json"

    def save_all(self, items: list[EvidenceItem | dict], *, sources: dict | None = None,
                 last_sequence: int | None = None) -> None:
        """原子式覆盖证据索引；调用方负责先完成全部定位与编号。"""
        payload = {"schema_version": 1,
                   "items": [item if isinstance(item, dict) else item.as_dict() for item in items]}
        if sources is not None:
            payload["sources"] = sources
        if last_sequence is not None:
            payload["last_sequence"] = last_sequence
        write_json(self.path, payload)

    def load_all(self) -> list[dict]:
        """读取证据条目；不存在返回空列表，损坏则拒绝静默覆盖。"""
        return self.load_snapshot().get("items", [])

    def load_snapshot(self) -> dict:
        """一次读取证据和对应的来源版本。"""
        if not self.path.exists():
            return {}
        try:
            with self.path.open(encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("证据快照不是对象")
            return data
        except Exception:
            raise StageError("evidence", "evidence.json 无法解析，拒绝覆盖未知历史证据") from None

    def ids(self) -> set[str]:
        """返回当前证据库 id 集合。"""
        return {item["evidence_id"] for item in self.load_all()}

    @staticmethod
    def is_id(token: str) -> bool:
        """判断 token 是否严格符合 E-三位数字格式。"""
        return bool(_ID_RE.fullmatch(token or ""))


def make_id(sequence: int) -> str:
    """按提取顺序生成稳定、零填充的证据编号。"""
    return f"E-{sequence:03d}"


def validate_id(token: str) -> bool:
    """函数式证据 id 校验兼容入口。"""
    return EvidenceStore.is_id(token)


def collect_citations(text: str) -> list[str]:
    """正文中的 [E-xxx] 引用标记（保持出现顺序，含重复）。"""
    return _CITE_RE.findall(text or "")


def _evidence_windows(text: str, goal: str) -> tuple[list[int], bool]:
    if len(text) <= SOURCE_TEXT_BUDGET:
        return [0], False
    last = len(text) - SOURCE_TEXT_BUDGET
    step = SOURCE_TEXT_BUDGET - MAX_QUOTE + 1
    required = (last + step - 1) // step + 1
    count = min(required, MAX_WINDOWS)
    sampled = required > count
    offsets = [last * index // (count - 1) for index in range(count)]
    if sampled:
        from src.harness.skills.recall import tokenize

        query = set(tokenize(goal))
        ranked = []
        for index in range(1, required - 1):
            offset = last * index // (required - 1)
            if offset < SOURCE_TEXT_BUDGET or last - offset < SOURCE_TEXT_BUDGET:
                continue
            hits = len(query.intersection(tokenize(text[offset:offset + SOURCE_TEXT_BUDGET])))
            if hits:
                ranked.append((-hits, offset))
        selected = [0, last]
        for _, offset in sorted(ranked):
            if len(selected) >= count:
                break
            if all(abs(offset - existing) >= step for existing in selected):
                selected.append(offset)
        for offset in offsets[1:-1]:
            if len(selected) >= count:
                break
            if offset not in selected:
                selected.append(offset)
        offsets = sorted(selected)
    return offsets, sampled


def extract_source_evidence(llm, goal: str, source: dict) -> tuple[list[EvidenceItem], list[dict]]:
    """按预算抽取来源窗口、校验摘录并返回全文定位。"""
    full_text = source.get("text") or ""
    segments = source.get("segments") or split_segments(full_text)
    offsets, sampled = _evidence_windows(full_text, goal)
    issues: list[dict] = []
    if sampled:
        issues.append({"severity": "warn", "code": "coverage",
                       "message": f"来源 {source.get('source_id')} 仅抽查 {len(offsets)} 个窗口，未覆盖全文"})
    items = []
    seen = set()
    for index, offset in enumerate(offsets):
        quota, extra = divmod(MAX_ITEMS_PER_SOURCE, len(offsets))
        block = {"display": source.get("display", source.get("source_id", "?")),
                 "title": source.get("title", ""),
                 "text": full_text[offset:offset + SOURCE_TEXT_BUDGET],
                 "truncated": len(offsets) > 1, "max_items": quota + (index < extra)}
        extracted, window_issues = _extract_window(llm, goal, source, block, offset, segments)
        issues.extend(window_issues)
        for item in extracted:
            key = (item.start, item.end, item.fact, item.tag)
            if key not in seen:
                items.append(item)
                seen.add(key)
    return items, issues


def _extract_window(llm, goal, source, block, offset, segments):
    issues: list[dict] = []
    data = None
    for attempt in (1, 2):
        messages = build_evidence_messages(goal, block)
        if attempt == 2:
            messages = messages[:1] + [{
                "role": "system",
                "content": "上一次输出无法解析为 JSON（可能被截断）。这次只输出一个完整、"
                           f"合法的 JSON 对象，items 最多{block['max_items']}条，不要任何解释。"}] \
                + messages[1:]
        reply = model_call(llm, messages, purpose="evidence_extract", role="evidence",
                           disable_thinking=True)
        data = extract_json(reply.content or "")
        if data and isinstance(data.get("items"), list):
            break
    if not data or not isinstance(data.get("items"), list):
        raise StageError("evidence", "证据提取输出不是合法 JSON 对象（items 列表缺失）")
    items: list[EvidenceItem] = []
    if len(data["items"]) > block["max_items"]:
        issues.append({"severity": "warn", "code": "format", "message": "证据条目超过窗口上限，已截断"})
    for raw in data["items"][:block["max_items"]]:
        if not isinstance(raw, dict):
            issues.append({"severity": "warn", "code": "format",
                           "message": "证据条目不是对象，已跳过"})
            continue
        raw_fact, raw_quote = raw.get("fact"), raw.get("quote")
        fact = raw_fact.strip() if isinstance(raw_fact, str) else ""
        quote = raw_quote.strip() if isinstance(raw_quote, str) else ""
        try:
            raw_tag = raw.get("tag")
            tag = EvidenceItem.validate_tag(raw_tag if isinstance(raw_tag, str) else "")
        except StageError as e:
            issues.append({"severity": "warn", "code": "format", "message": str(e)})
            continue
        if not fact or len(fact) > MAX_FACT:
            issues.append({"severity": "warn", "code": "format",
                           "message": f"证据 fact 为空或超过 {MAX_FACT} 字符，已跳过"})
            continue
        if not quote or len(quote) > MAX_QUOTE:
            issues.append({"severity": "warn", "code": "format",
                           "message": f"摘录为空或超过 {MAX_QUOTE} 字符，已跳过"})
            continue
        local_start = block["text"].find(quote)
        if local_start < 0:
            issues.append({"severity": "error", "code": "citation",
                           "message": f"摘录未在来源 {source.get('source_id')} 当前窗口中逐字找到，"
                                      "按不可定位处理，未入库"})
            continue
        start = offset + local_start
        end = start + len(quote)
        locator = {}
        for seg in segments:
            if seg["start"] <= start < seg["end"]:
                locator = {"heading": seg.get("heading", ""),
                           "paragraph": seg.get("paragraph", -1),
                           "start": seg["start"], "end": seg["end"]}
                if seg.get("page") is not None:
                    locator["page"] = seg["page"]
                break
        items.append(EvidenceItem(evidence_id="", source_id=source.get("source_id", ""),
                                  fact=fact, tag=tag, quote=quote,
                                  start=start, end=end, locator=locator))
    return items, issues
