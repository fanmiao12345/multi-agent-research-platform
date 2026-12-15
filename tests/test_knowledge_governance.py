# -*- coding: utf-8 -*-
"""项目知识治理：权威、版本、时效与声明式冲突裁决。"""

from src.harness.memory.knowledge import load_documents, retrieve


def _write(root, name, *, topic="contract", authority="canonical",
           version="1", updated="2026-12-01", expires="2027-12-31",
           supersedes="", conflicts_with="", body="接口配置说明"):
    lines = ["---", f"topic: {topic}", f"authority: {authority}",
             f"version: {version}", f"updated_at: {updated}"]
    if expires:
        lines.append(f"expires_at: {expires}")
    if supersedes:
        lines.append(f"supersedes: {supersedes}")
    if conflicts_with:
        lines.append(f"conflicts_with: {conflicts_with}")
    lines.extend(["---", f"# {name}", body])
    (root / f"{name}.md").write_text("\n".join(lines), encoding="utf-8")


def test_knowledge_requires_complete_metadata_and_filters_expired(tmp_path):
    """缺元数据与过期文档都不进入模型上下文；合法结果带治理信息。"""
    _write(tmp_path, "good", authority="canonical", version="2",
           body="接口配置使用本机覆盖规则")
    _write(tmp_path, "expired", version="9", expires="2026-12-14",
           body="接口配置旧规则")
    _write(tmp_path, "future", version="10", updated="2026-12-16",
           body="接口配置未来日期")
    (tmp_path / "legacy.md").write_text("接口配置旧资料", encoding="utf-8")

    docs = {doc["name"]: doc for doc in load_documents(tmp_path)}
    assert docs["good"]["issues"] == []
    assert docs["legacy"]["issues"]
    assert docs["expired"]["issues"] == []
    assert docs["future"]["issues"] == []

    hits = retrieve("接口配置", root=tmp_path, now="2026-12-15")
    assert [hit["name"] for hit in hits] == ["good"]
    assert hits[0]["authority"] == "canonical"
    assert hits[0]["version"] == "2"
    assert hits[0]["updated_at"] == "2026-12-01"


def test_same_topic_conflict_prefers_authority_then_version_then_freshness(tmp_path):
    """互斥同主题组按权威→版本→更新时间裁决，不把冲突版本一起注入。"""
    _write(tmp_path, "canonical", topic="config", authority="canonical",
           version="1", updated="2026-01-01", body="配置裁决 canonical")
    _write(tmp_path, "verified", topic="config", authority="verified",
           version="9", updated="2026-12-10", body="配置裁决 verified")
    _write(tmp_path, "term-v1", topic="terms", authority="verified",
           version="1", updated="2026-12-10", body="术语 配置 版本一")
    _write(tmp_path, "term-v2", topic="terms", authority="verified",
           version="2", updated="2026-01-01", body="术语 配置 版本二")

    hits = retrieve("配置", root=tmp_path, top_k=5, now="2026-12-15")
    names = {hit["name"] for hit in hits}
    assert names == {"canonical", "term-v2"}
    canonical = next(hit for hit in hits if hit["name"] == "canonical")
    assert canonical["resolution"] == "conflict:verified"


def test_supersedes_removes_old_document_even_when_new_does_not_match(tmp_path):
    """显式 supersedes 让旧文档彻底退出检索，避免只命中旧说法。"""
    _write(tmp_path, "old", topic="terms", authority="canonical",
           version="1", body="独占旧术语 Alpha")
    _write(tmp_path, "new", topic="terms", authority="canonical",
           version="2", supersedes="old", body="新定义 Beta")

    assert retrieve("Alpha", root=tmp_path, now="2026-12-15") == []


def test_conflicts_with_and_unresolved_tie_fail_closed(tmp_path):
    """显式冲突跨主题裁决；治理优先级完全并列时两个文档都排除。"""
    _write(tmp_path, "official", topic="api", authority="canonical",
           version="2", body="冲突抽样 官方说法")
    _write(tmp_path, "draft", topic="legacy", authority="reference",
           version="8", conflicts_with="official", body="冲突抽样 草稿说法")
    _write(tmp_path, "tie-a", topic="ambiguous", authority="verified",
           version="1", updated="2026-12-01", body="并列冲突关键字")
    _write(tmp_path, "tie-b", topic="ambiguous", authority="verified",
           version="1", updated="2026-12-01", body="并列冲突关键字")

    hits = retrieve("冲突抽样 并列冲突关键字", root=tmp_path, top_k=5,
                    now="2026-12-15")
    assert [hit["name"] for hit in hits] == ["official"]
