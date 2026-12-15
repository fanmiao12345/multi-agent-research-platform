"""统一任务入口的命令行客户端。默认 Mock；不在命令行接收密钥。

CLI 是应用层的一层薄适配器：参数被转换成 ``TaskRequest``，研究任务随后
交给 ``ResearchApplication`` 或自适应编排执行器。命令输出保持为单个 JSON
载荷，便于脚本消费；调度计划等辅助信息写到 stderr。

安全边界包括不把 API Key 作为参数暴露在进程列表或 shell 历史中。真实模型
配置由配置文件或环境提供，最终失败会以结构化错误返回，不静默降级到 Mock。
"""
import argparse
import json
import sys

from src.application.request import TaskRequest
from src.application.research import (ResearchApplication, follow_up_revision,
                                      resume_research_job)
from src.harness.models.factory import ModelConfigError


def _print_result(result, *, workspace=None) -> int:
    """把应用结果渲染成稳定的终端 JSON，并计算进程退出码。

    ``result`` 可为通用 Agent 或研究链返回对象；二者共享
    ``root_job_id``、``termination_reason`` 和 ``final_text``，研究链还可能
    提供 ``draft_level``。来源统计从任务目录的 ``sources.json`` 读取，文件
    缺失或损坏时只省略统计，不能影响主结果输出。

    返回 0 仅表示 ``termination_reason == "success"``；业务上未完成、预算
    终止或失败均返回 1。该函数只读运行产物并打印 JSON，不修改任务状态。
    """
    from pathlib import Path
    from config.settings import load_settings

    # 先构造与具体流程无关的公共字段，研究链字段按存在性追加，防止 CLI
    # 对通用 Agent 结果做不成立的属性假设。
    payload = {"root_job_id": result.root_job_id, "run_id": getattr(result, "run_id", None),
               "termination_reason": result.termination_reason,
               "final_text": result.final_text}
    if getattr(result, "draft_level", None):
        payload["draft_level"] = result.draft_level
        payload["message"] = getattr(result, "message", "")
    root = Path(workspace) if workspace else load_settings().workspace_dir
    index_path = root / "jobs" / (result.root_job_id or "") / "sources.json"
    if index_path.exists():
        # 来源索引属于可选展示信息；损坏时宁可隐藏统计，也不能把已经成功的
        # 研究结果误报成命令失败。
        try:
            records = json.loads(index_path.read_text(encoding="utf-8")).get("sources", [])
        except Exception:
            records = []
        counts: dict[str, int] = {}
        for record in records:
            counts[record.get("status", "?")] = counts.get(record.get("status", "?"), 0) + 1
        payload["sources"] = {"total": len(records),
                              "usable": counts.get("ok", 0) + counts.get("partial", 0),
                              "statuses": counts}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if result.termination_reason == "success" else 1


def _run_orchestrated(request, *, workspace, plan_only) -> int:
    """执行自适应多智能体研究入口（D1-01/02、S8）。

    流程固定为：预留根任务 → 调度智能体选型 → 按方案执行 → 返回过程记录。
    根任务必须先于调度创建，这样选型调用、子任务和执行结果都能归到同一
    账本，失败后也仍有可追溯的根记录。

    request 是统一任务请求（含文件/模型/预算/硬要求等全部字段），原样传给执行器。
    ``plan_only`` 为真时停在方案输出，不产生研究正文。

    副作用包括创建根任务目录、写账本/过程记录和调用模型；这些动作都在
    当前命令的显式研究请求范围内。调度或执行异常继续由 ``main`` 统一转成
    非零退出码。
    """
    import time
    import uuid
    from pathlib import Path

    from config.settings import load_settings
    from src.application.orchestration import (OrchestrationExecutor,
                                               OrchestrationScheduler,
                                               caps_of)
    from src.harness.run_store import write_json

    settings = load_settings()
    caps = caps_of(request)
    if plan_only:
        from src.harness.planning.understanding import understand_task

        understanding = understand_task(request, network_available=bool(settings.search_provider))
        plan, meta = OrchestrationScheduler().plan_request(
            request, budget_caps=caps, understanding=understanding)
        print(json.dumps({"orchestration_plan": plan.as_dict(), "plan_meta": meta},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return 0
    llm = None
    if request.mode == "real":
        from src.harness.models import factory
        llm = factory.build_adapter(request.profile, settings, mode="real")
    # D1-02：root_job 先于调度创建，编排全程挂在同一根记录下
    root_job_id = "job_" + uuid.uuid4().hex
    root_dir = (Path(workspace) if workspace else settings.workspace_dir) / "jobs" / root_job_id
    root_dir.mkdir(parents=True, exist_ok=True)
    write_json(root_dir / "orchestration.json",
               {"schema_version": 2, "root_job_id": root_job_id,
                "topic": request.task, "status": "reserved",
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    # D2-01：调度调用统一经根网关记账（purpose=orchestration_plan, role=scheduler）
    from src.harness.model_gateway import JobLedger, job_scope
    ledger = JobLedger(root_dir, request)
    scheduler = OrchestrationScheduler(llm)
    started = time.time()
    # job_scope 把选型阶段的所有模型调用绑定到根账本；离开作用域后再
    # 结束账本，避免子任务预留和调度费用落进不同任务。
    with job_scope(ledger):
        plan, meta = scheduler.plan_request(request, budget_caps=caps)
    meta["scheduler_elapsed_seconds"] = round(time.time() - started, 3)
    meta["scheduler_calls"] = ledger.summary()["call_count"]
    ledger.finish("completed")
    # 方案展示走 stderr：stdout 保持单个可解析 JSON（方式告知最终也并入结果载荷）
    print(json.dumps({"orchestration_plan": plan.as_dict(), "plan_meta": meta,
                      "root_job_id": root_job_id},
                     ensure_ascii=False, indent=2), file=sys.stderr)
    if llm is None and plan.mode in ("debate", "dynamic_team"):
        from src.harness.models import factory
        llm = factory.build_adapter(request.profile, settings, mode=request.mode)
    executor = OrchestrationExecutor(workspace_root=workspace, settings=settings, llm=llm)
    record = executor.execute_plan(request, plan, budget_caps=caps, plan_meta=meta,
                                   root_job_id=root_job_id)
    record["mode_effective"] = plan.mode
    # D2-02：子任务成本已由执行器经 reserve/settle 入根账本（含未知保守入账），
    # CLI 不再重复汇总。
    root = Path(workspace) if workspace else settings.workspace_dir
    job_dir = root / "jobs" / (record.get("root_job_id") or "")
    # 过程记录由执行器维护并随执行推进写入（orchestration.json），此处不再重复落盘
    print(json.dumps({"root_job_id": record.get("root_job_id"),
                      "draft_level": record.get("draft_level"),
                      "termination_reason": record.get("termination_reason", ""),
                      "message": record.get("message", ""),
                      "degraded": record.get("degraded", False),
                      "process_record": str(job_dir / "orchestration.json")
                      if job_dir.is_dir() else "",
                      "orchestration_plan": plan.as_dict(),
                      "plan_meta": meta},
                     ensure_ascii=False, indent=2))
    return 0 if record.get("termination_reason") == "success" else 1


def main():
    """解析 CLI 参数并分派到普通运行、编排、续跑或追问改稿。

    本函数是命令行边界：它先把 ``args`` 中的短选项名映射到
    ``TaskRequest`` 字段，再执行输入互斥校验。任何 ``ValueError``、
    配置错误或未预期异常都会输出不含请求正文和密钥的结构化错误。

    该函数会读取配置文件、创建运行产物并可能发起模型/网络调用。显式
    ``--resume-job`` 与 ``--revise-job`` 要求 ``--workspace``，避免误操作
    默认目录中的同名任务。
    """
    parser = argparse.ArgumentParser(description="运行任务并保存根任务账本")
    parser.add_argument("task", nargs="?")
    parser.add_argument("--mode", choices=("mock", "real"), default="mock")
    parser.add_argument("--profile")
    parser.add_argument("--max-calls", type=int, default=40)
    # Q3-02/O-04 校准（2026-09-20）后，Q4-D1（2026-09-23）再校准输出/调用兜底：
    # 8192/12 是闭卷问答口径，研究链逐来源证据+写作在结构上必然触顶（见 docs/BUDGET_CALIBRATION.md）
    parser.add_argument("--max-output-tokens", type=int, default=65536)
    # Q3-02/O-04 校准（2026-09-20 用户拍板，见 docs/BUDGET_CALIBRATION.md）：
    # 300→600（Q2-01 p95=369s 超旧默认 23%）；费用兜底 0.15（原 None=真实模式不传参不封顶）
    parser.add_argument("--max-seconds", type=float, default=600)
    parser.add_argument("--max-cost", type=float, default=0.15)
    parser.add_argument("--workspace")
    parser.add_argument("--import-file", action="append", default=[],
                        help="本地 TXT/Markdown 资料文件路径，可重复；只读原文")
    parser.add_argument("--import-text", action="append", default=[],
                        help="粘贴文本资料，可重复")
    parser.add_argument("--import-url", action="append", default=[],
                        help="用户指定的 http(s) 网页链接，可重复；按默认安全策略抓取正文")
    parser.add_argument("--allow-network", action="store_true",
                        help="声明允许联网研究；配置 SEARCH_PROVIDER=bing_scrape 后在真实模式自动搜索")
    parser.add_argument("--flow", choices=("agent", "research"), default="agent",
                        help="agent=通用Agent循环（默认）；research=资料整理/研究写作链（需资料）")
    parser.add_argument("--resume-job",
                        help="对指定研究写作任务续跑（按检查点跳过已完成阶段，需 --workspace）")
    parser.add_argument("--revise-job",
                        help="对指定任务追问改稿：以最新报告为原稿续用同批资料（需 --revise-text 与 --workspace）")
    parser.add_argument("--revise-text",
                        help="改稿指令文本（配合 --revise-job）")
    parser.add_argument("--require-section", action="append", default=[],
                        help="任务要求的必需章节名，可重复；研究写作链在程序层复验，缺失不算验收通过")
    parser.add_argument("--forbid-claim", action="append", default=[],
                        help="正文中不得出现的表述，可重复；S8-C 起程序层只提示疑似命中，判定交评测/人工")
    parser.add_argument("--key-fact", action="append", default=[],
                        help="任务要求覆盖的关键事实，可重复；未逐字覆盖记 warn（不阻塞验收）")
    parser.add_argument("--orchestration", choices=("auto", "single", "fixed", "manager_worker", "fanout", "dynamic_team", "debate"), default="auto",
                        help="执行方式（仅 --flow research 生效，S8 首版）：auto=调度智能体在 "
                             "fixed/fanout 间选型；fixed=固定研究链；fanout=拆子题并行研究后成稿。"
                             "选型失败自动降级 fixed；调度调用在真实模式计一次模型调用")
    parser.add_argument("--plan-only", action="store_true",
                        help="只输出执行方案（模式/理由/子任务/预算）不执行，配合 --orchestration")
    args = vars(parser.parse_args())
    workspace = args.pop("workspace")
    resume_job = args.pop("resume_job")
    revise_job = args.pop("revise_job")
    revise_text = args.pop("revise_text")
    task = args.pop("task")
    orchestration = args.pop("orchestration")
    plan_only = args.pop("plan_only")
    # argparse 使用单数参数名方便用户输入，TaskRequest 使用复数集合；
    # 在这里一次性完成映射，避免请求对象依赖 CLI 命名。
    args["orchestration"] = orchestration   # D1-01：方式进入统一请求快照
    args["required_sections"] = tuple(args.pop("require_section"))
    args["forbidden_claims"] = tuple(args.pop("forbid_claim"))
    args["key_facts"] = tuple(args.pop("key_fact"))
    try:
        if plan_only and (resume_job or revise_job or args["flow"] != "research"):
            parser.error("--plan-only 仅用于新的 research 任务")
        # 续跑与改稿是带状态的独立入口，必须先于新任务构造执行；两者都
        # 要求显式工作区，不能根据当前目录猜测任务归属。
        if resume_job:
            if not workspace:
                parser.error("--resume-job 需要 --workspace 指向任务所在工作区")
            result = resume_research_job(workspace_root=workspace, job_id=resume_job)
            raise SystemExit(_print_result(result, workspace=workspace))
        if revise_job:
            if not workspace:
                parser.error("--revise-job 需要 --workspace 指向任务所在工作区")
            if not revise_text:
                parser.error("--revise-job 需要 --revise-text 改稿指令")
            result = follow_up_revision(workspace_root=workspace, job_id=revise_job,
                                        instruction=revise_text)
            raise SystemExit(_print_result(result, workspace=workspace))
        args["texts"] = tuple(args.pop("import_text"))
        args["files"] = tuple(args.pop("import_file"))
        args["urls"] = tuple(args.pop("import_url"))
        if task is None:
            parser.error("需要提供任务文本（或使用 --resume-job）")
        try:
            request = TaskRequest(task=task, **args)
        except ValueError as e:
            parser.error(str(e))
        # 只有非 fixed 的研究任务进入自适应编排；fixed 直接走标准研究链，
        # 通用 agent flow 也保持既有 ResearchApplication 入口。
        if request.flow == "research" and (plan_only or request.orchestration != "fixed"):
            raise SystemExit(_run_orchestrated(request, workspace=workspace,
                                               plan_only=plan_only))
        app = ResearchApplication(request, workspace_root=workspace)
        result = app.run()
        raise SystemExit(_print_result(result, workspace=workspace))
    except ModelConfigError as e:
        parser.error(str(e))
    except ValueError as e:
        print(json.dumps({"status": "failed", "error_type": type(e).__name__,
                          "message": str(e)}, ensure_ascii=False))
        raise SystemExit(1) from None
    except Exception as e:
        # 异常消息只格式化类型与文本，不附加请求头、模型 Key 或资料正文。
        print(json.dumps({"status": "failed", "error_type": type(e).__name__,
                          "message": str(e)}, ensure_ascii=False))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
