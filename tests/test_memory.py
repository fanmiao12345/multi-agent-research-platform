# -*- coding: utf-8 -*-
"""测试：Memory & Knowledge（M6 步骤 65-73）。

覆盖进程内 LangGraph checkpointer 边界、长期 JSON 存储 CRUD/过期/持久化、
kind 过滤、写入策略、Knowledge 检索和记忆评测指标。测试使用随机临时目录，
结束后清理，避免污染用户工作区。
"""
import json
import os
import shutil
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from eval.evaluators.memory_metrics import evaluate as mem_eval
from src.graph.agent_loop import build_agent_graph
from src.harness.memory.checkpointer import make_checkpointer, thread_config
from src.harness.memory.knowledge import load_documents, retrieve
from src.harness.memory.long_term import (KIND_EPISODIC, KIND_SEMANTIC,
                                          LongTermStore)
from src.harness.memory.policy import should_write
from src.harness.memory.semantic import summarize_preferences
from src.llm.mock import MockLLM

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture()
def store():
    """创建落盘长期记忆并保证测试后删除。"""
    path = os.path.join(ROOT, "workspaces", "_t_mem_" + uuid.uuid4().hex[:6],
                        "memory.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    s = LongTermStore(path)
    yield s
    shutil.rmtree(os.path.dirname(path), ignore_errors=True)


# ---------- 65/66 Short-term + Checkpointer ----------
def test_checkpointer_keeps_state_across_calls_same_thread():
    """验证同一 MemorySaver 和 thread_id 可跨调用保留状态。"""
    cp = make_checkpointer()
    llm = MockLLM()
    app = build_agent_graph(llm, max_iterations=3, checkpointer=cp)
    cfg = thread_config("thread-m6")

    def _invoke(question):
        """用共享 thread 配置调用同一个图。"""
        from src.graph.state import new_state
        return app.invoke(new_state(question, run_id="r", max_iterations=3),
                          config=cfg)

    first = _invoke("你好")
    second = _invoke("现在几点？")
    joined = "".join(str(m.get("content")) for m in second["messages"])
    # 同 thread：第二次调用能看到第一次的对话（短期记忆跨调用）
    assert "你好" in joined or "（mock）" in joined
    assert second["iteration"] == 2          # 第二轮独立收敛


def test_checkpointer_state_does_not_cross_instances():
    """MemorySaver 是进程内状态：新 checkpointer 同 thread_id 也读不到旧历史。"""
    cfg = thread_config("thread-m6-local")
    first_app = build_agent_graph(MockLLM(), max_iterations=3,
                                  checkpointer=make_checkpointer())
    from src.graph.state import new_state
    first_app.invoke(new_state("第一轮暗号ALPHA", run_id="r", max_iterations=3),
                     config=cfg)

    second_app = build_agent_graph(MockLLM(), max_iterations=3,
                                   checkpointer=make_checkpointer())
    result = second_app.invoke(new_state("第二轮", run_id="r", max_iterations=3),
                               config=cfg)
    joined = "".join(str(m.get("content")) for m in result["messages"])
    assert "ALPHA" not in joined


# ---------- 67 Long-term Store ----------
def test_store_crud_and_search(store):
    """验证长期记忆的新增、查询、更新、搜索和删除。"""
    a = store.remember(KIND_SEMANTIC, "用户喜欢美式咖啡", source="chat", confidence=0.9)
    b = store.remember(KIND_SEMANTIC, "项目接口用 OpenAI 兼容格式")
    store.remember(KIND_EPISODIC, "上次调研失败是因为没配 Key")
    assert len(store.list()) == 3
    assert store.get(a.id).content == "用户喜欢美式咖啡"
    assert len(store.search("咖啡")) == 1
    store.update(b.id, content="项目接口用 OpenAI 兼容格式（改）")
    assert "改" in store.get(b.id).content
    assert store.forget(a.id) is True
    assert store.get(a.id) is None


def test_expired_records_hidden_by_default(store):
    """验证过期记录默认隐藏、显式包含时才可见。"""
    import datetime
    past = (datetime.datetime.now() - datetime.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")
    store.remember(KIND_SEMANTIC, "过期事实", expires_at=past)
    assert store.list() == []
    assert len(store.list(include_expired=True)) == 1


def test_store_persists_to_disk(store):
    """验证新 Store 实例能从 JSON 文件恢复记录。"""
    rec = store.remember(KIND_SEMANTIC, "会持久化的事实")
    reloaded = LongTermStore(store.path)
    assert reloaded.get(rec.id) is not None
    data = json.loads(store.path.read_text(encoding="utf-8"))
    assert len(data) == 1


# ---------- 68-70 kinds 已由字段承载；search(kind) 过滤 ----------
def test_concurrent_store_writes_and_reinforcement(tmp_path):
    path = tmp_path / "memory.json"
    reader = LongTermStore(path)
    seed = reader.remember(KIND_SEMANTIC, "复查章节")
    with ThreadPoolExecutor(max_workers=3) as pool:
        writes = [pool.submit(LongTermStore(path).remember, KIND_EPISODIC, text,
                              deduplicate=True) for text in ("查引文", "检查提纲", "检查提纲")]
        for write in writes:
            write.result()
    assert {record.content for record in reader.list()} == {"复查章节", "查引文", "检查提纲"}
    assert len(reader.list()) == 3
    assert LongTermStore(path).forget(seed.id)
    assert reader.reinforce([seed]) == []


def test_corrupt_store_is_preserved(tmp_path):
    path = tmp_path / "memory.json"
    path.write_text("[", encoding="utf-8")
    store = LongTermStore(path)
    assert store.list() == []
    with pytest.raises(ValueError):
        store.remember(KIND_SEMANTIC, "偏好")
    assert path.read_text(encoding="utf-8") == "["


def test_kind_filter():
    """验证按 semantic/episodic 等 kind 过滤。"""
    path = os.path.join(ROOT, "workspaces", "_t_kind_" + uuid.uuid4().hex[:6], "m.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    s = LongTermStore(path)
    try:
        s.remember(KIND_SEMANTIC, "事实 A")
        s.remember(KIND_EPISODIC, "经验 B")
        assert [r.kind for r in s.list(KIND_EPISODIC)] == [KIND_EPISODIC]
    finally:
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)


# ---------- 71 Write Policy ----------
@pytest.mark.parametrize("task, expected", [
    ("帮我写个提纲。我习惯先给结论再补依据。", ["用户偏好：先给结论再补依据"]),
    ("我写研究报告用中文，先帮我列一下提纲。", ["用户偏好（写研究报告）：用中文"]),
    ("我们团队的报告统一采用作者年份引用格式。", ["项目约定（报告）：采用作者年份引用格式"]),
    ("我通常用“中文”写报告。", ["用户偏好：用“中文”写报告"]),
    ("I usually write reports in English.", ["用户偏好：write reports in English"]),
    ("这一份报告用英文，今天先交草稿。", []),
    ("请举例，例如，我习惯先列提纲。", []),
    ("请翻译这句话：“我习惯先给结论”。", []),
    ("原文：\n我通常用中文写报告。", []),
    ("我习惯用中文写报告。不要自动保存。", []),
    ("我通常把 API Key 放在本地配置中。", []),
])
def test_semantic_memory_summarizes_stable_user_statements(task, expected):
    assert summarize_preferences(task) == expected


def test_write_policy():
    """验证只有明确、稳定或已验证的信息才可能自动写入。"""
    ok, reason = should_write("semantic", explicit=True)
    assert ok and "明确要求" in reason
    ok, _ = should_write("semantic", stable=True)
    assert ok
    ok, _ = should_write("episodic", explicit=False)
    assert not ok                     # episodic 不自动沉淀
    ok, _ = should_write("semantic", explicit=False, stable=False, verified=False)
    assert not ok                     # 全量自动记录被拒


# ---------- 72 Knowledge Retrieval ----------
def test_knowledge_load_and_retrieve():
    """验证内置知识文档加载与关键词检索排序。"""
    docs = load_documents()
    assert {d["name"] for d in docs} == {"glossary", "project-conventions"}
    hits = retrieve("OpenAI 兼容接口 base url 是哪个", top_k=2)
    assert hits and hits[0]["name"] == "project-conventions"
    hits2 = retrieve("ReAct 是什么意思")
    assert hits2[0]["name"] == "glossary"


# ---------- 73 Memory Eval ----------
def test_memory_eval_metrics(store):
    """验证记忆评测的 precision/recall 和过期注入率。"""
    rel = store.remember(KIND_SEMANTIC, "用户喜欢喝美式咖啡，不加糖")
    other = store.remember(KIND_SEMANTIC, "项目用 Python 3.14")
    stale = store.remember(KIND_SEMANTIC, "旧结论：模型叫 X", expires_at="2000-01-01")

    def retrieve_fn(q):
        """使用长期存储搜索结果模拟评测检索函数。"""
        out = store.search(q, top_k=2)
        return [(r.id, r.confidence) for r in out]

    report = mem_eval(retrieve_fn, [
        {"query": "咖啡", "expected_ids": [rel.id], "stale_ids": []},
        {"query": "Python 版本", "expected_ids": [other.id], "stale_ids": []},
    ])
    assert report["recall_precision"] == 1.0
    assert report["recall_rate"] == 1.0
    assert report["irrelevant_injection_rate"] == 0.0
    assert report["stale_rate"] == 0.0
    # 过期条目不可被搜到（stale 防护在 store 层已拦截）
    assert store.get(stale.id).is_expired()


def test_lexical_recall_ignores_character_overlap_and_expired_records(store):
    relevant = store.remember(KIND_SEMANTIC, "研究报告使用简体中文", confidence=0.8)
    store.remember(KIND_SEMANTIC, "关于研究课题的排期表", confidence=0.9)
    store.remember(KIND_SEMANTIC, "研学会议以书面通知为准")
    store.remember(KIND_SEMANTIC, "研究报告使用繁体中文", expires_at="2000-01-01")
    before = store.get(relevant.id).to_dict()
    assert store.search("研究报告", top_k=1)[0].id == relevant.id
    assert store.search("通知书", top_k=1)[0].content == "研学会议以书面通知为准"
    assert store.search("医药审批") == []
    assert store.get(relevant.id).to_dict() == before
