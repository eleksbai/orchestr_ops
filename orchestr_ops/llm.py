from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


ALLOWED_PLAN_OPERATIONS = {
    "health_check",
    "system_info",
    "metrics_snapshot",
    "disk_usage",
    "memory_usage",
    "uptime_info",
    "service_status",
    "log_tail_mock",
    "process_list",
    "service_status_shell",
    "journal_tail",
    "service_reload",
    "service_restart",
}


DEFAULT_LLM_CONFIG: dict[str, Any] = {
    "default_provider": "qwen",
    "providers": {
        "qwen": {
            "platform": "qwen",
            "model": "qwen-plus",
            "api_key": "",
            "temperature": 0,
        },
        "deepseek": {
            "platform": "deepseek",
            "model": "deepseek-chat",
            "api_key": "",
            "temperature": 0,
        },
        "mock": {
            "platform": "mock",
        },
    },
}


@dataclass
class IntentResult:
    operation: str
    target: str
    target_names: list[str]
    target_node_ids: list[str]
    explanation: str
    provider: str
    model: str


@dataclass
class PlanStep:
    operation: str
    target_names: list[str] = field(default_factory=lambda: ["all"])
    params: dict[str, Any] = field(default_factory=dict)
    reason: str = ""


@dataclass
class PlanResult:
    steps: list[PlanStep]
    explanation: str
    target_names: list[str]
    provider: str
    model: str


@dataclass
class AuditResult:
    status: str
    risk_level: str
    reasons: list[str]
    provider: str
    model: str


@dataclass
class ReplanResult:
    decision: str
    steps: list[PlanStep]
    explanation: str
    final_answer_hint: str
    provider: str
    model: str


class MockLLMProvider:
    provider = "mock"
    model = "mock"

    def plan(self, prompt: str, available_nodes: list[dict[str, Any]] | None = None) -> IntentResult:
        operation, explanation = infer_operation(prompt)
        target_names = match_target_names(prompt, available_nodes or [])
        target = ", ".join(target_names)
        return IntentResult(operation, target, target_names, [], explanation, self.provider, self.model)

    def plan_steps(
        self,
        prompt: str,
        available_nodes: list[dict[str, Any]] | None = None,
        knowledge_refs: list[dict[str, Any]] | None = None,
        available_operations: list[str] | None = None,
    ) -> PlanResult:
        steps, explanation = infer_plan_steps(prompt)
        target_names = match_target_names(prompt, available_nodes or [])
        for step in steps:
            step.target_names = target_names
        return PlanResult(steps, explanation, target_names, self.provider, self.model)

    def audit(self, prompt: str, plan: PlanResult) -> AuditResult:
        risky = any(step.operation in {"service_reload", "service_restart"} for step in plan.steps)
        if risky:
            return AuditResult("review", "high", ["变更类服务操作需要人工确认。"], self.provider, self.model)
        return AuditResult("allow", "low", ["只读诊断操作，可自动执行。"], self.provider, self.model)

    def replan(
        self,
        prompt: str,
        available_nodes: list[dict[str, Any]],
        knowledge_refs: list[dict[str, Any]],
        available_operations: list[str],
        rounds: list[dict[str, Any]],
        execution_summary: dict[str, Any],
    ) -> ReplanResult:
        evidence = execution_summary.get("command_evidence") or []
        operations = set(execution_summary.get("operations") or [])
        service_evidence = [item for item in evidence if item.get("operation") == "service_status_shell"]
        if "service_status_shell" in operations and service_evidence:
            service_text = " ".join(
                str(item.get("stdout_excerpt") or "") + " " + str(item.get("stderr_excerpt") or "")
                for item in service_evidence
            ).lower()
            states = {str(item.get("service_state") or "unknown") for item in service_evidence}
            if "not_found" in states or any(token in service_text for token in ["not found", "could not be found", "not-found"]):
                return ReplanResult(
                    "final",
                    [],
                    "服务不存在或服务名无法被 systemd 识别，已有信息足够形成结论。",
                    "服务状态命令提示服务不存在，应优先确认服务名或安装状态。",
                    self.provider,
                    self.model,
                )
            if "journal_tail" not in operations and (
                "failed" in states
                or "inactive" in states
                or any(token in service_text for token in ["active: failed", "active: inactive", "error"])
            ):
                service = first_service_param(rounds) or extract_service_name(prompt)
                return ReplanResult(
                    "continue",
                    [PlanStep("journal_tail", params={"service": service, "lines": 80}, reason="服务状态异常，继续读取最近日志。")],
                    "服务状态存在异常，需要采集日志定位原因。",
                    "",
                    self.provider,
                    self.model,
                )
            if "active/running" in states:
                return ReplanResult("final", [], "服务处于 active/running，已有信息足够回答用户问题。", "服务状态正常。", self.provider, self.model)
        return ReplanResult("final", [], "已有信息足够回答用户问题。", "", self.provider, self.model)

    def analyze_execution(
        self, prompt: str, plan: PlanResult, execution_summary: dict[str, Any], knowledge_refs: list[dict[str, Any]]
    ) -> str:
        failed = int(execution_summary.get("failed_node_steps") or 0)
        total = int(execution_summary.get("total_node_steps") or 0)
        skipped = int(execution_summary.get("skipped_step_count") or 0)
        evidence = execution_summary.get("command_evidence") or []
        evidence_summary = summarize_command_evidence(evidence)
        if execution_summary.get("stopped_by_user"):
            return f"已停止后续操作：停止前完成 {total} 个节点步骤，失败 {failed} 个，跳过 {skipped} 个后续步骤。{evidence_summary}"
        if failed:
            return f"已完成执行分析：共 {total} 个节点步骤，失败 {failed} 个。{evidence_summary}"
        return f"已完成执行分析：共 {total} 个节点步骤执行成功。{evidence_summary or '未发现明显异常。'}"


class ConfiguredLLMPlanner:
    def __init__(self, config_path: str | Path = "config/llm.json") -> None:
        self.config_path = Path(config_path)

    def plan(self, prompt: str, available_nodes: list[dict[str, Any]] | None = None) -> IntentResult:
        config = load_llm_config(self.config_path)
        provider_name = str(config.get("default_provider") or "")
        providers = config.get("providers") or {}
        provider_config = providers.get(provider_name)
        if not provider_name or not provider_config:
            raise ValueError(f"LLM provider '{provider_name}' is not configured")

        platform = str(provider_config.get("platform") or provider_config.get("type") or provider_name)
        if platform == "mock":
            return MockLLMProvider().plan(prompt, available_nodes)

        model_name = str(provider_config.get("model") or "")
        if not model_name:
            raise ValueError(f"LLM provider '{provider_name}' is missing model")
        ensure_provider_api_key(provider_name, platform, provider_config)

        content = invoke_langchain_model(platform, model_name, provider_config, prompt, available_nodes or [])
        planned = parse_plan_content(content)
        operation = normalize_operation(planned.get("operation"), prompt)
        explanation = str(planned.get("explanation") or infer_operation(prompt)[1])
        target_names = normalize_target_names(planned.get("target_names"), planned.get("target_node_ids"))
        if not target_names:
            target_names = ["all"]
        target = ", ".join(target_names)
        return IntentResult(operation, target, target_names, [], explanation, provider_name, model_name)

    def plan_steps(
        self,
        prompt: str,
        available_nodes: list[dict[str, Any]] | None = None,
        knowledge_refs: list[dict[str, Any]] | None = None,
        available_operations: list[str] | None = None,
    ) -> PlanResult:
        config = load_llm_config(self.config_path)
        provider_name = str(config.get("default_provider") or "")
        providers = config.get("providers") or {}
        provider_config = providers.get(provider_name)
        if not provider_name or not provider_config:
            raise ValueError(f"LLM provider '{provider_name}' is not configured")

        platform = str(provider_config.get("platform") or provider_config.get("type") or provider_name)
        if platform == "mock":
            return MockLLMProvider().plan_steps(prompt, available_nodes, knowledge_refs, available_operations)

        model_name = str(provider_config.get("model") or "")
        if not model_name:
            raise ValueError(f"LLM provider '{provider_name}' is missing model")
        ensure_provider_api_key(provider_name, platform, provider_config)
        content = invoke_langchain_plan_model(
            platform,
            model_name,
            provider_config,
            prompt,
            available_nodes or [],
            knowledge_refs or [],
            available_operations or sorted(ALLOWED_PLAN_OPERATIONS),
        )
        parsed = parse_plan_content(content)
        return normalize_plan_result(parsed, prompt, provider_name, model_name, available_operations or [])

    def audit(self, prompt: str, plan: PlanResult) -> AuditResult:
        config = load_llm_config(self.config_path)
        provider_name = str(config.get("default_provider") or "")
        provider_config = (config.get("providers") or {}).get(provider_name)
        if not provider_name or not provider_config:
            raise ValueError(f"LLM provider '{provider_name}' is not configured")
        platform = str(provider_config.get("platform") or provider_config.get("type") or provider_name)
        if platform == "mock":
            return MockLLMProvider().audit(prompt, plan)
        model_name = str(provider_config.get("model") or "")
        ensure_provider_api_key(provider_name, platform, provider_config)
        content = invoke_langchain_audit_model(platform, model_name, provider_config, prompt, plan)
        parsed = parse_plan_content(content)
        status = str(parsed.get("status") or "review")
        if status not in {"allow", "review"}:
            status = "review"
        risk_level = str(parsed.get("risk_level") or "medium")
        reasons_raw = parsed.get("reasons") or parsed.get("reason") or []
        if isinstance(reasons_raw, str):
            reasons = [reasons_raw]
        elif isinstance(reasons_raw, list):
            reasons = [str(item) for item in reasons_raw if str(item)]
        else:
            reasons = ["大模型审计没有返回明确原因。"]
        return AuditResult(status, risk_level, reasons or ["未给出原因。"], provider_name, model_name)

    def analyze_execution(
        self, prompt: str, plan: PlanResult, execution_summary: dict[str, Any], knowledge_refs: list[dict[str, Any]]
    ) -> str:
        config = load_llm_config(self.config_path)
        provider_name = str(config.get("default_provider") or "")
        provider_config = (config.get("providers") or {}).get(provider_name)
        if not provider_name or not provider_config:
            raise ValueError(f"LLM provider '{provider_name}' is not configured")
        platform = str(provider_config.get("platform") or provider_config.get("type") or provider_name)
        if platform == "mock":
            return MockLLMProvider().analyze_execution(prompt, plan, execution_summary, knowledge_refs)
        model_name = str(provider_config.get("model") or "")
        ensure_provider_api_key(provider_name, platform, provider_config)
        return invoke_langchain_analysis_model(
            platform, model_name, provider_config, prompt, plan, execution_summary, knowledge_refs
        )

    def replan(
        self,
        prompt: str,
        available_nodes: list[dict[str, Any]],
        knowledge_refs: list[dict[str, Any]],
        available_operations: list[str],
        rounds: list[dict[str, Any]],
        execution_summary: dict[str, Any],
    ) -> ReplanResult:
        config = load_llm_config(self.config_path)
        provider_name = str(config.get("default_provider") or "")
        provider_config = (config.get("providers") or {}).get(provider_name)
        if not provider_name or not provider_config:
            raise ValueError(f"LLM provider '{provider_name}' is not configured")
        platform = str(provider_config.get("platform") or provider_config.get("type") or provider_name)
        if platform == "mock":
            return MockLLMProvider().replan(
                prompt, available_nodes, knowledge_refs, available_operations, rounds, execution_summary
            )
        model_name = str(provider_config.get("model") or "")
        ensure_provider_api_key(provider_name, platform, provider_config)
        content = invoke_langchain_replan_model(
            platform,
            model_name,
            provider_config,
            prompt,
            available_nodes,
            knowledge_refs,
            available_operations,
            rounds,
            execution_summary,
        )
        parsed = parse_plan_content(content)
        return normalize_replan_result(parsed, prompt, provider_name, model_name, available_operations)


def write_default_llm_config(path: str | Path, *, force: bool = False) -> Path:
    config_path = Path(path)
    if config_path.exists() and not force:
        raise FileExistsError(f"LLM config already exists: {config_path}")
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(DEFAULT_LLM_CONFIG, ensure_ascii=False, indent=2) + "\n")
    return config_path


def load_llm_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ValueError(f"LLM config file not found: {path}")
    return json.loads(path.read_text())


def invoke_langchain_model(
    platform: str, model_name: str, provider_config: dict[str, Any], prompt: str, available_nodes: list[dict[str, Any]]
) -> str:
    node_context = [
        {
            "node_id": node.get("node_id") if isinstance(node, dict) else str(node),
            "display_name": (node.get("display_name") or node.get("node_id")) if isinstance(node, dict) else str(node),
        }
        for node in available_nodes
    ]
    messages = [
        (
            "system",
            "你是智能运维规划器。只输出 JSON，不要输出 Markdown。"
            "JSON 字段必须包含 operation、target_names、explanation。"
            f"operation 只能是 {sorted(ALLOWED_PLAN_OPERATIONS)} 之一。"
            "target_names 必须是数组，应该使用用户语义匹配到的 display_name；"
            "如果没有明确节点，使用 [\"all\"]。",
        ),
        (
            "human",
            json.dumps({"user_prompt": prompt, "available_nodes": node_context}, ensure_ascii=False),
        ),
    ]
    temperature = float(provider_config.get("temperature", 0))
    if platform == "qwen":
        from langchain_community.chat_models.tongyi import ChatTongyi

        llm = ChatTongyi(model=model_name, temperature=temperature)
    elif platform == "deepseek":
        from langchain_deepseek import ChatDeepSeek

        llm = ChatDeepSeek(model=model_name, temperature=temperature)
    else:
        raise ValueError(f"unsupported LLM platform: {platform}")

    response = llm.invoke(messages)
    return str(getattr(response, "content", response))


def invoke_langchain_plan_model(
    platform: str,
    model_name: str,
    provider_config: dict[str, Any],
    prompt: str,
    available_nodes: list[dict[str, Any]],
    knowledge_refs: list[dict[str, Any]],
    available_operations: list[str],
) -> str:
    node_context = [
        {
            "node_id": node.get("node_id") if isinstance(node, dict) else str(node),
            "display_name": (node.get("display_name") or node.get("node_id")) if isinstance(node, dict) else str(node),
        }
        for node in available_nodes
    ]
    messages = [
        (
            "system",
            "你是自主运维规划器。只输出 JSON，不要输出 Markdown。"
            "输出字段: explanation, steps。steps 是数组，每项包含 operation,target_names,params,reason。"
            f"operation 只能来自 {available_operations}。"
            "target_names 使用节点 display_name 做语义匹配；没有明确节点时使用 [\"all\"]。"
            "对模糊健康检查要主动规划 metrics_snapshot、service_status_shell，必要时加 system_info。"
            "真实服务诊断必须直接使用 service_status_shell，不要使用 service_status。"
            "不要提前读取 journal_tail；只有服务存在且状态异常时，下一轮再读取日志。"
            "优先参考 knowledge_refs，再结合可用工具规划。",
        ),
        (
            "human",
            json.dumps(
                {
                    "user_prompt": prompt,
                    "available_nodes": node_context,
                    "knowledge_refs": knowledge_refs,
                    "available_operations": available_operations,
                },
                ensure_ascii=False,
            ),
        ),
    ]
    llm = build_chat_model(platform, model_name, provider_config)
    response = llm.invoke(messages)
    return str(getattr(response, "content", response))


def invoke_langchain_replan_model(
    platform: str,
    model_name: str,
    provider_config: dict[str, Any],
    prompt: str,
    available_nodes: list[dict[str, Any]],
    knowledge_refs: list[dict[str, Any]],
    available_operations: list[str],
    rounds: list[dict[str, Any]],
    execution_summary: dict[str, Any],
) -> str:
    node_context = [
        {
            "node_id": node.get("node_id") if isinstance(node, dict) else str(node),
            "display_name": (node.get("display_name") or node.get("node_id")) if isinstance(node, dict) else str(node),
        }
        for node in available_nodes
    ]
    messages = [
        (
            "system",
            "你是渐进式运维诊断规划器。只输出 JSON，不要输出 Markdown。"
            "输出字段: decision, explanation, steps, final_answer_hint。"
            "decision 只能是 continue 或 final。"
            "如果已有信息足够回答，decision=final 且 steps=[]。"
            "如果信息不足，steps 只包含为解决问题必须采集的信息，数量不设固定上限。"
            f"operation 只能来自 {available_operations}。"
            "真实服务诊断使用 service_status_shell；不要使用 service_status。"
            "如果 service_status_shell 表明服务不存在，不要读取 journal_tail，应 final 并说明服务名/安装状态需要确认。"
            "如果服务存在但 failed/inactive/error，再规划 journal_tail。"
            "根据 execution_summary.command_evidence 中的 params、argv、returncode、stdout_excerpt、stderr_excerpt、duration_ms 判断。"
        ),
        (
            "human",
            json.dumps(
                {
                    "user_prompt": prompt,
                    "available_nodes": node_context,
                    "knowledge_refs": knowledge_refs,
                    "available_operations": available_operations,
                    "rounds": rounds,
                    "execution_summary": execution_summary,
                },
                ensure_ascii=False,
            ),
        ),
    ]
    llm = build_chat_model(platform, model_name, provider_config)
    response = llm.invoke(messages)
    return str(getattr(response, "content", response))


def invoke_langchain_audit_model(
    platform: str, model_name: str, provider_config: dict[str, Any], prompt: str, plan: PlanResult
) -> str:
    messages = [
        (
            "system",
            "你是运维安全审计器。只输出 JSON，不要输出 Markdown。"
            "输出字段: status, risk_level, reasons。"
            "status 只能是 allow 或 review。"
            "低风险只读诊断可以 allow；涉及服务重载/重启、写入、删除、权限、网络策略、数据变更应 review。",
        ),
        (
            "human",
            json.dumps({"user_prompt": prompt, "plan": plan_to_dict(plan)}, ensure_ascii=False),
        ),
    ]
    llm = build_chat_model(platform, model_name, provider_config)
    response = llm.invoke(messages)
    return str(getattr(response, "content", response))


def invoke_langchain_analysis_model(
    platform: str,
    model_name: str,
    provider_config: dict[str, Any],
    prompt: str,
    plan: PlanResult,
    execution_summary: dict[str, Any],
    knowledge_refs: list[dict[str, Any]],
) -> str:
    messages = [
        (
            "system",
            "你是运维执行结果分析师。请用简洁中文回答，不要输出 Markdown 表格。"
            "你只能基于 execution_summary 和 knowledge_refs 做聚合分析。"
            "不要复述原始 JSON；原始节点输出由日志模块查看。"
            "如果 stopped_by_user 为 true，要明确说明已停止后续操作、已完成什么、跳过什么。"
            "根据 execution_summary.command_evidence 中的命令输入参数、argv、returncode、stdout/stderr 摘要和耗时进行分析。"
            "回答包含总体结论、异常或风险、关键证据、下一步建议。",
        ),
        (
            "human",
            json.dumps(
                {
                    "user_prompt": prompt,
                    "plan": plan_to_dict(plan),
                    "execution_summary": execution_summary,
                    "knowledge_refs": knowledge_refs,
                },
                ensure_ascii=False,
            ),
        ),
    ]
    llm = build_chat_model(platform, model_name, provider_config)
    response = llm.invoke(messages)
    return str(getattr(response, "content", response)).strip()


def build_chat_model(platform: str, model_name: str, provider_config: dict[str, Any]) -> Any:
    temperature = float(provider_config.get("temperature", 0))
    if platform == "qwen":
        from langchain_community.chat_models.tongyi import ChatTongyi

        return ChatTongyi(model=model_name, temperature=temperature)
    if platform == "deepseek":
        from langchain_deepseek import ChatDeepSeek

        return ChatDeepSeek(model=model_name, temperature=temperature)
    raise ValueError(f"unsupported LLM platform: {platform}")


def ensure_provider_api_key(provider_name: str, platform: str, provider_config: dict[str, Any]) -> None:
    api_key = str(provider_config.get("api_key") or "")
    api_key_env = str(provider_config.get("api_key_env") or "")
    if not api_key and looks_like_api_key(api_key_env):
        api_key = api_key_env
        api_key_env = ""

    default_env = default_api_key_env(platform)
    if api_key:
        os.environ[default_env] = api_key
        return
    if api_key_env:
        value = os.getenv(api_key_env)
        if not value:
            raise ValueError(f"environment variable {api_key_env} is required for provider '{provider_name}'")
        os.environ[default_env] = value
        return
    if not os.getenv(default_env):
        raise ValueError(
            f"provider '{provider_name}' requires api_key in config or environment variable {default_env}"
        )


def default_api_key_env(platform: str) -> str:
    if platform == "qwen":
        return "DASHSCOPE_API_KEY"
    if platform == "deepseek":
        return "DEEPSEEK_API_KEY"
    raise ValueError(f"unsupported LLM platform: {platform}")


def looks_like_api_key(value: str) -> bool:
    return value.startswith(("sk-", "sk_")) or len(value) >= 24


def parse_plan_content(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:].strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"LLM returned invalid JSON: {content}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("LLM plan must be a JSON object")
    return parsed


def normalize_operation(operation: Any, prompt: str, allowed_operations: set[str] | None = None) -> str:
    value = str(operation or "")
    if value in (allowed_operations or ALLOWED_PLAN_OPERATIONS):
        return value
    return infer_operation(prompt)[0]


def normalize_target_names(target_names: Any, legacy_target_node_ids: Any = None) -> list[str]:
    targets = target_names if target_names is not None else legacy_target_node_ids
    if isinstance(targets, str):
        return [targets]
    elif isinstance(targets, list):
        return [str(item) for item in targets if str(item)]
    return []


def normalize_plan_result(
    parsed: dict[str, Any], prompt: str, provider: str, model: str, available_operations: list[str] | None = None
) -> PlanResult:
    allowed_operations = set(available_operations or []) | ALLOWED_PLAN_OPERATIONS
    raw_steps = parsed.get("steps")
    steps: list[PlanStep] = []
    if isinstance(raw_steps, list):
        for raw in raw_steps:
            if not isinstance(raw, dict):
                continue
            operation = normalize_operation(raw.get("operation"), prompt, allowed_operations)
            steps.append(
                PlanStep(
                    operation=operation,
                    target_names=normalize_target_names(raw.get("target_names"), raw.get("target_node_ids"))
                    or ["all"],
                    params=raw.get("params") if isinstance(raw.get("params"), dict) else {},
                    reason=str(raw.get("reason") or ""),
                )
            )
    if not steps:
        steps, default_explanation = infer_plan_steps(prompt)
        explanation = str(parsed.get("explanation") or default_explanation)
    else:
        explanation = str(parsed.get("explanation") or "已生成多步运维计划。")
    target_names: list[str] = []
    for step in steps:
        for name in step.target_names:
            if name not in target_names:
                target_names.append(name)
    return PlanResult(steps, explanation, target_names or ["all"], provider, model)


def normalize_replan_result(
    parsed: dict[str, Any], prompt: str, provider: str, model: str, available_operations: list[str] | None = None
) -> ReplanResult:
    decision = str(parsed.get("decision") or "final")
    if decision not in {"continue", "final"}:
        decision = "final"
    plan = normalize_plan_result(parsed, prompt, provider, model, available_operations)
    steps = plan.steps if decision == "continue" else []
    return ReplanResult(
        decision=decision,
        steps=steps,
        explanation=str(parsed.get("explanation") or plan.explanation),
        final_answer_hint=str(parsed.get("final_answer_hint") or ""),
        provider=provider,
        model=model,
    )


def plan_to_dict(plan: PlanResult) -> dict[str, Any]:
    return {
        "steps": [
            {
                "operation": step.operation,
                "target_names": step.target_names,
                "params": step.params,
                "reason": step.reason,
            }
            for step in plan.steps
        ],
        "explanation": plan.explanation,
        "target_names": plan.target_names,
        "provider": plan.provider,
        "model": plan.model,
    }


def match_target_names(prompt: str, available_nodes: list[dict[str, Any]]) -> list[str]:
    for node in available_nodes:
        display_name = str(node.get("display_name") or "") if isinstance(node, dict) else ""
        if display_name and display_name in prompt:
            return [display_name]
    for node in available_nodes:
        node_id = str(node.get("node_id") or "") if isinstance(node, dict) else str(node)
        if node_id and node_id in prompt:
            return [node_id]
    return ["all"]


def infer_operation(prompt: str) -> tuple[str, str]:
    text = prompt.lower()
    if any(word in text for word in ["日志", "log"]):
        return "journal_tail", "匹配到日志查看意图，建议读取服务日志尾部。"
    if any(word in text for word in ["系统", "system", "机器", "主机"]):
        return "system_info", "匹配到系统信息意图，建议收集节点基础信息。"
    if any(word in text for word in ["服务", "service"]):
        return "service_status_shell", "匹配到服务状态意图，建议使用 systemctl 检查服务真实状态。"
    return "health_check", "默认按健康检查处理该运维意图。"


def infer_plan_steps(prompt: str) -> tuple[list[PlanStep], str]:
    text = prompt.lower()
    if any(word in text for word in ["重启", "restart"]):
        service = extract_service_name(prompt)
        params = {"service": service} if service else {}
        return [PlanStep("service_restart", params=params)], "匹配到服务重启意图，生成变更类操作计划。"
    if any(word in text for word in ["重载", "reload"]):
        service = extract_service_name(prompt)
        params = {"service": service} if service else {}
        return [PlanStep("service_reload", params=params)], "匹配到服务重载意图，生成变更类操作计划。"
    if any(word in text for word in ["日志", "journal", "log"]):
        service = extract_service_name(prompt)
        params = {"service": service} if service else {}
        return [
            PlanStep("service_status_shell", params=params, reason="先确认服务状态。"),
        ], "匹配到日志或故障排查意图，先检查服务状态，再根据状态决定是否读取日志。"
    if any(word in text for word in ["服务", "service"]):
        service = extract_service_name(prompt)
        params = {"service": service} if service else {}
        return [
            PlanStep("service_status_shell", params=params, reason="直接使用 systemctl 检查服务真实状态。"),
        ], "匹配到服务状态意图，先检查服务真实状态，再根据结果决定是否继续采集。"
    if any(word in text for word in ["系统", "system", "机器", "主机"]):
        return [PlanStep("system_info")], "匹配到系统信息意图，收集节点基础信息。"
    if any(word in text for word in ["进程", "process", "cpu"]):
        return [
            PlanStep("metrics_snapshot", reason="先采集 CPU、内存、磁盘概览。"),
            PlanStep("process_list", reason="查看高资源进程。"),
        ], "匹配到资源或进程排查意图，采集指标并查看进程。"
    if any(word in text for word in ["健康", "health", "检查", "巡检", "状态"]):
        service = extract_service_name(prompt)
        service_params = {"service": service} if service else {}
        return [
            PlanStep("metrics_snapshot", reason="采集 CPU、内存、磁盘、运行时间。"),
            PlanStep("service_status_shell", params=service_params, reason="检查服务状态。"),
            PlanStep("system_info", reason="补充主机和平台信息。"),
        ], "健康检查需要主动采集资源指标、服务状态和系统信息。"
    return [PlanStep("health_check")], "默认按健康检查处理该运维意图。"


def first_service_param(rounds: list[dict[str, Any]]) -> str | None:
    for round_item in rounds:
        for step in round_item.get("steps") or []:
            params = step.get("params") or {}
            service = params.get("service")
            if service:
                return str(service)
    return None


def summarize_command_evidence(evidence: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in evidence[:5]:
        node = item.get("node_id")
        operation = item.get("operation")
        duration = item.get("duration_ms")
        state = item.get("service_state")
        if state and state != "unknown":
            parts.append(f"{node} 的 {operation} 返回 {state}，耗时 {duration} ms。")
        elif item.get("ok") is False:
            detail = item.get("stderr_excerpt") or item.get("stdout_excerpt") or item.get("returncode")
            parts.append(f"{node} 的 {operation} 失败，证据: {detail}，耗时 {duration} ms。")
        elif item.get("ok") is True:
            parts.append(f"{node} 的 {operation} 执行成功，耗时 {duration} ms。")
    return " ".join(parts)


def extract_service_name(prompt: str) -> str:
    service_match = re.search(r"的\s*([A-Za-z0-9_.@:-]+)\s*服务", prompt)
    if service_match:
        return service_match.group(1)
    for token in re.split(r"\s+", prompt.strip()):
        if re.fullmatch(r"[A-Za-z0-9_.@:-]+\.service", token) or re.fullmatch(r"[A-Za-z0-9_.@:-]+", token):
            if token.lower() not in {"service", "system", "health", "cpu", "mem", "disk", "log", "restart", "reload"}:
                return token
    return ""
