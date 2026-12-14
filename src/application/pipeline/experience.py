"""从研究报告的程序审校记录沉淀可复用经验。"""

import json
import logging
from pathlib import Path

from src.harness.memory.long_term import KIND_EPISODIC, LongTermStore
from src.harness.memory.policy import RESEARCH_REPAIR_SOURCE
from src.harness.run_store import write_json
from src.harness.storage.artifacts import ArtifactStore

_LOG = logging.getLogger(__name__)
_LESSONS = {
    "citation": "检查报告引用。每个证据编号都应指向当前任务的证据，无法核对的引用应修正或移除。",
    "section": "检查报告章节。逐节对照当前提纲，使用要求的章节标题并补齐漏写的段落。",
}


def recall_experience(workspace: Path) -> str:
    """召回本工作区内、仍有效的报告修复规则。"""
    try:
        store = LongTermStore(workspace / "memory_store.json")
        allowed = set(_LESSONS.values())
        lessons = dict.fromkeys(record.content for record in store.list(KIND_EPISODIC)
                                if record.source.startswith(RESEARCH_REPAIR_SOURCE)
                                and record.content in allowed)
        return "\n".join(lessons)
    except Exception as error:
        _LOG.warning("研究经验召回失败 (%s)", type(error).__name__)
        return ""


def _verified_repair(artifacts: ArtifactStore, result) -> tuple[str, str] | None:
    final = artifacts.read(result.final_artifact_id)
    if final["kind"] != "report" or not final["parent_version"]:
        return None
    parent_id = f"report.v{final['parent_version']}"
    if not artifacts.find(parent_id):
        return None
    reviews = {}
    for entry in reversed(artifacts.list()):
        if entry["kind"] != "review" or entry["producer"] != "pipeline-review":
            continue
        review = json.loads(artifacts.read(entry["artifact_id"])["text"])
        draft_id = review.get("draft_artifact_id")
        if draft_id in (final["artifact_id"], parent_id) and draft_id not in reviews:
            reviews[draft_id] = (entry["artifact_id"], review)
        if len(reviews) == 2:
            break
    if len(reviews) != 2:
        return None
    _, after = reviews[final["artifact_id"]]
    before_id, before = reviews[parent_id]
    if after.get("verdict") != "accepted" or after.get("program_error_codes") != []:
        return None
    return next(((code, before_id) for code in _LESSONS
                 if code in before.get("program_error_codes", ())), None)


def remember_repair(workspace: Path, job_dir: Path, result) -> None:
    """完成报告后至多沉淀一条已复验的规则。失败只记异常类型。"""
    if (result is None or result.delivery_kind != "report" or result.draft_level != "accepted"
            or result.termination_reason != "success"):
        return
    audit_path = job_dir / "memory.json"
    try:
        if audit_path.is_file():
            audit = json.loads(audit_path.read_text(encoding="utf-8"))
            if audit.get("status") in ("stored", "reused"):
                return
        candidate = _verified_repair(ArtifactStore(job_dir), result)
        if candidate is None:
            return
        code, review_id = candidate
        source = f"{RESEARCH_REPAIR_SOURCE}{job_dir.name}:{review_id}:{code}"
        store = LongTermStore(workspace / "memory_store.json")
        record = store.remember(KIND_EPISODIC, _LESSONS[code], source=source,
                                deduplicate=True)
        write_json(audit_path, {"status": "stored" if record.source == source else "reused",
                                "memory_id": record.id, "rule": code, "review_id": review_id})
    except Exception as error:
        _LOG.warning("研究经验写入失败 (%s)", type(error).__name__)
