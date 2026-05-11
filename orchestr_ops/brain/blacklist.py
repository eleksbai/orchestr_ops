from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from orchestr_ops.llm import PlanResult


DEFAULT_BLACKLIST_CONFIG: dict[str, Any] = {
    "operations": ["service_restart", "service_reload"],
    "patterns": [
        r"\brm\s+-rf\b",
        r"\bdd\s+if=",
        r"\bmkfs(\.|)\b",
        r"\bshutdown\b",
        r"\breboot\b",
        r"\biptables\b",
        r"\bnft\b",
        r"\bchmod\s+-R\s+777\b",
        r"\bchown\s+-R\b",
        r"\buserdel\b",
        r"\bpasswd\b",
    ],
}


def load_blacklist(path: str | Path) -> dict[str, Any]:
    config_path = Path(path)
    if not config_path.exists():
        return DEFAULT_BLACKLIST_CONFIG
    loaded = json.loads(config_path.read_text())
    return {
        "operations": loaded.get("operations", DEFAULT_BLACKLIST_CONFIG["operations"]),
        "patterns": loaded.get("patterns", DEFAULT_BLACKLIST_CONFIG["patterns"]),
    }


def write_default_blacklist_config(path: str | Path, *, force: bool = False) -> Path:
    config_path = Path(path)
    if config_path.exists() and not force:
        raise FileExistsError(f"blacklist config already exists: {config_path}")
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(DEFAULT_BLACKLIST_CONFIG, ensure_ascii=False, indent=2) + "\n")
    return config_path


def find_blacklist_matches(prompt: str, plan: PlanResult, config: dict[str, Any]) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    operations = {str(item) for item in config.get("operations") or []}
    for step in plan.steps:
        if step.operation in operations:
            matches.append({"type": "operation", "value": step.operation, "reason": "命中高危操作黑名单"})
        haystack = json.dumps({"operation": step.operation, "params": step.params}, ensure_ascii=False)
        matches.extend(find_pattern_matches(haystack, config.get("patterns") or [], "plan"))
    matches.extend(find_pattern_matches(prompt, config.get("patterns") or [], "prompt"))
    return matches


def find_pattern_matches(text: str, patterns: list[str], source: str) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for pattern in patterns:
        if re.search(pattern, text, flags=re.IGNORECASE):
            matches.append({"type": "pattern", "value": pattern, "source": source, "reason": "命中高危文本黑名单"})
    return matches
