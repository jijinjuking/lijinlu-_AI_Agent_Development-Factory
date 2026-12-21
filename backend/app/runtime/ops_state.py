"""
运行时运维组件 — 进程级共享实例

运维 API（/api/v1/runtime/*）与执行链必须读写同一份运行时对象，
否则每次请求 `SandboxManager()` / `InfiniteLoopDetector()` / `PolicyEngine()`
都拿到一个全新的空实例，运维页永远显示空数据。

这里提供懒加载的进程级单例（main.py / bootstrap 可注入自己的实例），
以及策略规则的内存存储（进程内 CRUD，重启清空）。
"""
from __future__ import annotations

import uuid
from typing import Any, Optional

_sandbox_manager: Optional[Any] = None
_loop_detector: Optional[Any] = None
_policy_engine: Optional[Any] = None

# 策略规则：rule_id → rule dict（进程内存储；重启清空）
_policy_rules: dict[str, dict[str, Any]] = {}

_RULE_DEFAULTS: dict[str, Any] = {
    "name": "",
    "description": "",
    "resource": "*",
    "action": "*",
    "effect": "allow",
    "priority": 50,
    "enabled": True,
}


# ── 共享实例 ────────────────────────────────────────────────


def get_shared_sandbox_manager():
    global _sandbox_manager
    if _sandbox_manager is None:
        from app.runtime.sandbox.sandbox_manager import SandboxManager
        _sandbox_manager = SandboxManager()
    return _sandbox_manager


def set_shared_sandbox_manager(manager: Any) -> None:
    global _sandbox_manager
    _sandbox_manager = manager


def get_shared_loop_detector():
    global _loop_detector
    if _loop_detector is None:
        from app.runtime.loop_detector.loop_detector import InfiniteLoopDetector
        _loop_detector = InfiniteLoopDetector()
    return _loop_detector


def set_shared_loop_detector(detector: Any) -> None:
    global _loop_detector
    _loop_detector = detector


def get_shared_policy_engine():
    global _policy_engine
    if _policy_engine is None:
        from app.runtime.policy_engine.policy_engine import PolicyEngine
        _policy_engine = PolicyEngine()
    return _policy_engine


def set_shared_policy_engine(engine: Any) -> None:
    global _policy_engine
    _policy_engine = engine


def reset_ops_state() -> None:
    """重置全部共享状态（测试用）"""
    global _sandbox_manager, _loop_detector, _policy_engine
    _sandbox_manager = None
    _loop_detector = None
    _policy_engine = None
    _policy_rules.clear()


# ── 策略规则存储 ────────────────────────────────────────────


def list_policy_rules() -> list[dict[str, Any]]:
    rules = [dict(r) for r in _policy_rules.values()]
    rules.sort(key=lambda r: (-int(r.get("priority", 0) or 0), r.get("name", "")))
    return rules


def get_policy_rule(rule_id: str) -> Optional[dict[str, Any]]:
    rule = _policy_rules.get(rule_id)
    return dict(rule) if rule else None


def create_policy_rule(data: dict[str, Any]) -> dict[str, Any]:
    rule_id = str(data.get("rule_id") or uuid.uuid4().hex[:8])
    rule = {**_RULE_DEFAULTS, **{k: v for k, v in data.items() if k != "rule_id"}}
    rule["rule_id"] = rule_id
    rule["effect"] = str(rule.get("effect") or "allow").lower()
    rule["enabled"] = bool(rule.get("enabled", True))
    try:
        rule["priority"] = int(rule.get("priority", 50) or 0)
    except (TypeError, ValueError):
        rule["priority"] = 50
    _policy_rules[rule_id] = rule
    return dict(rule)


def update_policy_rule(rule_id: str, data: dict[str, Any]) -> Optional[dict[str, Any]]:
    rule = _policy_rules.get(rule_id)
    if rule is None:
        return None
    for key in ("name", "description", "resource", "action", "effect", "priority", "enabled"):
        if key in data:
            rule[key] = data[key]
    rule["effect"] = str(rule.get("effect") or "allow").lower()
    rule["enabled"] = bool(rule.get("enabled", True))
    try:
        rule["priority"] = int(rule.get("priority", 50) or 0)
    except (TypeError, ValueError):
        rule["priority"] = 50
    return dict(rule)


def delete_policy_rule(rule_id: str) -> bool:
    return _policy_rules.pop(rule_id, None) is not None
