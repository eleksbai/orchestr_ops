from __future__ import annotations

import asyncio
import json

from orchestr_ops.brain.blacklist import DEFAULT_BLACKLIST_CONFIG, find_blacklist_matches
from orchestr_ops.brain import app as brain_app
from orchestr_ops.brain.app import (
    build_audit_log,
    build_log_query,
    create_run_state,
    execute_adaptive_plan,
    execute_plan,
    redact_text,
    summarize_execution,
    truncate_text,
)
from orchestr_ops.brain.kb import KnowledgeBase
from orchestr_ops.brain.log_store import LogStore
from orchestr_ops.llm import ConfiguredLLMPlanner
from orchestr_ops.node.logs import build_execution_log
from orchestr_ops.operations import DEFAULT_COMMANDS_CONFIG, execute_operation, render_argv


def test_mock_planner_expands_health_check_to_diagnostics(tmp_path):
    config_path = tmp_path / "llm.json"
    config_path.write_text(json.dumps({"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}))
    planner = ConfiguredLLMPlanner(config_path)

    plan = planner.plan_steps("检查所有节点健康", [{"node_id": "node-a", "display_name": "生产A"}])

    assert [step.operation for step in plan.steps] == ["metrics_snapshot", "service_status_shell", "system_info"]
    assert all(step.target_names == ["all"] for step in plan.steps)


def test_service_planner_uses_shell_status_not_mock_status(tmp_path):
    config_path = tmp_path / "llm.json"
    config_path.write_text(json.dumps({"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}))
    planner = ConfiguredLLMPlanner(config_path)

    plan = planner.plan_steps("检查 u24 的 docker 服务", [{"node_id": "node-a", "display_name": "u24"}])

    operations = [step.operation for step in plan.steps]
    assert "service_status_shell" in operations
    assert "service_status" not in operations


def test_service_planner_without_service_name_uses_empty_params(tmp_path):
    config_path = tmp_path / "llm.json"
    config_path.write_text(json.dumps({"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}))
    planner = ConfiguredLLMPlanner(config_path)

    plan = planner.plan_steps("检查服务状态", [{"node_id": "node-a", "display_name": "u24"}])

    assert plan.steps[0].operation == "service_status_shell"
    assert "service" not in plan.steps[0].params


def test_blacklist_forces_review_for_high_risk_operation():
    config = {"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}
    import tempfile

    with tempfile.NamedTemporaryFile("w+") as handle:
        handle.write(json.dumps(config))
        handle.flush()
        planner = ConfiguredLLMPlanner(handle.name)
        plan = planner.plan_steps("重启 nginx.service", [], [], [])

    matches = find_blacklist_matches("重启 nginx.service", plan, DEFAULT_BLACKLIST_CONFIG)

    assert any(match["type"] == "operation" and match["value"] == "service_restart" for match in matches)


def test_metrics_snapshot_operation_returns_resource_sections():
    result = asyncio.run(execute_operation("node-a", "metrics_snapshot", {}))

    assert result["ok"] is True
    assert "cpu" in result
    assert "memory" in result
    assert "disk" in result
    assert "uptime" in result


def test_configured_command_uses_fixed_argv_template(tmp_path):
    config_path = tmp_path / "commands.json"
    config_path.write_text(
        json.dumps(
            {
                "operations": {
                    "echo_service": {
                        "argv": ["/bin/echo", "{service}"],
                        "params": {"service": {"pattern": "^[A-Za-z0-9_.@:-]+$", "default": "demo"}},
                    }
                }
            }
        )
    )

    result = asyncio.run(execute_operation("node-a", "echo_service", {"service": "nginx.service"}, config_path))

    assert result["ok"] is True
    assert result["argv"] == ["/bin/echo", "nginx.service"]
    assert result["stdout"].strip() == "nginx.service"


def test_configured_command_accepts_service_name_alias(tmp_path):
    config_path = tmp_path / "commands.json"
    config_path.write_text(
        json.dumps(
            {
                "operations": {
                    "echo_service": {
                        "argv": ["/bin/echo", "{service}"],
                        "params": {"service": {"pattern": "^[A-Za-z0-9_.@:-]+$", "default": "demo"}},
                    }
                }
            }
        )
    )

    result = asyncio.run(execute_operation("node-a", "echo_service", {"service_name": "docker"}, config_path))

    assert result["ok"] is True
    assert result["argv"] == ["/bin/echo", "docker"]
    assert result["stdout"].strip() == "docker"


def test_service_status_shell_without_service_runs_systemctl_status(tmp_path):
    config_path = tmp_path / "commands.json"
    config_path.write_text(
        json.dumps(
            {
                "operations": {
                    "service_status_shell": {
                        "argv": ["/bin/echo", "systemctl", "status", "{service}"],
                        "params": {"service": {"pattern": "^[A-Za-z0-9_.@:-]+$", "required": False}},
                    }
                }
            }
        )
    )

    result = asyncio.run(execute_operation("node-a", "service_status_shell", {}, config_path))

    assert result["ok"] is True
    assert result["argv"] == ["/bin/echo", "systemctl", "status"]
    assert result["stdout"].strip() == "systemctl status"


def test_default_service_status_shell_without_service_renders_plain_systemctl_status():
    spec = DEFAULT_COMMANDS_CONFIG["operations"]["service_status_shell"]

    assert render_argv(spec["argv"], {}, spec["params"]) == ["systemctl", "status"]
    assert render_argv(spec["argv"], {"service_name": "docker"}, spec["params"]) == [
        "systemctl",
        "status",
        "docker",
    ]


def test_journal_tail_requires_service_name(tmp_path):
    config_path = tmp_path / "commands.json"
    config_path.write_text(
        json.dumps(
            {
                "operations": {
                    "journal_tail": {
                        "argv": ["/bin/echo", "journalctl", "-u", "{service}", "-n", "{lines}"],
                        "params": {
                            "service": {"pattern": "^[A-Za-z0-9_.@:-]+$", "required": True},
                            "lines": {"type": "int", "default": 50},
                        },
                    }
                }
            }
        )
    )

    result = asyncio.run(execute_operation("node-a", "journal_tail", {}, config_path))

    assert result["ok"] is False
    assert "param 'service' is required" in result["error"]


def test_kb_mock_provider_upload_search_preview_delete(tmp_path):
    config_path = tmp_path / "llm.json"
    config_path.write_text(json.dumps({"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}))
    kb = KnowledgeBase(tmp_path / "kb", config_path)

    document = kb.add_markdown("runbook.md", b"# Runbook\n\nUse metrics_snapshot for health checks.")
    refs = kb.search("health metrics", limit=1)
    metadata, source = kb.get_document(document["doc_id"])
    kb.delete_document(document["doc_id"])

    assert metadata["filename"] == "runbook.md"
    assert "metrics_snapshot" in source
    assert refs and refs[0]["filename"] == "runbook.md"
    assert kb.list_documents() == []


def test_execution_summary_keeps_raw_results_out_of_chat_payload():
    execution = {
        "steps": [
            {
                "index": 1,
                "operation": "metrics_snapshot",
                "target_node_ids": ["node-a"],
                "params": {},
                "result": {
                    "task_id": "task-1",
                    "operation": "metrics_snapshot",
                    "created_at": 123.0,
                    "results": {
                        "node-a": {
                            "ok": True,
                            "stdout": "raw output should stay in logs",
                            "disk": {"used_percent": 65},
                        }
                    },
                },
            }
        ]
    }

    summary = summarize_execution(execution)
    log_query = build_log_query(summary)

    assert summary["task_ids"] == ["task-1"]
    assert summary["total_node_steps"] == 1
    assert "result" not in summary["steps"][0]
    assert summary["command_evidence"][0]["stdout_excerpt"] == "raw output should stay in logs"
    assert log_query["q"] == ""
    assert log_query["start_time"] == 118.0


def test_mock_analysis_uses_summary_not_raw_execution(tmp_path):
    config_path = tmp_path / "llm.json"
    config_path.write_text(json.dumps({"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}))
    planner = ConfiguredLLMPlanner(config_path)
    plan = planner.plan_steps("检查所有节点健康", [])
    summary = {
        "total_node_steps": 1,
        "failed_node_steps": 1,
        "command_evidence": [
            {
                "node_id": "node-a",
                "operation": "service_status_shell",
                "ok": False,
                "returncode": 3,
                "duration_ms": 4.2,
                "stdout_excerpt": "Active: inactive",
                "stderr_excerpt": "",
                "service_state": "inactive",
            }
        ],
    }

    analysis = planner.analyze_execution("检查所有节点健康", plan, summary, [])

    assert "失败 1 个" in analysis
    assert "inactive" in analysis


def test_command_evidence_redacts_and_truncates_output():
    assert redact_text("password=abc token:xyz api_key=123") == "password=[REDACTED] token:[REDACTED] api_key=[REDACTED]"
    assert truncate_text("abcdef", 3) == "abc...[truncated]"


def test_audit_log_expands_all_targets_by_node_order():
    config = {"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}
    import tempfile

    with tempfile.NamedTemporaryFile("w+") as handle:
        handle.write(json.dumps(config))
        handle.flush()
        planner = ConfiguredLLMPlanner(handle.name)
        plan = planner.plan_steps("检查所有节点健康", [])

    rows = build_audit_log(
        plan,
        [{"node_id": "node-a", "display_name": "生产A"}, {"node_id": "node-b", "display_name": "生产B"}],
        "allow",
        ["只读诊断操作，可自动执行。"],
        [],
    )

    assert rows[0]["machine"] == "生产A"
    assert rows[1]["machine"] == "生产B"
    assert rows[0]["operation"] == "metrics_snapshot"
    assert rows[0]["audit_result"] == "自动放行"


def test_audit_log_marks_blacklist_as_blocked():
    config = {"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}
    import tempfile

    with tempfile.NamedTemporaryFile("w+") as handle:
        handle.write(json.dumps(config))
        handle.flush()
        planner = ConfiguredLLMPlanner(handle.name)
        plan = planner.plan_steps("重启 nginx.service", [], [], [])

    rows = build_audit_log(
        plan,
        [],
        "review",
        ["命中黑名单防火墙，必须人工确认。"],
        [{"type": "operation", "value": "service_restart", "reason": "命中高危操作黑名单"}],
    )

    assert rows[0]["machine"] == "all"
    assert rows[0]["audit_result"] == "黑名单拦截"


def test_execute_plan_stops_after_current_step(monkeypatch):
    calls = []

    async def fake_node_post(entry_node, path, payload):
        calls.append(payload["operation"])
        run_state["stop_requested"] = True
        return {
            "task_id": f"task-{payload['operation']}",
            "operation": payload["operation"],
            "target_node_ids": payload["target_node_ids"],
            "created_at": 123.0,
            "results": {"node-a": {"ok": True}},
        }

    monkeypatch.setattr(brain_app, "node_post", fake_node_post)
    config_path = None
    config = {"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}
    import tempfile

    with tempfile.NamedTemporaryFile("w+") as handle:
        handle.write(json.dumps(config))
        handle.flush()
        planner = ConfiguredLLMPlanner(handle.name)
        plan = planner.plan_steps("检查所有节点健康", [])

    run_state = create_run_state({}, "run-1")
    execution = asyncio.run(execute_plan("http://node", plan, run_state))
    summary = summarize_execution(execution)

    assert calls == ["metrics_snapshot"]
    assert run_state["status"] == "stopped"
    assert len(execution["skipped_steps"]) == 2
    assert summary["stopped_by_user"] is True
    assert summary["skipped_step_count"] == 2


def test_execute_plan_passes_conversation_id_to_node_tasks(monkeypatch):
    payloads = []

    async def fake_node_post(entry_node, path, payload):
        payloads.append(payload)
        return {
            "task_id": "task-1",
            "conversation_id": payload["conversation_id"],
            "operation": payload["operation"],
            "target_node_ids": payload["target_node_ids"],
            "created_at": 123.0,
            "results": {"node-a": {"ok": True}},
        }

    monkeypatch.setattr(brain_app, "node_post", fake_node_post)
    config_path = None
    config = {"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}
    import tempfile

    with tempfile.NamedTemporaryFile("w+") as handle:
        handle.write(json.dumps(config))
        handle.flush()
        planner = ConfiguredLLMPlanner(handle.name)
        plan = planner.plan_steps("检查系统信息", [])

    execution = asyncio.run(execute_plan("http://node", plan, conversation_id="conv-1"))
    summary = summarize_execution(execution)
    log_query = build_log_query(summary)

    assert payloads[0]["conversation_id"] == "conv-1"
    assert summary["conversation_ids"] == ["conv-1"]
    assert log_query["conversation_id"] == "conv-1"


def test_log_store_filters_logs_by_conversation_id(tmp_path):
    store = LogStore(tmp_path / "logs.sqlite3")
    now = 123.0
    logs = [
        build_execution_log(
            node_id="node-a",
            task_id="task-a",
            operation="system_info",
            params={},
            result={"ok": True},
            received_at=now,
            started_at=now,
            finished_at=now + 1,
            conversation_id="conv-a",
        ),
        build_execution_log(
            node_id="node-b",
            task_id="task-b",
            operation="system_info",
            params={},
            result={"ok": True},
            received_at=now,
            started_at=now,
            finished_at=now + 1,
            conversation_id="conv-b",
        ),
    ]

    store.insert_many(logs)
    store.add_chat_message(
        conversation_id="conv-a",
        role="user",
        content="检查系统信息",
        payload={"conversation_id": "conv-a"},
        created_at=now,
    )

    queried_logs = store.query(conversation_id="conv-a")
    messages = store.chat_messages()

    assert len(queried_logs) == 1
    assert queried_logs[0]["conversation_id"] == "conv-a"
    assert messages[0]["conversation_id"] == "conv-a"
    assert messages[0]["created_at"] == now


def test_adaptive_plan_stops_on_service_not_found(monkeypatch, tmp_path):
    config_path = tmp_path / "llm.json"
    config_path.write_text(json.dumps({"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}))
    planner = ConfiguredLLMPlanner(config_path)
    plan = planner.plan_steps("检查 u24 的 docker 服务", [{"node_id": "node-a", "display_name": "u24"}])
    plan.steps = brain_app.map_plan_steps(plan, [{"node_id": "node-a", "display_name": "u24"}])
    calls = []

    async def fake_node_post(entry_node, path, payload):
        calls.append(payload["operation"])
        return {
            "task_id": f"task-{payload['operation']}",
            "operation": payload["operation"],
            "target_node_ids": payload["target_node_ids"],
            "created_at": 123.0,
            "results": {
                "node-a": {
                    "ok": False,
                    "stdout": "Unit docker.service could not be found.",
                    "stderr": "",
                }
            },
        }

    monkeypatch.setattr(brain_app, "node_post", fake_node_post)
    result = asyncio.run(
        execute_adaptive_plan(
            "http://node",
            planner,
            "检查 u24 的 docker 服务",
            plan,
            [{"node_id": "node-a", "display_name": "u24"}],
            [],
            ["service_status_shell", "journal_tail"],
            create_run_state({}, "run-1"),
            3,
            "missing-blacklist.json",
        )
    )

    assert calls == ["service_status_shell"]
    assert result["stop_reason"] == "enough_information"
    assert result["planning_round_count"] == 1


def test_adaptive_plan_reads_journal_after_failed_service_status(monkeypatch, tmp_path):
    config_path = tmp_path / "llm.json"
    config_path.write_text(json.dumps({"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}))
    planner = ConfiguredLLMPlanner(config_path)
    plan = planner.plan_steps("检查 u24 的 docker 服务", [{"node_id": "node-a", "display_name": "u24"}])
    plan.steps = brain_app.map_plan_steps(plan, [{"node_id": "node-a", "display_name": "u24"}])
    calls = []

    async def fake_node_post(entry_node, path, payload):
        calls.append(payload["operation"])
        ok = payload["operation"] == "journal_tail"
        return {
            "task_id": f"task-{payload['operation']}",
            "operation": payload["operation"],
            "target_node_ids": payload["target_node_ids"],
            "created_at": 123.0,
            "results": {
                "node-a": {
                    "ok": ok,
                    "stdout": "Active: failed" if not ok else "docker failed to start",
                    "stderr": "",
                }
            },
        }

    monkeypatch.setattr(brain_app, "node_post", fake_node_post)
    result = asyncio.run(
        execute_adaptive_plan(
            "http://node",
            planner,
            "检查 u24 的 docker 服务",
            plan,
            [{"node_id": "node-a", "display_name": "u24"}],
            [],
            ["service_status_shell", "journal_tail"],
            create_run_state({}, "run-1"),
            3,
            "missing-blacklist.json",
        )
    )

    assert calls == ["service_status_shell", "journal_tail"]
    assert result["planning_round_count"] == 2


def test_adaptive_plan_does_not_repeat_active_service_status(monkeypatch, tmp_path):
    config_path = tmp_path / "llm.json"
    config_path.write_text(json.dumps({"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}))
    planner = ConfiguredLLMPlanner(config_path)
    plan = planner.plan_steps("检查 u24 的 docker 服务", [{"node_id": "node-a", "display_name": "u24"}])
    plan.steps = brain_app.map_plan_steps(plan, [{"node_id": "node-a", "display_name": "u24"}])
    calls = []

    async def fake_node_post(entry_node, path, payload):
        calls.append(payload["operation"])
        return {
            "task_id": f"task-{payload['operation']}",
            "operation": payload["operation"],
            "target_node_ids": payload["target_node_ids"],
            "created_at": 123.0,
            "results": {
                "node-a": {
                    "ok": True,
                    "returncode": 0,
                    "duration_ms": 12.56,
                    "stdout": "Active: active (running) since Sun 2026-05-10 11:23:47 CST",
                    "stderr": "",
                }
            },
        }

    monkeypatch.setattr(brain_app, "node_post", fake_node_post)
    result = asyncio.run(
        execute_adaptive_plan(
            "http://node",
            planner,
            "检查 u24 的 docker 服务",
            plan,
            [{"node_id": "node-a", "display_name": "u24"}],
            [],
            ["service_status_shell", "journal_tail"],
            create_run_state({}, "run-1"),
            3,
            "missing-blacklist.json",
        )
    )

    assert calls == ["service_status_shell"]
    assert result["planning_round_count"] == 1
    assert result["execution_summary"]["command_evidence"][0]["service_state"] == "active/running"


def test_adaptive_plan_respects_max_rounds(monkeypatch, tmp_path):
    config_path = tmp_path / "llm.json"
    config_path.write_text(json.dumps({"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}))
    planner = ConfiguredLLMPlanner(config_path)
    plan = planner.plan_steps("检查 u24 的 docker 服务", [{"node_id": "node-a", "display_name": "u24"}])
    plan.steps = brain_app.map_plan_steps(plan, [{"node_id": "node-a", "display_name": "u24"}])

    async def fake_node_post(entry_node, path, payload):
        return {
            "task_id": f"task-{payload['operation']}",
            "operation": payload["operation"],
            "target_node_ids": payload["target_node_ids"],
            "created_at": 123.0,
            "results": {"node-a": {"ok": False, "stdout": "Active: failed", "stderr": ""}},
        }

    monkeypatch.setattr(brain_app, "node_post", fake_node_post)
    result = asyncio.run(
        execute_adaptive_plan(
            "http://node",
            planner,
            "检查 u24 的 docker 服务",
            plan,
            [{"node_id": "node-a", "display_name": "u24"}],
            [],
            ["service_status_shell", "journal_tail"],
            create_run_state({}, "run-1"),
            1,
            "missing-blacklist.json",
        )
    )

    assert result["planning_round_count"] == 1
    assert result["stop_reason"] == "max_rounds_reached"
