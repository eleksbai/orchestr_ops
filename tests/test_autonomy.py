from __future__ import annotations

import asyncio
import json

from fastapi.testclient import TestClient

from orchestr_ops.brain.blacklist import DEFAULT_BLACKLIST_CONFIG, find_blacklist_matches
from orchestr_ops.brain import app as brain_app
from orchestr_ops.brain import log_store as brain_log_store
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
from orchestr_ops.node import state as node_state_module
from orchestr_ops.node.app import create_node_app
from orchestr_ops.node.logs import build_execution_log
from orchestr_ops.operations import DEFAULT_COMMANDS_CONFIG, execute_operation, render_argv
from orchestr_ops.security import BrainSecurity, write_default_security_config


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


def test_log_store_keeps_favorite_nodes_and_hides_stale_non_favorites(tmp_path, monkeypatch):
    monkeypatch.setattr(brain_log_store.time, "time", lambda: 1000.0)
    store = LogStore(tmp_path / "nodes.sqlite3")

    store.upsert_nodes(
        [
            {
                "node_id": "node-favorite-offline",
                "display_name": "Pinned",
                "address": "http://pinned",
                "public_enabled": True,
                "relay_id": "relay-a",
                "online": False,
                "last_seen": 100.0,
            },
            {
                "node_id": "node-favorite-online",
                "display_name": "Pinned Active",
                "address": "http://active",
                "public_enabled": True,
                "relay_id": "relay-a",
                "online": True,
                "last_seen": 800.0,
            },
            {
                "node_id": "node-recent",
                "display_name": "Recent",
                "address": "http://recent",
                "public_enabled": True,
                "relay_id": "relay-a",
                "online": True,
                "last_seen": 800.0,
            },
            {
                "node_id": "node-stale",
                "display_name": "Stale",
                "address": "http://stale",
                "public_enabled": True,
                "relay_id": "relay-a",
                "online": False,
                "last_seen": 100.0,
            },
        ]
    )
    store.update_node_settings("node-favorite-offline", favorite=True)
    store.update_node_settings("node-favorite-online", favorite=True)

    nodes = store.list_nodes()
    assert [node["node_id"] for node in nodes] == ["node-favorite-online", "node-favorite-offline", "node-recent"]

    store.upsert_nodes(
        [
            {
                "node_id": "node-favorite-online",
                "display_name": "Pinned Active",
                "address": "http://active-2",
                "public_enabled": True,
                "relay_id": "relay-b",
                "online": False,
                "last_seen": 900.0,
            }
        ]
    )

    updated = store.get_node("node-favorite-online")
    assert updated["favorite"] is True
    assert updated["online"] is True
    ids = [node["node_id"] for node in store.list_nodes()]
    assert "node-stale" not in ids
    assert ids.index("node-favorite-online") < ids.index("node-recent")


def test_log_store_computes_online_from_last_seen(tmp_path, monkeypatch):
    monkeypatch.setattr(brain_log_store.time, "time", lambda: 1000.0)
    store = LogStore(tmp_path / "nodes.sqlite3")

    store.upsert_nodes(
        [
            {
                "node_id": "node-stale",
                "display_name": "Stale Favorite",
                "address": "http://stale",
                "public_enabled": True,
                "relay_id": "relay-a",
                "online": True,
                "last_seen": 100.0,
            },
            {
                "node_id": "node-fresh",
                "display_name": "Fresh",
                "address": "http://fresh",
                "public_enabled": True,
                "relay_id": "relay-a",
                "online": False,
                "last_seen": 980.0,
            },
        ]
    )
    store.update_node_settings("node-stale", favorite=True)

    stale = store.get_node("node-stale")
    fresh = store.get_node("node-fresh")

    assert stale["online"] is False
    assert fresh["online"] is True
    assert [node["node_id"] for node in store.list_nodes()] == ["node-stale", "node-fresh"]


def test_nodes_patch_updates_favorite_and_respects_visibility_order(tmp_path, monkeypatch):
    async def fake_sync_nodes(entry_node, store):
        return {"self": "relay-a", "members": store.list_nodes()}

    monkeypatch.setattr(brain_app, "sync_nodes", fake_sync_nodes)
    config_path = tmp_path / "llm.json"
    config_path.write_text(json.dumps({"default_provider": "mock", "providers": {"mock": {"platform": "mock"}}}))
    kb_root = tmp_path / "kb"
    app = brain_app.create_brain_app(
        entry_node="http://example.invalid",
        db_path=tmp_path / "brain.sqlite3",
        llm_config_path=config_path,
        kb_root=kb_root,
    )
    client = TestClient(app)

    monkeypatch.setattr(brain_log_store.time, "time", lambda: 1000.0)
    app.state.log_store.upsert_nodes(
        [
            {
                "node_id": "node-recent",
                "display_name": "Recent",
                "address": "http://recent",
                "public_enabled": True,
                "relay_id": "relay-a",
                "online": True,
                "last_seen": 980.0,
            },
            {
                "node_id": "node-stale",
                "display_name": "Old",
                "address": "http://old",
                "public_enabled": True,
                "relay_id": "relay-a",
                "online": False,
                "last_seen": 100.0,
            },
        ]
    )

    initial = client.get("/api/nodes")
    assert initial.status_code == 200
    assert [node["node_id"] for node in initial.json()["members"]] == ["node-recent"]

    patched = client.patch("/api/nodes/node-stale", json={"display_name": "Pinned", "favorite": True})
    assert patched.status_code == 200
    assert patched.json()["node"]["display_name"] == "Pinned"
    assert patched.json()["node"]["favorite"] is True

    after_patch = client.get("/api/nodes")
    assert after_patch.status_code == 200
    assert [node["node_id"] for node in after_patch.json()["members"]] == ["node-stale", "node-recent"]
    assert after_patch.json()["members"][0]["favorite"] is True

    app.state.log_store.upsert_nodes(
        [
            {
                "node_id": "node-stale",
                "display_name": "Pinned heartbeat",
                "address": "http://old-2",
                "public_enabled": True,
                "relay_id": "relay-b",
                "online": False,
                "last_seen": 1100.0,
            }
        ]
    )

    after_heartbeat = client.get("/api/nodes")
    assert after_heartbeat.status_code == 200
    assert after_heartbeat.json()["members"][0]["favorite"] is True
    assert after_heartbeat.json()["members"][0]["display_name"] == "Pinned"


def test_node_peers_refreshes_heartbeat_timestamp(monkeypatch):
    monkeypatch.setattr(node_state_module.time, "time", lambda: 1000.0)
    app = create_node_app("node-a", "http://127.0.0.1:9001")
    client = TestClient(app)

    first = client.get("/node/peers")
    assert first.status_code == 200
    assert app.state.node_state.members["node-a"]["last_seen"] == 1000.0

    monkeypatch.setattr(node_state_module.time, "time", lambda: 1010.0)
    second = client.get("/node/peers")
    assert second.status_code == 200
    assert app.state.node_state.members["node-a"]["last_seen"] == 1010.0


def write_enabled_security_config(tmp_path):
    config_path = write_default_security_config(
        tmp_path / "security.json",
        private_key_path=tmp_path / "brain_private.pem",
        public_key_path=tmp_path / "brain_public.pem",
    )
    config = json.loads(config_path.read_text())
    config["enabled"] = True
    config_path.write_text(json.dumps(config))
    return config_path


def test_secure_node_get_encrypts_response_body(tmp_path):
    config_path = write_enabled_security_config(tmp_path)
    app = create_node_app("node-a", "http://127.0.0.1:9001", security_config_path=config_path)
    client = TestClient(app)
    brain_security = BrainSecurity(config_path)

    handshake = brain_security.create_handshake("test-node")
    response = client.post("/node/security/handshake", json=handshake)
    assert response.status_code == 200
    session_id = brain_security.accept_handshake("test-node", response.json())

    peers = client.get("/node/peers", headers={"X-Orchestr-Session": session_id})
    assert peers.status_code == 200
    encrypted = peers.json()
    assert "ciphertext" in encrypted
    assert "members" not in encrypted
    decrypted = brain_security.decrypt(brain_security.active_sessions["test-node"], encrypted, session_id)
    assert decrypted["self"] == "node-a"
    assert decrypted["members"][0]["node_id"] == "node-a"


def test_secure_node_tasks_decrypts_request_and_encrypts_response(tmp_path):
    config_path = write_enabled_security_config(tmp_path)
    app = create_node_app("node-a", "http://127.0.0.1:9001", security_config_path=config_path)
    client = TestClient(app)
    brain_security = BrainSecurity(config_path)

    handshake = brain_security.create_handshake("test-node")
    session_response = client.post("/node/security/handshake", json=handshake)
    session_id = brain_security.accept_handshake("test-node", session_response.json())
    payload = brain_security.sign_task(
        {"conversation_id": "conv-1", "operation": "health_check", "target_node_ids": ["node-a"], "params": {}}
    )

    plain = client.post("/node/tasks", json=payload)
    assert plain.status_code == 401

    encrypted_payload = brain_security.encrypt(brain_security.active_sessions["test-node"], payload, session_id)
    encrypted_response = client.post("/node/tasks", json=encrypted_payload)
    assert encrypted_response.status_code == 200
    decoded = brain_security.decrypt(brain_security.active_sessions["test-node"], encrypted_response.json(), session_id)
    assert decoded["results"]["node-a"]["ok"] is True
    assert decoded["results"]["node-a"]["status"] == "healthy"


def test_secure_task_signature_rejects_tampered_params(tmp_path):
    config_path = write_enabled_security_config(tmp_path)
    app = create_node_app("node-a", "http://127.0.0.1:9001", security_config_path=config_path)
    client = TestClient(app)
    brain_security = BrainSecurity(config_path)

    handshake = brain_security.create_handshake("test-node")
    session_response = client.post("/node/security/handshake", json=handshake)
    session_id = brain_security.accept_handshake("test-node", session_response.json())
    payload = brain_security.sign_task(
        {
            "conversation_id": "conv-1",
            "operation": "health_check",
            "target_node_ids": ["node-a"],
            "params": {"path": "/"},
        }
    )
    payload["params"] = {"path": "/tmp"}
    encrypted_payload = brain_security.encrypt(brain_security.active_sessions["test-node"], payload, session_id)

    response = client.post("/node/tasks", json=encrypted_payload)
    assert response.status_code == 401
    assert "invalid task signature" in response.json()["detail"]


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
