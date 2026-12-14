"""从任务中的稳定陈述提炼短语义记忆。"""

import logging
import re
from pathlib import Path

from src.harness.memory.long_term import KIND_SEMANTIC, LongTermStore
from src.harness.memory.policy import contains_credentials, should_write

_LOG = logging.getLogger(__name__)
_NO_MEMORY = re.compile(
    r"(?:不要|不必|无需|别|禁止)(?:自动)?(?:保存|记录|记住|记忆)|"
    r"\b(?:do not|don't) (?:save|remember|store|retain)\b", re.I)
_TEMPORARY = re.compile(
    r"这次|本次|这一份|仅此|暂时|原文|"
    r"\b(?:this time|for this|for now|temporarily|quote)\b", re.I)
_NON_USER_TEXT = re.compile(r"(?:原文|引文|示例|例句|角色设定|假设)\s*[:：]|\b(?:source text|quote|example)\s*:", re.I)
_QUOTED = re.compile(r'```[\s\S]*?```|“[^”]*”|「[^」]*」|『[^』]*』|"[^"\n]*"')
_SENTENCE = re.compile(r"[。！？!?；;\r\n]+|(?<=\w)\.\s+")
_HYPOTHETICAL = re.compile(r"假设|如果|举例|例如|\b(?:if|suppose|for example)\b", re.I)
_WRITING = re.compile(r"报告|写作|段落|标题|先给结论|引用|措辞|表达|文档|\breport|writing|citation|headings?", re.I)
_STATEMENTS = (
    ("用户偏好", re.compile(
        r"^我(?:个人)?(?P<marker>平时|一贯|一向|通常|一般|向来|一直|习惯于?|偏好|倾向于?|更喜欢|喜欢|不喜欢)"
        r"(?P<statement>.+)$")),
    ("用户偏好", re.compile(
        r"^我的(?P<subject>[^：:]{1,24}?)(?:通常|一般|一律|统一|默认|一向|一直|都)"
        r"(?P<statement>.+)$")),
    ("用户偏好", re.compile(
        r"^我(?P<subject>写(?:研究)?报告|撰写报告|写文档|做研究|整理资料)(?:的时候|时)?"
        r"(?P<statement>(?:使用|用|采用|先|按|不|只).+)$")),
    ("项目约定", re.compile(
        r"^(?:我们团队|我们公司|我们项目|我们|本团队|本项目|这个项目|项目|团队)"
        r"(?:的)?(?P<subject>[^：:]{0,24}?)(?:的约定|的规范|的标准|约定|规范|标准|"
        r"默认|统一|一律|一直|通常|一般|都)(?:是|为)?(?P<statement>.+)$")),
    ("用户偏好", re.compile(
        r"^I (?P<marker>usually|typically|always|generally|tend to|prefer|like|dislike) "
        r"(?P<statement>.+)$", re.I)),
    ("项目约定", re.compile(
        r"^(?:Our team|Our project|This project)\s*(?P<subject>[^:]{0,45}?)"
        r"\s*(?:normally|usually|always|by default|standard is|convention is)\s+"
        r"(?P<statement>.+)$", re.I)),
)


def _plain_quotes(match: re.Match[str]) -> str:
    text = match[0][1:-1]
    if not re.fullmatch(r"[\w -]{1,24}", text) or any(pattern.fullmatch(text) for _, pattern in _STATEMENTS):
        return ""
    return match[0]


def summarize_preferences(task: str) -> list[str]:
    """从用户自己的陈述中提取最多两条稳定偏好或项目约定。"""
    if _NO_MEMORY.search(task) or contains_credentials(task) or _NON_USER_TEXT.search(task):
        return []
    text = _QUOTED.sub(_plain_quotes, task)
    clauses = (clause.strip() for sentence in _SENTENCE.split(text)
               if not _HYPOTHETICAL.search(sentence) for clause in re.split("[，,]", sentence))
    summaries: list[str] = []
    for clause in clauses:
        if _TEMPORARY.search(clause) or len(clause) > 160:
            continue
        for category, pattern in _STATEMENTS:
            match = pattern.fullmatch(clause)
            if match is None:
                continue
            parts = match.groupdict()
            subject = (parts.get("subject") or "").strip(" :：")
            marker = (parts.get("marker") or "").lower()
            statement = match["statement"].strip(" :：")
            if marker in ("不喜欢", "dislike"):
                statement = marker + (" " if marker == "dislike" else "") + statement
            if not statement:
                break
            label = f"{category}（{subject}）" if subject else category
            summary = f"{label}：{' '.join(statement.split())}".rstrip(" .。")
            if summary not in summaries:
                summaries.append(summary)
            break
        if len(summaries) == 2:
            break
    return summaries


def remember_task_preferences(workspace: Path, task: str, source_id: str, *,
                              store: LongTermStore | None = None) -> None:
    """将经稳定性规则确认的摘要写入工作区。"""
    summaries = summarize_preferences(task)
    allowed, _ = should_write(KIND_SEMANTIC, stable=bool(summaries))
    if not allowed:
        return
    try:
        store = store or LongTermStore(workspace / "memory_store.json")
        for summary in summaries:
            store.remember(KIND_SEMANTIC, summary, source=f"auto-semantic:{source_id}", deduplicate=True)
    except (OSError, ValueError, TypeError, AttributeError) as error:
        _LOG.warning("语义记忆写入失败 (%s)", type(error).__name__)


def recall_writing_preferences(workspace: Path) -> str:
    try:
        store = LongTermStore(workspace / "memory_store.json")
        records = store.list(KIND_SEMANTIC)
        writing = [record.content for record in reversed(records)
                   if _WRITING.search(record.content) and not contains_credentials(record.content)]
        return "\n".join(writing[:3])
    except (OSError, ValueError, TypeError, AttributeError) as error:
        _LOG.warning("语义记忆召回失败 (%s)", type(error).__name__)
        return ""
