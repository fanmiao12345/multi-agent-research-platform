# -*- coding: utf-8 -*-
"""
harness/memory/knowledge.py —— Knowledge / RAG-lite（DEV_PLAN F5 / 步骤 72）

知识源：knowledge/*.md（项目根目录，可配 KNOWLEDGE_DIR）。
检索前执行最小治理：元数据必填、权威/版本/时效校验、过期过滤，以及
``supersedes``/同主题/``conflicts_with`` 的确定性冲突裁决。

与 memory 其它子模块的关系：LongTermStore 存"运行中长出来的记忆"（动态、
会遗忘），本模块存"预先放好的领域知识"（静态、不遗忘）。即使静态知识，
也会因配置变化而过时，因此必须显式记录治理元数据。

知识文档 Frontmatter 契约（每行一个 key: value）：
    topic           必填；同一主题视为互斥声明组，只保留一个生效文档
    authority       必填；canonical > verified > reference
    version         必填；数字点分版本，如 2 或 2026.12
    updated_at      必填；ISO 日期或时间
    expires_at      可选；到了该日期后文档不再进入模型上下文
    supersedes      可选；声明被本文档取代的旧文件名（不含 .md）
    conflicts_with  可选；显式冲突文件名（不含 .md）

这是可审计的声明式检查，不会假装理解自由文本语义；不同主题仍按关键词
相关性检索。缺少/写坏治理字段的文档失败关闭，不进入检索。

教学要点（RAG-lite 的"lite"体现在哪）：
- 每次调用现场扫描 knowledge/*.md，不建倒排、不缓存索引；
- 分词/打分复用 skills.recall，不依赖向量模型；
- 文件名以 "_" 开头的草稿/模板直接跳过。
"""

from __future__ import annotations

from datetime import date, datetime
import os
import re
from pathlib import Path

from src.harness.skills.recall import score_doc, tokenize

# 项目根 = 本文件向上四级（src/harness/memory/ -> agent-mvp/）
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
# 环境变量优先于默认目录——测试可用 KNOWLEDGE_DIR 指向临时语料
KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR", PROJECT_ROOT / "knowledge"))

# 权威等级由弱到强；高权威文档在同主题/显式冲突中胜出。
AUTHORITY_RANK = {"reference": 1, "verified": 2, "canonical": 3}
REQUIRED_META = ("topic", "authority", "version", "updated_at")
_KEY = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*):(.*)$")
_LIST_SPLIT = re.compile(r"[,，、\s]+")


def _split_list(raw: str) -> list[str]:
    """把逗号/顿号/空白分隔的元数据拆成去重列表。"""
    return list(dict.fromkeys(
        item.strip() for item in _LIST_SPLIT.split(raw or "") if item.strip()))


def _parse_day(raw: str) -> date | None:
    """解析 ISO 日期或日期时间；失败返回 None，由调用方标记文档问题。"""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        if len(text) == 10:
            return date.fromisoformat(text)
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _version_key(raw: str) -> tuple[int, ...] | None:
    """把数字点分版本转成可比较元组；非法版本返回 None。"""
    text = (raw or "").strip().lower().lstrip("v")
    parts = text.split(".") if text else []
    if not parts or any(not part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def _parse_markdown(text: str) -> tuple[dict[str, str], str, list[str]]:
    """拆 frontmatter 与正文；未闭合的 frontmatter 按坏文档处理。"""
    lines = text.splitlines()
    meta: dict[str, str] = {}
    if not lines or lines[0].strip() != "---":
        return meta, text.strip(), ["缺少治理 frontmatter"]
    closed = False
    body_start = len(lines)
    for index, line in enumerate(lines[1:], start=1):
        stripped = line.strip()
        if stripped == "---":
            closed = True
            body_start = index + 1
            break
        match = _KEY.match(stripped)
        if match:
            meta[match.group(1).lower()] = match.group(2).strip().strip("\"'")
    issues = [] if closed else ["frontmatter 未闭合"]
    return meta, "\n".join(lines[body_start:]).strip(), issues


def _governance_key(doc: dict) -> tuple:
    """冲突裁决顺序：权威性 → 版本 → 更新时间 → 文件名。"""
    return (AUTHORITY_RANK[doc["authority"]], doc["version_key"],
            doc["updated_day"], doc["name"])


def _coerce_day(value) -> date:
    """把显式 now 参数归一成日期；缺省时使用本机当前日期。"""
    if value is None:
        return date.today()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    parsed = _parse_day(str(value))
    if parsed is None:
        raise ValueError("now 必须是 ISO 日期或日期时间")
    return parsed


def load_documents(root=KNOWLEDGE_DIR) -> list[dict]:
    """加载知识文档并解析治理元数据，返回含 issues 的文档列表。

    坏元数据不会被静默当成好文档：issues 非空的条目仍留给诊断/测试，
    retrieve() 会拒绝它们。每次调用重新读盘，文档修改立即生效。
    目录不存在返回 []；单文件读取/解析失败标为 issue，不阻断其它文档。
    """
    docs = []
    if root.is_dir():
        for path in sorted(root.glob("*.md")):
            # "_" 前缀 = 非正文（模板/草稿），排除出语料
            if path.name.startswith("_"):
                continue
            try:
                raw = path.read_text(encoding="utf-8")
            except OSError as exc:
                docs.append({
                    "name": path.stem, "content": "", "tokens": [], "meta": {},
                    "authority": "", "version": "", "version_key": None,
                    "updated_at": "", "updated_day": None,
                    "expires_at": "", "expires_day": None,
                    "topic": "", "supersedes": [], "conflicts_with": [],
                    "issues": [f"读取失败：{type(exc).__name__}"],
                })
                continue
            meta, content, issues = _parse_markdown(raw)
            missing = [key for key in REQUIRED_META if not meta.get(key, "").strip()]
            if missing:
                issues.append("缺少治理字段：" + "、".join(missing))

            authority = meta.get("authority", "").strip().lower()
            if authority and authority not in AUTHORITY_RANK:
                issues.append(f"非法 authority：{authority}")
            version = meta.get("version", "").strip()
            version_key = _version_key(version) if version else None
            if version and version_key is None:
                issues.append(f"非法 version：{version}")
            updated_at = meta.get("updated_at", "").strip()
            updated_day = _parse_day(updated_at) if updated_at else None
            if updated_at and updated_day is None:
                issues.append(f"非法 updated_at：{updated_at}")
            expires_at = meta.get("expires_at", "").strip()
            expires_day = _parse_day(expires_at) if expires_at else None
            if expires_at and expires_day is None:
                issues.append(f"非法 expires_at：{expires_at}")
            if updated_day and expires_day and expires_day < updated_day:
                issues.append("expires_at 早于 updated_at")

            docs.append({
                "name": path.stem, "content": content, "tokens": tokenize(content),
                "meta": meta, "authority": authority, "version": version,
                "version_key": version_key, "updated_at": updated_at,
                "updated_day": updated_day, "expires_at": expires_at,
                "expires_day": expires_day, "topic": meta.get("topic", "").strip(),
                "supersedes": _split_list(meta.get("supersedes", "")),
                "conflicts_with": _split_list(meta.get("conflicts_with", "")),
                "issues": issues,
            })
    return docs


def _eligible_documents(docs: list[dict], as_of: date) -> list[dict]:
    """过滤坏/过期/被取代文档，并裁决同主题或显式声明的冲突。"""
    live = [
        doc for doc in docs
        if not doc["issues"]
        and doc["updated_day"] <= as_of
        and (doc["expires_day"] is None or doc["expires_day"] >= as_of)
    ]
    by_name = {doc["name"]: doc for doc in live}

    # supersedes 只有在新文档治理优先级确实更高时才生效，低权威文档不能
    # 借一句 supersedes 覆盖 canonical 文档。
    superseded = set()
    for doc in live:
        for old_name in doc["supersedes"]:
            old = by_name.get(old_name)
            if old is not None and _governance_key(doc)[:3] > _governance_key(old)[:3]:
                superseded.add(old_name)
    live = [doc for doc in live if doc["name"] not in superseded]

    # 同 topic 与 conflicts_with 都组成互斥组。组内按治理优先级选唯一
    # 胜者；最高优先级完全并列时整组排除，避免任意按文件名选中错误版本。
    names = {doc["name"] for doc in live}
    parent = {name: name for name in names}

    def find(name: str) -> str:
        while parent[name] != name:
            parent[name] = parent[parent[name]]
            name = parent[name]
        return name

    def union(left: str, right: str) -> None:
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    by_topic: dict[str, list[str]] = {}
    for doc in live:
        by_topic.setdefault(doc["topic"], []).append(doc["name"])
    for group in by_topic.values():
        for name in group[1:]:
            union(group[0], name)
    for doc in live:
        for other in doc["conflicts_with"]:
            if other in names:
                union(doc["name"], other)

    groups: dict[str, list[dict]] = {}
    for doc in live:
        groups.setdefault(find(doc["name"]), []).append(doc)

    winners = []
    for group in groups.values():
        if len(group) == 1:
            winners.append(group[0])
            continue
        group.sort(key=_governance_key, reverse=True)
        top = _governance_key(group[0])[:3]
        tied = [doc for doc in group if _governance_key(doc)[:3] == top]
        if len(tied) == 1:
            winner = dict(group[0])
            winner["resolution"] = "conflict:" + ",".join(
                doc["name"] for doc in group[1:])
            winners.append(winner)
    return winners


def knowledge_health(root=KNOWLEDGE_DIR, *, now=None) -> list[dict]:
    """返回治理状态和版本，不返回正文或未经验证的元数据值。"""
    as_of = _coerce_day(now)
    docs = load_documents(root)
    selected = {item["name"] for item in _eligible_documents(docs, as_of)}
    rows = []
    for item in docs:
        status = "eligible"
        if item["issues"]:
            status = "invalid"
        elif item["updated_day"] > as_of:
            status = "future"
        elif item["expires_day"] and item["expires_day"] < as_of:
            status = "expired"
        elif item["name"] not in selected:
            status = "excluded_by_governance"
        rows.append({"name": item["name"], "status": status,
                     "issue_count": len(item["issues"]),
                     "authority": item["authority"] if item["authority"] in AUTHORITY_RANK else "",
                     "version": item["version"] if item["version_key"] is not None else "",
                     "updated_at": item["updated_day"].isoformat() if item["updated_day"] else ""})
    return rows


def _matched_excerpt(content: str, matched: list[str]) -> str:
    passages = [paragraph.strip() for paragraph in content.splitlines() if paragraph.strip()]
    if not passages:
        return ""
    passage = max(passages, key=lambda text: len(set(matched).intersection(tokenize(text))))
    pattern = "|".join(re.escape(term) for term in sorted(matched, key=len, reverse=True))
    match = re.search(pattern, passage, re.IGNORECASE) if pattern else None
    start = max(0, match.start() - 55) if match else 0
    return passage[start:start + 200]


def retrieve(question: str, root=KNOWLEDGE_DIR, top_k: int = 3, *,
             now=None) -> list[dict]:
    """在治理过滤后检索最相关的 top_k 个知识文档。

    返回字段含 score/matched/snippet 与 topic/authority/version/updated_at/
    expires_at；score=0 不返回。不同主题先按相关性排序，再用治理字段作
    同分次序；同主题冲突已在候选阶段按权威→版本→时间裁决。snippet 取命中位置附近的正文。
    """
    qt = tokenize(question)
    if not qt:
        return []
    as_of = _coerce_day(now)
    docs = _eligible_documents(load_documents(root), as_of)
    scored = []
    for doc in docs:
        base, matched = score_doc(qt, doc["tokens"])
        if base > 0:
            scored.append({
                "name": doc["name"], "score": base, "matched": matched,
                "snippet": _matched_excerpt(doc["content"], matched), "topic": doc["topic"],
                "authority": doc["authority"], "version": doc["version"],
                "updated_at": doc["updated_at"], "expires_at": doc["expires_at"],
                "resolution": doc.get("resolution", ""),
            })
    scored.sort(key=lambda item: (
        -item["score"],
        -AUTHORITY_RANK[item["authority"]],
        tuple(-part for part in _version_key(item["version"]) or ()),
        -_parse_day(item["updated_at"]).toordinal(),
        item["name"],
    ))
    return scored[:top_k]
