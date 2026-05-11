from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


ALLOWED_PLAN_OPERATIONS = {"health_check", "system_info", "service_status", "log_tail_mock"}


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


class MockLLMProvider:
    provider = "mock"
    model = "mock"

    def plan(self, prompt: str, available_nodes: list[dict[str, Any]] | None = None) -> IntentResult:
        operation, explanation = infer_operation(prompt)
        target_names = match_target_names(prompt, available_nodes or [])
        target = ", ".join(target_names)
        return IntentResult(operation, target, target_names, [], explanation, self.provider, self.model)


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


def normalize_operation(operation: Any, prompt: str) -> str:
    value = str(operation or "")
    if value in ALLOWED_PLAN_OPERATIONS:
        return value
    return infer_operation(prompt)[0]


def normalize_target_names(target_names: Any, legacy_target_node_ids: Any = None) -> list[str]:
    targets = target_names if target_names is not None else legacy_target_node_ids
    if isinstance(targets, str):
        return [targets]
    elif isinstance(targets, list):
        return [str(item) for item in targets if str(item)]
    return []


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
        return "log_tail_mock", "匹配到日志查看意图，建议读取模拟日志尾部。"
    if any(word in text for word in ["系统", "system", "机器", "主机"]):
        return "system_info", "匹配到系统信息意图，建议收集节点基础信息。"
    if any(word in text for word in ["服务", "service"]):
        return "service_status", "匹配到服务状态意图，建议检查 demo-service。"
    return "health_check", "默认按健康检查处理该运维意图。"
