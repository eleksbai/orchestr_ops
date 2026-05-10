from __future__ import annotations

from dataclasses import dataclass


@dataclass
class IntentResult:
    operation: str
    target: str
    explanation: str


class MockLLMProvider:
    def plan(self, prompt: str) -> IntentResult:
        text = prompt.lower()
        if any(word in text for word in ["日志", "log"]):
            return IntentResult("log_tail_mock", "all", "匹配到日志查看意图，建议读取模拟日志尾部。")
        if any(word in text for word in ["系统", "system", "机器", "主机"]):
            return IntentResult("system_info", "all", "匹配到系统信息意图，建议收集节点基础信息。")
        if any(word in text for word in ["服务", "service"]):
            return IntentResult("service_status", "all", "匹配到服务状态意图，建议检查 demo-service。")
        return IntentResult("health_check", "all", "默认按健康检查处理该运维意图。")

