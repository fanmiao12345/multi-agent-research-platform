# -*- coding: utf-8 -*-
"""测试：Web Agent Workbench API（M11 步骤 111-119，端到端 HTTP）。

每个 fixture 在临时 workspace 启动真实本地 HTTP 服务，覆盖页面、配置脱敏、
运行事件、任务详情、人工审批与并发请求。服务只监听回环地址，模型调用由
桩/Mock 替代；测试重点是接口边界和持久化事实。
"""
import http.client
import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path

import pytest

from src.harness.durable import save_plan
from src.harness.planning.task import Plan, Task
from src.interfaces.web.workbench import make_server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture()
def client():
    """启动临时 Workbench，并清理连接、待审批、后台线程和目录。"""
    ws = os.path.join(ROOT, "workspaces", "_t_web_" + uuid.uuid4().hex[:6])
    os.makedirs(ws, exist_ok=True)
    server = make_server(workspaces=ws, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    yield conn, ws
    conn.close()
    state = server.RequestHandlerClass.state
    with state.lock:
        pending = [(rid, r["request_id"]) for rid, r in state.pending.items()]
        workers = list(state.running.values())
    for rid, request_id in pending:
        try:
            state.decide(rid, request_id, "reject")
        except LookupError:
            pass
    for worker in workers:
        worker.join(timeout=3)
    server.shutdown()
    server.server_close()
    shutil.rmtree(ws, ignore_errors=True)


def _get(conn, path):
    """发送 GET 并解析 JSON 响应。"""
    conn.request("GET", path)
    resp = conn.getresponse()
    body = resp.read().decode("utf-8")
    return resp.status, json.loads(body) if body else {}


def _post(conn, path, payload):
    """发送 JSON POST 并解析 JSON 响应。"""
    conn.request("POST", path, body=json.dumps(payload),
                 headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    body = resp.read().decode("utf-8")
    return resp.status, json.loads(body) if body else {}


def test_index_and_run_dashboard(client):
    """首页和空 run 列表应能由本地服务返回。"""
    conn, ws = client
    conn.request("GET", "/")
    resp = conn.getresponse()
    assert resp.status == 200
    html = resp.read().decode("utf-8")
    assert html.startswith("<!doctype html>")
    assert '<input id="task"' in html
    assert "Agent Workbench" in html
    status, data = _get(conn, "/api/runs")
    assert status == 200 and data["runs"] == []


def test_config_api_and_real_missing_key_are_safe(client, monkeypatch):
    """真实模式缺 Key 时诊断和任务启动都应安全失败。"""
    conn, ws = client
    monkeypatch.setenv("MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("MODEL_API_KEY", "")
    status, report = _get(conn, "/api/config?mode=real")
    assert status == 200 and not report["ready"]
    assert "MODEL_API_KEY" in report["errors"][0]
    assert not report["connection_tested"]
    status, result = _post(conn, "/api/runs", {"task": "你好", "mode": "real"})
    assert status == 400 and "MODEL_API_KEY" in result["error"]
    assert _get(conn, "/api/runs")[1]["runs"] == []
    assert _get(conn, "/api/config?mode=mock")[1]["ready"]
    assert not _get(conn, "/api/config?mode=")[1]["ready"]


def test_context_diagnostics_only_return_observation_metadata(client, monkeypatch):
    from src.harness.memory import knowledge
    from src.harness.memory.long_term import LongTermStore

    conn, ws = client
    workspace = Path(ws)
    store = LongTermStore(workspace / "memory_store.json")
    active = store.remember("semantic", "SYNTHETIC_MEMORY_BODY", source="SYNTHETIC_SOURCE")
    store.remember("semantic", "SYNTHETIC_EXPIRED_BODY", expires_at="2000-01-01T00:00:00Z")
    root = workspace / "fixtures"
    root.mkdir()
    (root / "sample.md").write_text(
        "---\ntopic: sample\nauthority: reference\nversion: 1\nupdated_at: 2000-01-01\n"
        "---\nSYNTHETIC_KNOWLEDGE_BODY", encoding="utf-8")
    health_check = knowledge.knowledge_health
    monkeypatch.setattr(knowledge, "knowledge_health", lambda: health_check(root))

    status, health = _get(conn, "/api/context/health")
    assert status == 200
    assert health["memory_counts"] == {"semantic": {"active": 1, "expired": 1}}
    assert [item["status"] for item in health["knowledge"]] == ["eligible"]
    assert "SYNTHETIC_" not in json.dumps(health)

    run = workspace / "run_context"
    run.mkdir()
    (run / "run.json").write_text("{}", encoding="utf-8")
    data_path = run / "context.json"
    data_path.write_text(json.dumps({"records": [None, {
        "round": 1, "skill": "fixture_skill", "memory_ids": [active.id],
        "knowledge": ["sample.md", {"body": "SYNTHETIC_KNOWLEDGE_BODY"}],
        "skill_reason": "SYNTHETIC_REASON", "stats": {
            "total_estimated": 40, "raw_messages": "SYNTHETIC_PROMPT_BODY"},
    }], "skill": {"candidates": [None, {"name": "fixture_skill", "detail": "SYNTHETIC_TEXT"}]}}),
        encoding="utf-8")
    assert _get(conn, "/api/runs/run_context/context") == (200, {
        "rounds": [{"round": 1, "skill": "fixture_skill", "memory_count": 1,
                    "knowledge": ["sample.md"], "stats": {"total_estimated": 40}}],
        "skill_candidates": ["fixture_skill"],
    })

    data_path.write_text("[null]", encoding="utf-8")
    assert _get(conn, "/api/runs/run_context/context") == (200, {
        "rounds": [], "skill_candidates": [],
    })


def test_http_root_budget_and_ledger_view(client):
    """零调用上限应产生 cancelled 账本并可被详情 API 读取。"""
    conn, ws = client
    status, created = _post(conn, "/api/runs", {"task": "计算6*7", "mode": "mock", "max_calls": 0})
    assert status == 200
    # run.json 的 root_job_id 在 run 启动瞬间才写入，期间 /job 返回 {"note":…}，
    # 谓词必须容忍该窗口（偶发 AttributeError 修复，B3-00）。
    view = _wait_view(conn, created["run_id"], "job",
                      lambda d: (d.get("ledger") or {}).get("status") == "cancelled")
    assert view["ledger"]["call_count"] == 0 and view["ledger"]["stop_reason"] == "call_limit"
    assert "root_job_id" in _get(conn, f"/api/runs/{created['run_id']}/meta")[1]


def test_config_api_omits_key_and_endpoint(client, monkeypatch):
    """配置诊断响应不得回显 Key 或完整接口地址。"""
    conn, ws = client
    monkeypatch.setenv("MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("MODEL_API_KEY", "YOUR_API_KEY_HERE")
    monkeypatch.setenv("MODEL_BASE_URL", "https://api.example/v1")
    status, report = _get(conn, "/api/config?mode=real")
    assert status == 200 and report["ready"]
    assert "YOUR_API_KEY_HERE" not in json.dumps(report)
    assert "api.example" not in json.dumps(report)


def test_settings_page_has_model_config_panel(client):
    """设置页应包含模型目录、地址、Key 和模型列表控件。"""
    conn, ws = client
    conn.request("GET", "/")
    resp = conn.getresponse()
    html = resp.read().decode("utf-8")
    for marker in ('id="modelProvider"', 'id="modelBaseUrl"', 'id="modelApiKey"',
                   'id="modelName"', 'id="modelNameCustom"',
                   'id="btnFetchModels"', 'id="btnSaveModel"',
                   "loadModelConfig"):
        assert marker in html


def test_model_config_api_saves_and_masks_key(client, tmp_path, monkeypatch):
    """保存模型配置后应脱敏，并支持同厂商留空 Key。"""
    conn, ws = client
    import config.model_config as model_config
    monkeypatch.setattr(model_config, "LOCAL_MODEL_CONFIG",
                        tmp_path / "model_config.local.json")
    monkeypatch.setenv("MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("MODEL_NAME", "deepseek-chat")
    monkeypatch.setenv("MODEL_API_KEY", "")
    monkeypatch.setenv("MODEL_BASE_URL", "https://api.deepseek.com")

    status, view = _get(conn, "/api/model/config")
    assert status == 200
    assert {p["id"] for p in view["providers"]} >= {"openai", "deepseek", "custom"}
    assert "YOUR_API_KEY_HERE" not in json.dumps(view)

    status, saved = _post(conn, "/api/model/config", {
        "provider": "openai", "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o", "api_key": "YOUR_API_KEY_HERE"})
    assert status == 200 and saved["ok"] is True
    assert "YOUR_API_KEY_HERE" not in json.dumps(saved)

    status, view = _get(conn, "/api/model/config")
    assert status == 200 and view["provider"] == "openai"
    assert view["model"] == "gpt-4o" and view["key_configured"] is True
    assert view["source"] == "local"
    assert "YOUR_API_KEY_HERE" not in json.dumps(view)

    status, report = _get(conn, "/api/config?mode=real")
    assert status == 200 and report["ready"] is True
    assert report["provider"] == "openai" and report["model"] == "gpt-4o"
    assert "YOUR_API_KEY_HERE" not in json.dumps(report)

    # 留空 Key 表示沿用已保存的 Key；换厂商且没有 Key 时必须拒绝。
    status, saved = _post(conn, "/api/model/config", {
        "provider": "openai", "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini", "api_key": ""})
    assert status == 200 and saved["model"] == "gpt-4o-mini"
    status, error = _post(conn, "/api/model/config", {
        "provider": "moonshot", "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k", "api_key": ""})
    assert status == 400 and "API Key" in error["error"]


def test_model_list_api_does_not_echo_key(client, monkeypatch):
    """厂商模型列表响应不得包含提交的 Key。"""
    conn, ws = client
    monkeypatch.setattr(
        "src.interfaces.web.workbench.fetch_models",
        lambda provider, base_url, api_key: {
            "models": ["gpt-4o", "gpt-4o-mini"], "source": "remote", "warning": ""})
    status, data = _post(conn, "/api/model/models", {
        "provider": "openai", "base_url": "https://api.openai.com/v1",
        "api_key": "YOUR_API_KEY_HERE"})
    assert status == 200 and data["models"] == ["gpt-4o", "gpt-4o-mini"]
    assert "YOUR_API_KEY_HERE" not in json.dumps(data)


def test_real_eval_does_not_display_mock_report(client, monkeypatch):
    """真实评测未运行时应返回说明而不是展示 Mock 报告。"""
    conn, ws = client
    root = Path(ws)
    mock_report = root / "mock-report.json"
    mock_report.write_text(json.dumps({"meta": {"mode": "mock"}, "totals": {"passed": 5}}))
    monkeypatch.setattr("src.interfaces.web.workbench.EVAL_REPORT", mock_report)
    monkeypatch.setattr("src.interfaces.web.workbench.REAL_EVAL_REPORT", root / "missing.json")
    assert _get(conn, "/api/eval?mode=mock")[1]["totals"]["passed"] == 5
    real = _get(conn, "/api/eval?mode=real")[1]
    assert real["mode"] == "real" and "totals" not in real
    assert _get(conn, "/api/eval?mode=invalid")[0] == 400


def test_start_run_streaming_and_trace(client):
    """通用 Agent 运行应产生增量 trace、工具卡和终态元数据。"""
    conn, ws = client
    status, created = _post(conn, "/api/runs",
                            {"task": "帮我计算 6*7", "force_mock": True,
                             "max_iterations": 6})
    assert status == 200 and created["status"] == "ok"
    run_id = created["run_id"]
    assert run_id

    # Streaming 轮询：直到 run_end（113）
    after = 0
    seen = set()
    for _ in range(200):
        status, page = _get(conn, f"/api/runs/{run_id}/events?after={after}")
        after = page["after"]
        seen.update(e["type"] for e in page["new"])
        if "run_end" in seen:
            break
        time.sleep(0.05)
    assert "run_end" in seen and "llm_call" in seen

    # Trace / Timeline（117/112）
    status, trace = _get(conn, f"/api/runs/{run_id}/trace")
    assert status == 200 and len(trace["events"]) >= 4
    fields = {"run_id", "node", "type", "timestamp"}
    assert fields <= set(trace["events"][0])

    # Tool Cards（114）：calculator 调用仅公开观测元数据
    status, tools = _get(conn, f"/api/runs/{run_id}/tools")
    assert status == 200
    [card] = tools["tools"]
    assert card["name"] == "calculator" and card["result_chars"] > 0
    assert card["latency"] >= 0 and "result" not in card
    assert not any("arguments" in event or "result" in event for event in trace["events"]
                   if event["type"] in ("tool_call", "tool_result"))

    # Meta / Dashboard（111）
    status, meta = _get(conn, f"/api/runs/{run_id}/meta")
    assert status == 200 and meta["status"] == "completed"
    status, runs = _get(conn, "/api/runs")
    assert any(r["run_id"] == run_id for r in runs["runs"])


def test_plan_workspace_hitl_eval_panels(client):
    """计划、工作区、HITL 和评测端点应处理存在与不存在场景。"""
    conn, ws = client
    # 造一个带 plan 的 run 目录
    run_id = "plan-run-1"
    run_dir = os.path.join(ws, run_id)
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, "run.json"), "w", encoding="utf-8") as f:
        json.dump({"run_id": run_id, "status": "running", "model": "mock",
                   "input": "x"}, f)
    save_plan(run_dir, Plan(goal="g", tasks=[Task(id="T1", description="一"),
                                             Task(id="T2", description="二",
                                                  depends_on=["T1"])]))

    status, plan = _get(conn, f"/api/runs/{run_id}/plan")
    assert status == 200 and len(plan["tasks"]) == 2
    status, ws_view = _get(conn, f"/api/runs/{run_id}/workspace")
    assert status == 200 and {"run.json", "plan.json"} <= set(ws_view["files"])

    # 没有真实待审批调用的 run 不接受随意写入审批。
    status, hitl = _post(conn, "/api/hitl/decide",
                         {"run_id": run_id, "action": "approve", "payload": ""})
    assert status == 409
    assert not os.path.exists(os.path.join(run_dir, "hitl_decision.json"))

    # Eval Dashboard（119）：无报告时给出说明
    status, eval_view = _get(conn, "/api/eval")
    assert status == 200

    # 未知 run / 路径 404
    status, _ = _get(conn, "/api/runs/no-such/trace")
    assert status == 404
    status, _ = _get(conn, "/api/nope")
    assert status == 404


def _wait_view(conn, run_id, view, predicate):
    """轮询一个 run 视图直到条件满足，超时则让测试失败。"""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status, data = _get(conn, f"/api/runs/{run_id}/{view}")
        assert status == 200
        if predicate(data):
            return data
        time.sleep(0.01)
    pytest.fail(f"等待 {view} 超时")


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_http_approval_controls_actual_execution(client, monkeypatch, action):
    """批准执行高风险工具，拒绝则阻止；过期 request_id 无效。"""
    from src.harness.tools.registry import ToolRegistry, ToolSpec
    from src.harness.models import factory
    from src.llm.base import ChatResult, ToolCall
    conn, ws = client
    calls = []
    registry = ToolRegistry()
    registry.register(ToolSpec("guarded", "无副作用审批测试", lambda: calls.append(1) or "executed",
                               risk_level="HIGH"))
    monkeypatch.setattr(ToolRegistry, "with_builtins", classmethod(lambda cls: registry))
    class Brain:
        """首次返回工具调用、随后回显工具结果的审批测试模型。"""
        model_name = "offline-approval"
        run_mode = "mock"
        def chat(self, messages, tools=None):
            """根据最后消息类型返回工具请求或普通回答。"""
            if messages[-1]["role"] == "tool":
                return ChatResult(content=messages[-1]["content"])
            return ChatResult(tool_calls=[ToolCall("c1", "guarded")])
    monkeypatch.setattr(factory, "build_adapter", lambda *a, **kw: Brain())
    status, created = _post(conn, "/api/runs", {"task": "approval test"})
    run_id = created["run_id"]
    pending = _wait_view(conn, run_id, "hitl", lambda d: d["pending"])["pending"]
    assert calls == []
    assert _get(conn, f"/api/runs/{run_id}/meta")[1]["status"] == "waiting_human"
    assert _post(conn, "/api/hitl/decide", {"run_id": run_id,
        "request_id": "stale", "action": "approve"})[0] == 409
    assert _post(conn, "/api/hitl/decide", {"run_id": run_id,
        "request_id": pending["request_id"], "action": "invalid"})[0] == 400
    assert calls == []
    payload = {"run_id": run_id, "request_id": pending["request_id"], "action": action}
    assert _post(conn, "/api/hitl/decide", payload)[0] == 200
    meta = _wait_view(conn, run_id, "meta", lambda d: d["status"] == "completed")
    assert calls == ([1] if action == "approve" else [])
    assert ("executed" if action == "approve" else "permission-denied") in meta["final_text"]
    assert _post(conn, "/api/hitl/decide", payload)[0] == 409
    decision = json.loads(Path(ws, run_id, "hitl_decision.json").read_text(encoding="utf-8"))
    assert decision["action"] == action and decision["request_id"] == pending["request_id"]


def test_http_plain_answer_and_failure_are_visible(client, monkeypatch):
    """普通回答完整显示，运行异常只暴露类型而非私有详情。"""
    from src.harness.models import factory
    from src.llm.base import ChatResult
    conn, ws = client
    class Brain:
        """按输入返回普通回答或抛异常的测试模型。"""
        model_name = "offline-answer"
        run_mode = "mock"
        def chat(self, messages, tools=None):
            """普通任务返回文本，失败任务抛出私有异常。"""
            if messages[-1]["content"] == "fail":
                raise RuntimeError("synthetic hidden details")
            return ChatResult(content="普通回答 <img src=x onerror=void(0)>")
    monkeypatch.setattr(factory, "build_adapter", lambda *a, **kw: Brain())
    for task, expected in [("answer", "completed"), ("fail", "failed")]:
        status, created = _post(conn, "/api/runs", {"task": task})
        assert status == 200 and created["run_id"]
        meta = _wait_view(conn, created["run_id"], "meta",
                          lambda d: d["status"] in ("completed", "failed"))
        assert meta["status"] == expected
        if task == "answer":
            assert meta["final_text"] == "普通回答 <img src=x onerror=void(0)>"
        else:
            assert meta["error"] == "RuntimeError" and "synthetic hidden details" not in json.dumps(meta)


def test_concurrent_http_starts_keep_their_own_run_ids(client):
    """并发启动三个 run 时每个请求应关联各自的 run_id 和输入。"""
    from concurrent.futures import ThreadPoolExecutor
    conn, ws = client
    def start(task):
        """在独立连接上启动并等待一个任务完成。"""
        other = http.client.HTTPConnection(conn.host, conn.port, timeout=10)
        try:
            status, created = _post(other, "/api/runs", {"task": task, "force_mock": True})
            assert status == 200
            meta = _wait_view(other, created["run_id"], "meta", lambda d: d["status"] == "completed")
            return created["run_id"], meta["input"]
        finally:
            other.close()
    tasks = ["并发任务甲", "并发任务乙", "并发任务丙"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(start, tasks))
    assert len({r[0] for r in results}) == 3
    assert [r[1] for r in results] == tasks


def test_expired_approval_cannot_be_replayed(tmp_path):
    """审批等待超时应按拒绝收尾且不能被后续决策重放。"""
    from src.interfaces.web.workbench import WorkbenchState
    from src.harness.tools.registry import ToolSpec
    state = WorkbenchState(tmp_path, approval_timeout=0.1)
    spec = ToolSpec("guarded", "test", lambda: "ok", risk_level="HIGH")
    result = []
    worker = threading.Thread(target=lambda: result.append(state.wait_for_approval("r1", spec, {})))
    worker.start()
    worker.join(timeout=2)
    assert not worker.is_alive() and result == [False]
    assert state.approval_view("r1") == {"pending": None}
    with pytest.raises(LookupError):
        state.decide("r1", "expired-request", "approve")
