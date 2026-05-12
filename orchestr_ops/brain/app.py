from __future__ import annotations

from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import urlencode
import uuid

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse

from orchestr_ops.llm import ConfiguredLLMPlanner, PlanResult, PlanStep, plan_to_dict

from .blacklist import find_blacklist_matches, load_blacklist, write_default_blacklist_config
from .client import node_get, node_post
from .kb import KnowledgeBase
from .log_store import LogStore
from orchestr_ops.security import BrainSecurity, write_default_security_config


def create_brain_app(
    entry_node: str,
    db_path: str | Path = "var/orchestr_ops.sqlite3",
    llm_config_path: str | Path = "config/llm.json",
    blacklist_config_path: str | Path = "config/blacklist.json",
    kb_root: str | Path = "data/kb",
    max_planning_rounds: int = 3,
    security_config_path: str | Path = "config/security.json",
) -> FastAPI:
    app = FastAPI(title="orchestr-ops brain")
    llm = ConfiguredLLMPlanner(llm_config_path)
    app.state.entry_node = entry_node.rstrip("/")
    app.state.log_store = LogStore(db_path)
    app.state.blacklist_config_path = Path(blacklist_config_path)
    app.state.kb = KnowledgeBase(kb_root, llm_config_path)
    app.state.security = BrainSecurity(security_config_path)
    app.state.log_store.security = app.state.security
    app.state.plans = {}
    app.state.runs = {}
    app.state.max_planning_rounds = max(1, max_planning_rounds)

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return Path(__file__).parents[1].joinpath("static", "index.html").read_text()

    @app.get("/api/nodes")
    async def nodes() -> dict[str, Any]:
        return await sync_nodes(app.state.entry_node, app.state.log_store)

    @app.patch("/api/nodes/{node_id}")
    async def update_node(node_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if "display_name" not in payload and "favorite" not in payload:
            raise HTTPException(status_code=400, detail="missing update fields")
        kwargs: dict[str, Any] = {}
        if "display_name" in payload:
            kwargs["display_name"] = payload.get("display_name")
        if "favorite" in payload:
            kwargs["favorite"] = payload.get("favorite")
        node = app.state.log_store.update_node_settings(node_id, **kwargs)
        return {"ok": True, "node": node}

    @app.post("/api/intent")
    async def intent(payload: dict[str, Any]) -> dict[str, Any]:
        prompt = str(payload.get("prompt") or "")
        conversation_id = str(payload.get("conversation_id") or uuid.uuid4())
        run_id = str(payload.get("run_id") or uuid.uuid4())
        app.state.log_store.add_chat_message(
            conversation_id=conversation_id,
            role="user",
            content=prompt,
            payload={"prompt": prompt, "conversation_id": conversation_id},
            created_at=time.time(),
        )
        nodes_payload = await sync_nodes(app.state.entry_node, app.state.log_store)
        available_nodes = nodes_payload.get("members", [])
        knowledge_refs = search_knowledge(app.state.kb, prompt)
        available_operations = await node_operations(app.state.entry_node, app.state.security)
        try:
            plan = llm.plan_steps(prompt, available_nodes, knowledge_refs, available_operations)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        plan.steps = map_plan_steps(plan, available_nodes)

        audit_status = "review"
        risk_level = "medium"
        audit_reasons: list[str] = []
        try:
            audit = llm.audit(prompt, plan)
            audit_status = audit.status
            risk_level = audit.risk_level
            audit_reasons = audit.reasons
        except ValueError as exc:
            audit_reasons = [f"审计失败，默认转人工确认: {exc}"]

        blacklist_matches = find_blacklist_matches(prompt, plan, load_blacklist(app.state.blacklist_config_path))
        if blacklist_matches:
            audit_status = "review"
            risk_level = "high"
            audit_reasons.append("命中黑名单防火墙，必须人工确认。")

        plan_id = str(uuid.uuid4())
        response = {
            "plan_id": plan_id,
            "conversation_id": conversation_id,
            "run_id": run_id,
            "run_status": "planned",
            "stop_requested": False,
            "stopped_by_user": False,
            "planning_round_count": 0,
            "max_planning_rounds": app.state.max_planning_rounds,
            "rounds": [],
            "stop_reason": None,
            "audit_status": audit_status,
            "risk_level": risk_level,
            "audit_reasons": audit_reasons,
            "blacklist_matches": blacklist_matches,
            "knowledge_refs": knowledge_refs,
            "auto_executed": False,
            **plan_to_dict(plan),
        }
        response["audit_log"] = build_audit_log(plan, available_nodes, audit_status, audit_reasons, blacklist_matches)
        app.state.plans[plan_id] = {
            "prompt": prompt,
            "plan": plan,
            "response": response,
            "conversation_id": conversation_id,
            "created_at": time.time(),
        }

        if audit_status == "allow":
            run_state = create_run_state(app.state.runs, run_id)
            adaptive_result = await execute_adaptive_plan(
                app.state.entry_node,
                llm,
                prompt,
                plan,
                available_nodes,
                knowledge_refs,
                available_operations,
                run_state,
                app.state.max_planning_rounds,
                app.state.blacklist_config_path,
                conversation_id,
                app.state.security,
            )
            await sync_node_logs(app.state.entry_node, app.state.log_store)
            response["auto_executed"] = True
            response["run_status"] = run_state["status"]
            response["stop_requested"] = bool(run_state.get("stop_requested"))
            response["stopped_by_user"] = run_state["status"] == "stopped"
            response.update(adaptive_result)

        response_created_at = time.time()
        response["created_at"] = response_created_at
        app.state.log_store.add_chat_message(
            conversation_id=conversation_id,
            role="assistant",
            content=render_plan_message(response),
            payload=response,
            created_at=response_created_at,
        )
        return response

    @app.post("/api/plans/{plan_id}/execute")
    async def execute_saved_plan(plan_id: str, request: Request) -> dict[str, Any]:
        saved = app.state.plans.get(plan_id)
        if not saved:
            raise HTTPException(status_code=404, detail="plan not found")
        payload = await optional_json(request)
        conversation_id = str(saved.get("conversation_id") or saved["response"].get("conversation_id") or uuid.uuid4())
        run_id = str(payload.get("run_id") or uuid.uuid4())
        run_state = create_run_state(app.state.runs, run_id)
        nodes_payload = await sync_nodes(app.state.entry_node, app.state.log_store)
        available_nodes = nodes_payload.get("members", [])
        available_operations = await node_operations(app.state.entry_node, app.state.security)
        adaptive_result = await execute_adaptive_plan(
            app.state.entry_node,
            llm,
            saved["prompt"],
            saved["plan"],
            available_nodes,
            saved["response"].get("knowledge_refs") or [],
            available_operations,
            run_state,
            app.state.max_planning_rounds,
            app.state.blacklist_config_path,
            conversation_id,
            app.state.security,
        )
        await sync_node_logs(app.state.entry_node, app.state.log_store)
        response = saved["response"] | {
            "conversation_id": conversation_id,
            "run_id": run_id,
            "run_status": run_state["status"],
            "stop_requested": bool(run_state.get("stop_requested")),
            "stopped_by_user": run_state["status"] == "stopped",
            **adaptive_result,
        }
        system_created_at = time.time()
        app.state.log_store.add_chat_message(
            conversation_id=conversation_id,
            role="system",
            content=f"已确认执行计划 {plan_id}。",
            payload={"plan_id": plan_id, "conversation_id": conversation_id},
            created_at=system_created_at,
        )
        response_created_at = time.time()
        response["created_at"] = response_created_at
        app.state.log_store.add_chat_message(
            conversation_id=conversation_id,
            role="assistant",
            content=response["analysis"],
            payload=response,
            created_at=response_created_at,
        )
        return response

    @app.post("/api/runs/{run_id}/stop")
    async def stop_run(run_id: str) -> dict[str, Any]:
        run_state = request_stop(app.state.runs, run_id)
        return {
            "ok": True,
            "run_id": run_id,
            "run_status": run_state["status"],
            "stop_requested": True,
            "message": "已请求停止，当前已下发步骤会完成，后续步骤将跳过。",
        }

    @app.post("/api/tasks")
    async def tasks(payload: dict[str, Any]) -> dict[str, Any]:
        operation = payload.get("operation")
        targets = payload.get("target_node_ids") or ["all"]
        params = payload.get("params") or {}
        conversation_id = str(payload.get("conversation_id") or uuid.uuid4())
        result = await node_post(
            app.state.entry_node,
            "/node/tasks",
            {
                "conversation_id": conversation_id,
                "operation": operation,
                "target_node_ids": targets,
                "params": params,
            },
            app.state.security,
        )
        await sync_node_logs(app.state.entry_node, app.state.log_store)
        execution_summary = summarize_legacy_task_result(result)
        response = {
            "operation": operation,
            "conversation_id": conversation_id,
            "target_node_ids": targets,
            "params": params,
            "execution_summary": execution_summary,
            "log_query": build_log_query(execution_summary),
            "analysis": fallback_analysis(execution_summary),
        }
        system_created_at = time.time()
        app.state.log_store.add_chat_message(
            conversation_id=conversation_id,
            role="system",
            content=f"已确认执行操作 {operation}，目标 {', '.join(targets)}。",
            payload={
                "conversation_id": conversation_id,
                "operation": operation,
                "target_node_ids": targets,
                "params": params,
            },
            created_at=system_created_at,
        )
        response_created_at = time.time()
        response["created_at"] = response_created_at
        app.state.log_store.add_chat_message(
            conversation_id=conversation_id,
            role="assistant",
            content=response["analysis"],
            payload=response,
            created_at=response_created_at,
        )
        return response

    @app.get("/api/chat/messages")
    async def chat_messages(limit: int = 100) -> dict[str, Any]:
        safe_limit = max(1, min(limit, 500))
        return {"messages": app.state.log_store.chat_messages(limit=safe_limit)}

    @app.get("/api/logs")
    async def logs(
        node_id: str | None = None,
        start_time: float | None = None,
        end_time: float | None = None,
        q: str | None = None,
        conversation_id: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        await sync_node_logs(app.state.entry_node, app.state.log_store)
        safe_limit = max(1, min(limit, 500))
        return {
            "logs": app.state.log_store.query(
                node_id=node_id,
                start_time=start_time,
                end_time=end_time,
                q=q,
                conversation_id=conversation_id,
                limit=safe_limit,
            )
        }

    @app.get("/api/kb")
    async def kb_list() -> dict[str, Any]:
        return {"documents": app.state.kb.list_documents()}

    @app.post("/api/kb")
    async def kb_upload(file: UploadFile = File(...)) -> dict[str, Any]:
        try:
            document = app.state.kb.add_markdown(file.filename or "document.md", await file.read())
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "document": document}

    @app.get("/api/kb/{doc_id}/preview", response_class=PlainTextResponse)
    async def kb_preview(doc_id: str) -> str:
        try:
            _, source = app.state.kb.get_document(doc_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="document not found") from exc
        return source

    @app.get("/api/kb/{doc_id}/download")
    async def kb_download(doc_id: str) -> FileResponse:
        try:
            metadata = app.state.kb.read_metadata(doc_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="document not found") from exc
        return FileResponse(app.state.kb.source_path(doc_id), filename=metadata["filename"], media_type="text/markdown")

    @app.delete("/api/kb/{doc_id}")
    async def kb_delete(doc_id: str) -> dict[str, Any]:
        try:
            app.state.kb.delete_document(doc_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="document not found") from exc
        return {"ok": True}

    return app


def init_blacklist_config(path: str | Path, *, force: bool = False) -> Path:
    return write_default_blacklist_config(path, force=force)


def init_security_config(path: str | Path, *, force: bool = False) -> Path:
    return write_default_security_config(path, force=force)


async def sync_node_logs(entry_node: str, store: LogStore) -> int:
    query = urlencode({"limit": 1000})
    payload = await node_get(entry_node, f"/node/logs?{query}", getattr(store, "security", None))
    return store.insert_many(payload.get("logs") or [])


async def sync_nodes(entry_node: str, store: LogStore) -> dict[str, Any]:
    payload = await node_get(entry_node, "/node/peers", getattr(store, "security", None))
    store.upsert_nodes(payload.get("members") or [])
    return {"self": payload.get("self"), "members": store.list_nodes()}


async def node_operations(entry_node: str, security: BrainSecurity | None = None) -> list[str]:
    try:
        payload = await node_get(entry_node, "/node/operations", security)
    except Exception:
        return []
    return [str(item) for item in payload.get("operations") or []]


def search_knowledge(kb: KnowledgeBase, prompt: str) -> list[dict[str, Any]]:
    try:
        return kb.search(prompt, limit=4)
    except Exception as exc:
        return [{"error": str(exc)}]


def map_plan_steps(plan: PlanResult, available_nodes: list[dict[str, Any]]) -> list[PlanStep]:
    mapped: list[PlanStep] = []
    for step in plan.steps:
        target_node_ids = map_target_names_to_node_ids(step.target_names, available_nodes)
        mapped.append(
            PlanStep(
                operation=step.operation,
                target_names=step.target_names,
                params={**step.params, "target_node_ids": target_node_ids},
                reason=step.reason,
            )
        )
    return mapped


async def optional_json(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def create_run_state(runs: dict[str, dict[str, Any]], run_id: str) -> dict[str, Any]:
    existing = runs.get(run_id) or {}
    run_state = {
        "run_id": run_id,
        "status": "running",
        "stop_requested": bool(existing.get("stop_requested")),
        "created_at": existing.get("created_at") or time.time(),
        "updated_at": time.time(),
    }
    if run_state["stop_requested"]:
        run_state["status"] = "stop_requested"
    runs[run_id] = run_state
    return run_state


def request_stop(runs: dict[str, dict[str, Any]], run_id: str) -> dict[str, Any]:
    run_state = runs.get(run_id)
    if not run_state:
        run_state = {"run_id": run_id, "created_at": time.time()}
        runs[run_id] = run_state
    if run_state.get("status") not in {"completed", "stopped", "failed"}:
        run_state["status"] = "stop_requested"
        run_state["stop_requested"] = True
    run_state["updated_at"] = time.time()
    return run_state


async def execute_plan(
    entry_node: str,
    plan: PlanResult,
    run_state: dict[str, Any] | None = None,
    conversation_id: str | None = None,
    security: BrainSecurity | None = None,
) -> dict[str, Any]:
    step_results: list[dict[str, Any]] = []
    skipped_steps: list[dict[str, Any]] = []
    for index, step in enumerate(plan.steps, start=1):
        if run_state and run_state.get("stop_requested"):
            skipped_steps.extend(plan_step_to_skipped_dict(item, skipped_index) for skipped_index, item in enumerate(plan.steps[index - 1 :], start=index))
            run_state["status"] = "stopped"
            run_state["updated_at"] = time.time()
            break
        params = dict(step.params)
        targets = params.pop("target_node_ids", ["all"])
        payload = {
            "conversation_id": conversation_id,
            "operation": step.operation,
            "target_node_ids": targets,
            "params": params,
        }
        if security is None:
            result = await node_post(entry_node, "/node/tasks", payload)
        else:
            result = await node_post(entry_node, "/node/tasks", payload, security)
        step_results.append(
            {
                "index": index,
                "operation": step.operation,
                "target_node_ids": targets,
                "params": params,
                "result": result,
            }
        )
        if run_state and run_state.get("stop_requested"):
            skipped_steps.extend(plan_step_to_skipped_dict(item, skipped_index) for skipped_index, item in enumerate(plan.steps[index:], start=index + 1))
            run_state["status"] = "stopped"
            run_state["updated_at"] = time.time()
            break
    else:
        if run_state:
            run_state["status"] = "completed"
            run_state["updated_at"] = time.time()
    return {"steps": step_results, "skipped_steps": skipped_steps, "stopped_by_user": bool(skipped_steps)}


async def execute_adaptive_plan(
    entry_node: str,
    llm: ConfiguredLLMPlanner,
    prompt: str,
    initial_plan: PlanResult,
    available_nodes: list[dict[str, Any]],
    knowledge_refs: list[dict[str, Any]],
    available_operations: list[str],
    run_state: dict[str, Any],
    max_rounds: int,
    blacklist_config_path: str | Path,
    conversation_id: str | None = None,
    security: BrainSecurity | None = None,
) -> dict[str, Any]:
    current_plan = initial_plan
    rounds: list[dict[str, Any]] = []
    all_steps: list[dict[str, Any]] = []
    all_skipped_steps: list[dict[str, Any]] = []
    aggregate_audit_log: list[dict[str, Any]] = []
    stop_reason = "enough_information"

    for round_number in range(1, max_rounds + 1):
        if run_state.get("stop_requested"):
            stop_reason = "stopped_by_user"
            all_skipped_steps.extend(
                plan_step_to_skipped_dict(step, index)
                for index, step in enumerate(current_plan.steps, start=len(all_steps) + len(all_skipped_steps) + 1)
            )
            run_state["status"] = "stopped"
            break

        audit_status, risk_level, audit_reasons, blacklist_matches = audit_plan(
            llm, prompt, current_plan, blacklist_config_path
        )
        round_audit_log = build_audit_log(
            current_plan, available_nodes, audit_status, audit_reasons, blacklist_matches, round_number
        )
        aggregate_audit_log.extend(round_audit_log)
        if audit_status != "allow":
            stop_reason = "manual_review_required"
            rounds.append(
                {
                    "round": round_number,
                    "steps": plan_to_dict(current_plan)["steps"],
                    "audit_status": audit_status,
                    "risk_level": risk_level,
                    "audit_reasons": audit_reasons,
                    "blacklist_matches": blacklist_matches,
                    "audit_log": round_audit_log,
                    "decision": "review",
                    "explanation": "本轮规划需要人工确认，已停止自动执行。",
                }
            )
            run_state["status"] = "review"
            break

        execution = await execute_plan(entry_node, current_plan, run_state, conversation_id, security)
        round_summary = summarize_execution(execution)
        all_steps.extend(execution.get("steps") or [])
        all_skipped_steps.extend(execution.get("skipped_steps") or [])
        rounds.append(
            {
                "round": round_number,
                "steps": plan_to_dict(current_plan)["steps"],
                "audit_status": audit_status,
                "risk_level": risk_level,
                "audit_reasons": audit_reasons,
                "blacklist_matches": blacklist_matches,
                "audit_log": round_audit_log,
                "execution_summary": round_summary,
                "decision": "executed",
                "explanation": current_plan.explanation,
            }
        )
        aggregate_summary = summarize_execution(
            {"steps": all_steps, "skipped_steps": all_skipped_steps, "stopped_by_user": run_state["status"] == "stopped"}
        )
        if run_state.get("status") == "stopped":
            stop_reason = "stopped_by_user"
            break
        if round_number >= max_rounds:
            stop_reason = "max_rounds_reached"
            break

        try:
            replan = llm.replan(
                prompt, available_nodes, knowledge_refs, available_operations, rounds, aggregate_summary
            )
        except Exception as exc:
            stop_reason = "replan_failed"
            rounds[-1]["replan_error"] = str(exc)
            break
        rounds[-1]["replan_decision"] = replan.decision
        rounds[-1]["replan_explanation"] = replan.explanation
        if replan.decision != "continue" or not replan.steps:
            stop_reason = "enough_information"
            if replan.final_answer_hint:
                rounds[-1]["final_answer_hint"] = replan.final_answer_hint
            break
        current_plan = PlanResult(
            steps=map_plan_steps(
                PlanResult(replan.steps, replan.explanation, current_plan.target_names, replan.provider, replan.model),
                available_nodes,
            ),
            explanation=replan.explanation,
            target_names=current_plan.target_names,
            provider=replan.provider,
            model=replan.model,
        )

    aggregate_execution = {
        "steps": all_steps,
        "skipped_steps": all_skipped_steps,
        "stopped_by_user": stop_reason == "stopped_by_user",
    }
    aggregate_summary = summarize_execution(aggregate_execution)
    analysis = analyze_execution(llm, prompt, initial_plan, aggregate_summary, knowledge_refs)
    return {
        "rounds": rounds,
        "planning_round_count": len(rounds),
        "max_planning_rounds": max_rounds,
        "stop_reason": stop_reason,
        "audit_log": aggregate_audit_log,
        "execution_summary": aggregate_summary,
        "log_query": build_log_query(aggregate_summary),
        "analysis": analysis,
    }


def audit_plan(
    llm: ConfiguredLLMPlanner,
    prompt: str,
    plan: PlanResult,
    blacklist_config_path: str | Path,
) -> tuple[str, str, list[str], list[dict[str, Any]]]:
    audit_status = "review"
    risk_level = "medium"
    audit_reasons: list[str] = []
    try:
        audit = llm.audit(prompt, plan)
        audit_status = audit.status
        risk_level = audit.risk_level
        audit_reasons = audit.reasons
    except ValueError as exc:
        audit_reasons = [f"审计失败，默认转人工确认: {exc}"]
    blacklist_matches = find_blacklist_matches(prompt, plan, load_blacklist(blacklist_config_path))
    if blacklist_matches:
        audit_status = "review"
        risk_level = "high"
        audit_reasons.append("命中黑名单防火墙，必须人工确认。")
    return audit_status, risk_level, audit_reasons, blacklist_matches


def plan_step_to_skipped_dict(step: PlanStep, index: int) -> dict[str, Any]:
    params = dict(step.params)
    targets = params.pop("target_node_ids", ["all"])
    return {
        "index": index,
        "operation": step.operation,
        "target_node_ids": targets,
        "params": params,
        "reason": step.reason,
        "status": "skipped",
    }


def build_audit_log(
    plan: PlanResult,
    available_nodes: list[dict[str, Any]],
    audit_status: str,
    audit_reasons: list[str],
    blacklist_matches: list[dict[str, Any]],
    round_number: int = 1,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    node_labels = node_label_map(available_nodes)
    audit_result = audit_result_label(audit_status, audit_reasons, blacklist_matches)
    description_parts = [str(item) for item in audit_reasons if str(item)]
    if blacklist_matches:
        description_parts.extend(str(item.get("reason") or item.get("value")) for item in blacklist_matches)
    audit_description = " ".join(description_parts)
    for step in plan.steps:
        params = dict(step.params)
        target_ids = params.get("target_node_ids") or ["all"]
        machines = expand_machine_labels(target_ids, available_nodes, node_labels)
        for machine in machines:
            rows.append(
                {
                    "machine": machine,
                    "operation": step.operation,
                    "audit_result": audit_result,
                    "description": " ".join(part for part in [f"第 {round_number} 轮", step.reason, audit_description] if part).strip(),
                    "round": round_number,
                }
            )
    return rows


def node_label_map(available_nodes: list[dict[str, Any]]) -> dict[str, str]:
    return {
        str(node.get("node_id")): str(node.get("display_name") or node.get("node_id"))
        for node in available_nodes
        if node.get("node_id")
    }


def expand_machine_labels(
    target_ids: list[str], available_nodes: list[dict[str, Any]], labels: dict[str, str]
) -> list[str]:
    if not target_ids or target_ids == ["all"] or "all" in target_ids:
        machines = [labels[str(node["node_id"])] for node in available_nodes if node.get("node_id")]
        return machines or ["all"]
    return [labels.get(str(target), str(target)) for target in target_ids]


def audit_result_label(
    audit_status: str, audit_reasons: list[str], blacklist_matches: list[dict[str, Any]]
) -> str:
    if blacklist_matches:
        return "黑名单拦截"
    if audit_status == "allow":
        return "自动放行"
    if any("审计失败" in reason for reason in audit_reasons):
        return "审计失败转人工"
    return "等待确认"


def summarize_execution(execution: dict[str, Any]) -> dict[str, Any]:
    steps: list[dict[str, Any]] = []
    skipped_steps: list[dict[str, Any]] = []
    command_evidence: list[dict[str, Any]] = []
    task_ids: list[str] = []
    conversation_ids: list[str] = []
    operations: list[str] = []
    total = 0
    failed = 0
    started_at_values: list[float] = []
    finished_at_values: list[float] = []
    for step in execution.get("steps") or []:
        operation = str(step.get("operation") or "")
        operations.append(operation)
        task = step.get("result") or {}
        task_id = str(task.get("task_id") or "")
        if task_id:
            task_ids.append(task_id)
        conversation_id = str(task.get("conversation_id") or "")
        if conversation_id:
            conversation_ids.append(conversation_id)
        step_total = 0
        step_failed = 0
        failed_nodes: list[str] = []
        results = ((step.get("result") or {}).get("results") or {})
        for node_id, result in results.items():
            total += 1
            step_total += 1
            if not result.get("ok"):
                failed += 1
                step_failed += 1
                failed_nodes.append(str(node_id))
            evidence = build_command_evidence(node_id=str(node_id), operation=operation, params=step.get("params") or {}, result=result)
            command_evidence.append(evidence)
        created_at = task.get("created_at")
        if isinstance(created_at, (int, float)):
            started_at_values.append(float(created_at))
            finished_at_values.append(float(created_at))
        steps.append(
            {
                "index": step.get("index"),
                "operation": operation,
                "task_id": task_id,
                "target_node_ids": step.get("target_node_ids") or [],
                "node_steps": step_total,
                "failed_node_steps": step_failed,
                "failed_nodes": failed_nodes,
            }
        )
    for skipped in execution.get("skipped_steps") or []:
        skipped_steps.append(
            {
                "index": skipped.get("index"),
                "operation": skipped.get("operation"),
                "target_node_ids": skipped.get("target_node_ids") or [],
                "reason": skipped.get("reason") or "",
                "status": "skipped",
            }
        )
    return {
        "steps": steps,
        "skipped_steps": skipped_steps,
        "command_evidence": command_evidence[:50],
        "task_ids": task_ids,
        "conversation_ids": sorted(set(conversation_ids)),
        "operations": sorted(set(operations)),
        "total_node_steps": total,
        "failed_node_steps": failed,
        "skipped_step_count": len(skipped_steps),
        "ok": failed == 0,
        "stopped_by_user": bool(execution.get("stopped_by_user")),
        "started_at": min(started_at_values) if started_at_values else None,
        "finished_at": max(finished_at_values) if finished_at_values else None,
    }


def build_command_evidence(
    *, node_id: str, operation: str, params: dict[str, Any], result: dict[str, Any], max_chars: int = 2000
) -> dict[str, Any]:
    stdout = str(result.get("stdout") or "")
    stderr = str(result.get("stderr") or result.get("error") or "")
    evidence = {
        "node_id": node_id,
        "operation": operation,
        "params": params,
        "argv": result.get("argv") or [],
        "returncode": result.get("returncode"),
        "duration_ms": result.get("duration_ms"),
        "ok": bool(result.get("ok")),
        "stdout_excerpt": truncate_text(redact_text(stdout), max_chars),
        "stderr_excerpt": truncate_text(redact_text(stderr), max_chars),
    }
    if operation == "service_status_shell":
        evidence["service_state"] = infer_service_state(stdout, stderr, result.get("returncode"))
    return evidence


def infer_service_state(stdout: str, stderr: str, returncode: Any) -> str:
    text = f"{stdout}\n{stderr}".lower()
    if "could not be found" in text or "not-found" in text or "unit " in text and " not found" in text:
        return "not_found"
    if "active: active (running)" in text:
        return "active/running"
    if "active: failed" in text or "failed" in text and returncode not in (0, "0", None):
        return "failed"
    if "active: inactive" in text:
        return "inactive"
    return "unknown"


def redact_text(text: str) -> str:
    patterns = [
        r"(?i)(password\s*[=:]\s*)\S+",
        r"(?i)(token\s*[=:]\s*)\S+",
        r"(?i)(api[_-]?key\s*[=:]\s*)\S+",
        r"(?i)(secret\s*[=:]\s*)\S+",
        r"(?i)(key\s*[=:]\s*)\S+",
    ]
    redacted = text
    for pattern in patterns:
        redacted = re.sub(pattern, r"\1[REDACTED]", redacted)
    return redacted


def truncate_text(text: str, max_chars: int = 2000) -> str:
    return text if len(text) <= max_chars else text[:max_chars] + "...[truncated]"


def summarize_legacy_task_result(result: dict[str, Any]) -> dict[str, Any]:
    return summarize_execution(
        {
            "steps": [
                {
                    "index": 1,
                    "operation": result.get("operation"),
                    "target_node_ids": result.get("target_node_ids") or [],
                    "params": {},
                    "result": result,
                }
            ]
        }
    )


def build_log_query(execution_summary: dict[str, Any]) -> dict[str, Any]:
    task_ids = execution_summary.get("task_ids") or []
    conversation_ids = execution_summary.get("conversation_ids") or []
    operations = execution_summary.get("operations") or []
    started_at = execution_summary.get("started_at")
    finished_at = execution_summary.get("finished_at")
    has_time_window = started_at is not None and finished_at is not None
    return {
        "q": "" if has_time_window else (str(task_ids[0]) if task_ids else ""),
        "conversation_id": str(conversation_ids[0]) if conversation_ids else "",
        "task_ids": task_ids,
        "operations": operations,
        "start_time": max(float(started_at) - 5, 0) if started_at is not None else None,
        "end_time": float(finished_at) + 60 if finished_at is not None else None,
    }


def analyze_execution(
    llm: ConfiguredLLMPlanner,
    prompt: str,
    plan: PlanResult,
    execution_summary: dict[str, Any],
    knowledge_refs: list[dict[str, Any]],
) -> str:
    try:
        analysis = llm.analyze_execution(prompt, plan, execution_summary, knowledge_refs)
    except Exception:
        analysis = ""
    return analysis or fallback_analysis(execution_summary)


def fallback_analysis(execution_summary: dict[str, Any]) -> str:
    total = int(execution_summary.get("total_node_steps") or 0)
    failed = int(execution_summary.get("failed_node_steps") or 0)
    skipped = int(execution_summary.get("skipped_step_count") or 0)
    evidence = execution_summary.get("command_evidence") or []
    evidence_text = summarize_evidence_for_fallback(evidence)
    if execution_summary.get("stopped_by_user"):
        return f"已停止后续操作。停止前完成 {total} 个节点步骤，失败 {failed} 个，跳过 {skipped} 个后续步骤。{evidence_text} 原始节点输出可在执行日志页面查看。"
    if failed == 0:
        return f"执行完成，共 {total} 个节点步骤成功。{evidence_text} 原始节点输出可在执行日志页面查看。"
    return f"执行完成，共 {total} 个节点步骤，失败 {failed} 个。{evidence_text} 原始节点输出可在执行日志页面查看。"


def summarize_evidence_for_fallback(evidence: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in evidence[:5]:
        state = item.get("service_state")
        if state and state != "unknown":
            parts.append(f"{item.get('node_id')} {item.get('operation')} 状态: {state}。")
        elif not item.get("ok"):
            detail = item.get("stderr_excerpt") or item.get("stdout_excerpt") or item.get("returncode")
            parts.append(f"{item.get('node_id')} {item.get('operation')} 失败: {compact_value(detail)}。")
    return " ".join(parts)


def compact_value(value: Any, max_length: int = 160) -> str:
    text = str(value)
    return text if len(text) <= max_length else text[:max_length] + "..."


def render_plan_message(response: dict[str, Any]) -> str:
    if response.get("analysis"):
        return str(response["analysis"])
    status = "已自动执行" if response.get("auto_executed") else "等待确认"
    steps = response.get("steps") or []
    operations = ", ".join(str(step.get("operation")) for step in steps)
    return f"{response.get('explanation')} 审计: {response.get('audit_status')}({response.get('risk_level')})，{status}。步骤: {operations}"


def map_target_names_to_node_ids(target_names: list[str], available_nodes: list[dict[str, Any]]) -> list[str]:
    if not target_names or any(name == "all" for name in target_names):
        return ["all"]

    by_name = {
        str(node.get("display_name")): str(node["node_id"])
        for node in available_nodes
        if node.get("display_name") and node.get("node_id")
    }
    by_id = {str(node["node_id"]): str(node["node_id"]) for node in available_nodes if node.get("node_id")}

    mapped: list[str] = []
    for name in target_names:
        node_id = by_name.get(name) or by_id.get(name)
        if node_id and node_id not in mapped:
            mapped.append(node_id)
    return mapped or ["all"]
