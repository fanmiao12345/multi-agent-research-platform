# -*- coding: utf-8 -*-
"""测试：S5 Web 工作台研究任务（队列/进度/取消/恢复/证据/导出/安全/重启持久）。

服务在临时 workspace 中真实运行 HTTP 和队列 worker，模型工厂替换为桩大脑。
用例覆盖研究链生命周期、阶段边界取消、检查点续跑、写接口防护、重启持久化和
自动恢复的安全分流，强调未知副作用必须转人工。
"""
import http.client
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from src.interfaces.web.workbench import make_server
from tests._s4_pipeline_brain import S4Brain

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture()
def client(monkeypatch):
    """启动 S5 工作台、替换模型工厂并清理 worker 和临时目录。"""
    ws = os.path.join(ROOT, "workspaces", "_t_web5_" + uuid.uuid4().hex[:6])
    os.makedirs(ws, exist_ok=True)
    monkeypatch.setattr("src.harness.models.factory.build_adapter",
                        lambda *a, **kw: S4Brain())
    server = make_server(workspaces=ws, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    yield conn, ws, server, monkeypatch
    conn.close()
    state = server.RequestHandlerClass.state
    state.stop_worker()
    with state.lock:
        workers = list(state.running.values())
    for worker in workers:
        worker.join(timeout=2)
    server.shutdown()
    server.server_close()
    shutil.rmtree(ws, ignore_errors=True)


def _post(conn, path, payload=None, headers=None):
    """发送 POST，返回状态、解析结果和响应头。"""
    body = json.dumps(payload) if payload is not None else ""
    conn.request("POST", path, body=body,
                 headers={"Content-Type": "application/json",
                          **(headers or {})})
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8")
    try:
        data = json.loads(raw) if raw else {}
    except Exception:
        data = raw
    return resp.status, data, dict(resp.getheaders())


def _get(conn, path, headers=None):
    """发送 GET，返回状态、解析结果和响应头。"""
    conn.request("GET", path, headers=headers or {})
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8")
    try:
        data = json.loads(raw) if raw else {}
    except Exception:
        data = raw
    return resp.status, data, dict(resp.getheaders())


def _wait_job(conn, job_id, predicate, timeout=20):
    """轮询任务进度直到条件满足，超时输出最后状态便于诊断。"""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        status, data, _ = _get(conn, f"/api/jobs/{job_id}/progress")
        if status == 200 and predicate(data):
            return data
        last = data
        time.sleep(0.1)
    _, listing, _ = _get(conn, "/api/jobs")
    raise AssertionError(
        f"等待 job {job_id} 超时。last={json.dumps(last, ensure_ascii=False)[:400]} "
        f"jobs={json.dumps(listing, ensure_ascii=False)[:400]}")


def _submit_research(conn, **extra):
    """提交标准研究任务并断言已进入队列。"""
    payload = {"task": "写一份带引用的整理报告", "flow": "research",
               "texts": ["甲资料：结论甲为 42%。\n乙资料：方法乙可复现。\n"],
               "max_calls": 20}
    payload.update(extra)
    status, info, _ = _post(conn, "/api/runs", payload)
    assert status == 200, info
    assert info["status"] == "queued" and info["job_id"].startswith("job_")
    return info["job_id"]


def test_research_job_full_lifecycle_and_views(client):
    """研究任务应完成并暴露报告、证据、附件和队列列表。"""
    conn, ws, server, _ = client
    job_id = _submit_research(conn)
    progress = _wait_job(conn, job_id,
                         lambda d: (d.get("job_file") or {}).get("pipeline"))
    flat = progress["job_file"]["pipeline"]
    assert flat["draft_level"] == "accepted" and flat["termination_reason"] == "success"
    # 报告产物与证据端点
    status, artifacts, _ = _get(conn, f"/api/jobs/{job_id}/artifacts")
    reports = [a for a in artifacts["artifacts"] if a["kind"] == "report"]
    assert reports and reports[-1]["artifact_id"].startswith("report.v")
    latest = reports[-1]["artifact_id"]
    status, content, _ = _get(conn, f"/api/jobs/{job_id}/artifacts/{latest}/content")
    assert status == 200 and "# S4报告" in content and "[E-00" in content
    status, evidence, _ = _get(conn, f"/api/jobs/{job_id}/evidence")
    assert status == 200 and len(evidence["evidence"]) >= 1
    item = evidence["evidence"][0]
    assert item["evidence_id"].startswith("E-") and item.get("start", -1) >= 0
    # 下载是附件（不执行），文件名来自登记产物
    status, body, headers = _get(conn, f"/api/jobs/{job_id}/artifacts/{latest}/download")
    assert status == 200 and "attachment" in headers.get("Content-Disposition", "")
    assert body == content
    # 队列行终态与 job 列表
    row = (server.RequestHandlerClass.state).queue.get(job_id)
    assert row["status"] == "completed"
    status, listing, _ = _get(conn, "/api/jobs")
    assert any(j["job_id"] == job_id for j in listing["jobs"])


def test_research_job_cancel_converges(client, monkeypatch):
    """运行中的研究任务取消后应在阶段边界收敛并保留证据。"""
    conn, ws, server, _ = client
    calls = []

    class SlowBrain(S4Brain):
        """在素材阶段阻塞以给取消请求留出窗口。"""
        def _reply(self, purpose, user):
            """素材阶段休眠，其他阶段正常输出。"""
            if purpose == "material":
                calls.append("material")
                time.sleep(2.5)
            return super()._reply(purpose, user)
    monkeypatch.setattr("src.harness.models.factory.build_adapter",
                        lambda *a, **kw: SlowBrain())
    job_id = _submit_research(conn)
    # 等证据阶段完成（stage 钩子已记录）且材料阶段仍在执行时请求取消
    _wait_job(conn, job_id,
              lambda d: (d.get("job") or {}).get("stage") == "evidence:completed")
    status, outcome, _ = _post(conn, f"/api/jobs/{job_id}/cancel", {})
    assert status == 200 and outcome["status"] == "requested"
    progress = _wait_job(conn, job_id,
                         lambda d: (d.get("job") or {}).get("status") == "cancelled",
                         timeout=15)
    job_file = progress.get("job_file") or {}
    assert job_file.get("status") == "cancelled"
    assert "取消" in (job_file.get("pipeline") or {}).get("message", "")
    # 已保存的阶段产物保留（证据/素材），不会假装完成
    job_dir = Path(ws) / "jobs" / job_id
    assert (job_dir / "evidence.json").exists()


def test_fanout_preview_and_queued_execution_use_selected_mode(client):
    conn, workspace, server, _ = client
    payload = {"task": "写一份带引用的研究报告", "flow": "research", "mode": "mock",
               "orchestration": "fanout", "max_calls": 50, "max_cost": 0.30,
               "texts": ["第一段：结论甲为 42%。\n\n第二段：方法乙可复现。"]}
    state = server.RequestHandlerClass.state
    status, preview, _ = _post(conn, "/api/runs", {**payload, "plan_only": True})
    assert status in (200, 202) and preview["plan"]["mode"] == "fanout"
    assert not list((Path(workspace) / "jobs").glob("job_*"))
    status, queued, _ = _post(conn, "/api/runs", payload)
    assert status in (200, 202) and queued["status"] == "queued"
    job_id = queued["job_id"]
    _wait_job(conn, job_id, lambda _: state.queue.get(job_id)["status"] == "completed")
    job_dir = Path(workspace) / "jobs" / job_id
    record = json.loads((job_dir / "orchestration.json").read_text(encoding="utf-8"))
    assert record["plan"]["mode"] == "fanout"
    assert record["subtasks"] and all(item["child_job_id"] for item in record["subtasks"])
    items = json.loads((job_dir / "evidence.json").read_text(encoding="utf-8"))["items"]
    assert items and all(item["child_evidence_id"] for item in items)


def test_research_job_resume_after_failure(client, monkeypatch):
    """提纲失败后切回正常大脑可排队恢复为 accepted。"""
    conn, ws, server, _ = client

    class CrashBrain(S4Brain):
        """在提纲阶段抛异常的测试大脑。"""
        def _reply(self, purpose, user):
            """提纲阶段失败，其他阶段正常输出。"""
            if purpose == "outline":
                raise RuntimeError("模拟进程中断")
            return super()._reply(purpose, user)
    monkeypatch.setattr("src.harness.models.factory.build_adapter",
                        lambda *a, **kw: CrashBrain())
    job_id = _submit_research(conn)
    _wait_job(conn, job_id, lambda d: (d.get("job_file") or {}).get("error") is not None)
    # 切回好大脑并请求恢复
    monkeypatch.setattr("src.harness.models.factory.build_adapter",
                        lambda *a, **kw: S4Brain())
    status, info, _ = _post(conn, f"/api/jobs/{job_id}/resume", {})
    assert status == 202 and info["status"] == "resuming"
    progress = _wait_job(
        conn, job_id,
        lambda d: ((d.get("job_file") or {}).get("pipeline") or {})
        .get("draft_level") == "accepted", timeout=30)
    assert progress["job_file"]["status"] == "completed"


def test_write_api_security_guards(client):
    """写接口应限制 Host、请求体大小和 Content-Type，读接口保持可读。"""
    conn, ws, server, _ = client
    payload = json.dumps({"task": "t"})
    status, _, _ = _post(conn, "/api/runs", json.loads(payload),
                         headers={"Host": "evil.example"})
    assert status == 403
    status, _, _ = _post(conn, "/api/runs", json.loads(payload),
                         headers={"Host": "127.0.0.1"})
    assert status == 200
    conn.request("POST", "/api/runs", body="x" * (1024 * 1024 + 1),
                 headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    assert resp.status == 413
    resp.read()
    conn.request("POST", "/api/runs", body=json.dumps({"task": "t"}),
                 headers={"Content-Type": "text/plain"})
    resp = conn.getresponse()
    assert resp.status == 415
    resp.read()
    # 读接口不受 Host 限制影响
    status, _, _ = _get(conn, "/api/runs", headers={"Host": "evil.example"})
    assert status == 200


def test_jobs_survive_server_restart(client):
    """新服务实例读取同一 SQLite 后应看到已完成任务。"""
    conn, ws, server, _ = client
    job_id = _submit_research(conn)
    _wait_job(conn, job_id, lambda d: (d.get("job_file") or {}).get("status") == "completed")
    # 模拟重启：同工作区/同状态库起第二个服务实例
    second = make_server(workspaces=ws, port=0)
    thread = threading.Thread(target=second.serve_forever, daemon=True)
    thread.start()
    try:
        port = second.server_address[1]
        conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        status, data, _ = _get(conn2, "/api/jobs")
        assert any(j["job_id"] == job_id and j["status"] == "completed"
                   for j in data["jobs"])
        status, progress, _ = _get(conn2, f"/api/jobs/{job_id}/progress")
        assert (progress.get("job_file") or {}).get("status") == "completed"
        conn2.close()
    finally:
        second.shutdown()
        second.server_close()


def test_index_page_has_s5_panels(client):
    """首页应包含任务表和硬约束字段并提交相应参数。"""
    conn, ws, server, _ = client
    conn.request("GET", "/")
    resp = conn.getresponse()
    html = resp.read().decode("utf-8")
    assert 'id="flow"' in html and 'id="jobtbl"' in html
    assert 'id="reportview"' in html and 'id="btnexport"' in html
    assert "loadJobs" in html and "renderReportMarkdown" in html
    # 任务硬约束字段（S6-05 对齐）在表单上可用，且随 startRun 提交
    assert 'id="requireSections"' in html and 'id="forbidClaims"' in html
    assert 'id="keyFacts"' in html and "required_sections:lines(" in html


def test_research_job_hard_requirements_round_trip(client):
    """Web 表单的必需章节/禁语/关键事实进入请求、链内复验并可在进度里看到读数。"""
    conn, ws, server, _ = client
    job_id = _submit_research(conn, required_sections=["资料目录", "覆盖范围"],
                              forbidden_claims=["全体满意"],
                              key_facts=["不存在的事实"])
    progress = _wait_job(conn, job_id,
                         lambda d: (d.get("job_file") or {}).get("pipeline"))
    flat = progress["job_file"]["pipeline"]
    assert flat["draft_level"] == "accepted"
    # S4Brain 按提纲写章节：缺的必需章节由程序补入提纲，故 2/2 命中；硬要求可查
    assert flat["hard_checks"]["required_sections_total"] == 2
    assert flat["hard_checks"]["required_section_hits"] == 2
    assert flat["hard_checks"]["forbidden_hits"] == 0
    job_dir = Path(ws) / "jobs" / job_id
    saved = json.loads((job_dir / "request.json").read_text(encoding="utf-8"))
    assert saved["required_sections"] == ["资料目录", "覆盖范围"]
    assert saved["forbidden_claims"] == ["全体满意"] and saved["key_facts"] == ["不存在的事实"]
    pipeline = json.loads((job_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert pipeline["hard_requirements"]["required_sections"] == ["资料目录", "覆盖范围"]
    # 进度端点也把硬约束读数暴露给页面
    assert (progress.get("pipeline") or {}).get("result", {}).get("hard_checks")


def _stop_worker(state):
    """请求停 worker 并等待其退出（有界超时）。"""
    state.stop_worker()
    with state.lock:
        worker = state._worker_thread
    if worker is not None:
        worker.join(timeout=3)


def _interrupt_research_job(conn, server, *, unknown_operation=False):
    """跑完一次研究任务后模拟“进程中断”：删除终态文件、队列置 interrupted。"""
    job_id = _submit_research(conn)
    _wait_job(conn, job_id,
              lambda d: (d.get("job_file") or {}).get("status") == "completed")
    state = server.RequestHandlerClass.state
    _stop_worker(state)
    job_dir = Path(state.workspaces) / "jobs" / job_id
    (job_dir / "job.json").unlink()
    if unknown_operation:
        from src.harness.state.ops import OperationLedger
        OperationLedger(state.state_db, job_id).record(
            "external", "unknown", {"action": "test"})
    with state.state_db.write_tx() as db_conn:
        db_conn.execute(
            "UPDATE jobs SET status='interrupted', lease_owner='',"
            " lease_expires=0 WHERE job_id=?", (job_id,))
    return job_id, job_dir


def test_worker_renews_lease_during_blocking_execution(tmp_path, monkeypatch):
    from src.interfaces.web import workbench

    state = workbench.WorkbenchState(tmp_path)
    job_id = state.queue.submit(request={})
    claim = state.queue.claim("test-owner", lease_seconds=20)[0]
    original_expiry = state.queue.get(job_id)["lease_expires"]
    refreshed = threading.Event()
    heartbeat = state.queue.heartbeat

    def record_heartbeat(owner, target, *, lease_seconds):
        renewed = heartbeat(owner, target, lease_seconds=lease_seconds)
        if renewed:
            refreshed.set()
        return renewed

    def block_until_renewed(active):
        assert refreshed.wait(2)
        assert state.queue.get(job_id)["lease_expires"] > original_expiry
        state.queue.release(active.lease_owner, active.job_id, to="completed")

    monkeypatch.setattr(workbench, "_WORKER_HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(state.queue, "heartbeat", record_heartbeat)
    monkeypatch.setattr(state, "_execute_claim", block_until_renewed)
    state._run_claim(claim)
    assert state.queue.get(job_id)["status"] == "completed"


def test_job_writer_lock_excludes_other_process_until_exit(tmp_path):
    from src.interfaces.web.workbench import _exclusive_job_writer

    lock_path = tmp_path / "job.lock"
    ready_path = tmp_path / "holder.ready"
    holder = subprocess.Popen([sys.executable, "-c", """
import sys
import time
from pathlib import Path
from src.interfaces.web.workbench import _exclusive_job_writer
with _exclusive_job_writer(Path(sys.argv[1]), lambda: True) as acquired:
    assert acquired
    Path(sys.argv[2]).touch()
    time.sleep(30)
""", str(lock_path), str(ready_path)], cwd=ROOT)
    try:
        deadline = time.monotonic() + 10
        while not ready_path.exists() and holder.poll() is None and time.monotonic() < deadline:
            time.sleep(0.025)
        assert ready_path.exists() and holder.poll() is None
        lease = iter((True, False))
        with _exclusive_job_writer(lock_path, lambda: next(lease, False)) as acquired:
            assert not acquired
        assert holder.poll() is None
    finally:
        holder.terminate()
        holder.wait(timeout=10)
    deadline = time.monotonic() + 3
    with _exclusive_job_writer(lock_path, lambda: time.monotonic() < deadline) as acquired:
        assert acquired


def test_start_background_scans_then_starts_worker(tmp_path):
    """服务启动先扫描租约，再幂等拉起 worker。"""
    from src.interfaces.web.workbench import WorkbenchState
    state = WorkbenchState(tmp_path)
    calls = []
    state.queue.startup_scan = lambda: calls.append("scan") or []
    state._ensure_worker = lambda: calls.append("worker")
    try:
        assert state.start_background() == []
        assert calls == ["scan", "worker"]
    finally:
        state.state_db.close()


def test_resume_decision_keeps_orchestration_jobs_manual(tmp_path):
    """有编排产物的任务不得自动恢复，必须留人工判断。"""
    from src.interfaces.web.workbench import WorkbenchState
    state = WorkbenchState(tmp_path)
    job_dir = tmp_path / "jobs" / ("job_" + "a" * 32)
    job_dir.mkdir(parents=True)
    (job_dir / "orchestration.json").write_text("{}", encoding="utf-8")
    try:
        action, reason = state._resume_decision(job_dir)
        assert action == "blocked" and "人工" in reason
    finally:
        state.state_db.close()


def test_queued_job_runs_when_server_starts(tmp_path, monkeypatch):
    """启动时已排队任务应由新 worker 自动执行。"""
    from config.settings import Settings
    from src.application.request import TaskRequest
    from src.interfaces.web.workbench import WorkbenchState
    monkeypatch.setattr("src.harness.models.factory.build_adapter",
                        lambda *a, **kw: S4Brain())
    settings = Settings(workspace_dir=tmp_path)
    seed = WorkbenchState(tmp_path, settings=settings)
    request = TaskRequest(task="写一份带引用的整理报告", mode="mock",
                          texts=("甲资料：结论甲为 42%。\n乙资料：方法乙可复现。\n",),
                          flow="research", max_calls=20)
    payload = request.snapshot()
    payload["texts"] = list(request.texts)
    job_id = seed.queue.submit(kind="research", request=payload, stage="queued")
    seed.state_db.close()
    server = make_server(workspaces=tmp_path, port=0, settings=settings)
    try:
        row = {}
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            row = server.RequestHandlerClass.state.queue.get(job_id) or {}
            if row.get("status") == "completed":
                break
            time.sleep(0.1)
        assert row.get("status") == "completed", row
        job_file = json.loads(
            (tmp_path / "jobs" / job_id / "job.json").read_text(encoding="utf-8"))
        assert (job_file.get("pipeline") or {}).get("draft_level") == "accepted"
    finally:
        server.RequestHandlerClass.state.stop_worker()
        server.server_close()


def test_interrupted_research_job_auto_resumes_on_restart(client):
    """有阶段检查点且无未知操作的 interrupted 任务应自动续跑。"""
    conn, ws, server, _ = client
    job_id, job_dir = _interrupt_research_job(conn, server)
    second = make_server(workspaces=ws, port=0)
    try:
        row = {}
        job_file = {}
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            row = second.RequestHandlerClass.state.queue.get(job_id) or {}
            try:
                job_file = json.loads(
                    (job_dir / "job.json").read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError):
                job_file = {}
            if row.get("status") == "completed" and job_file.get("resume") is True:
                break
            time.sleep(0.1)
        assert row.get("status") == "completed", row
        assert job_file.get("resume") is True
        pipeline = job_file.get("pipeline") or {}
        assert pipeline.get("draft_level") == "accepted"
        assert any(stage.get("status") == "resumed"
                   for stage in pipeline.get("stages") or [])
    finally:
        _stop_worker(second.RequestHandlerClass.state)
        second.server_close()


def test_interrupted_research_job_with_unknown_operation_stays_manual(client):
    """存在 unknown 外部操作的任务应转 failed 并留给人工核实。"""
    conn, ws, server, _ = client
    job_id, job_dir = _interrupt_research_job(conn, server, unknown_operation=True)
    second = make_server(workspaces=ws, port=0)
    try:
        row = {}
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            row = second.RequestHandlerClass.state.queue.get(job_id) or {}
            if row.get("status") == "failed":
                break
            time.sleep(0.1)
        assert row.get("status") == "failed", row
        assert row.get("error") == "resume_blocked"
        assert "人工" in (row.get("message") or "")
        assert not (job_dir / "job.json").exists()
    finally:
        _stop_worker(second.RequestHandlerClass.state)
        second.server_close()


def test_manual_resume_rejected_while_worker_owns_job(client):
    """其他 worker 持有未过期租约时手动恢复应返回 409。"""
    conn, ws, server, _ = client
    job_id = _submit_research(conn)
    _wait_job(conn, job_id,
              lambda d: (d.get("job_file") or {}).get("status") == "completed")
    state = server.RequestHandlerClass.state
    job_dir = Path(ws) / "jobs" / job_id
    (job_dir / "job.json").unlink()
    with state.state_db.write_tx() as db_conn:
        db_conn.execute(
            "UPDATE jobs SET status='running', lease_owner='other',"
            " lease_expires=? WHERE job_id=?",
            (time.time() + 600, job_id))
    status, info, _ = _post(conn, f"/api/jobs/{job_id}/resume", {})
    assert status == 409 and "运行" in info["error"]
