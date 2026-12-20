"""
运行时组件注册表（P3）

bootstrap_runtime() 装配完成后把 RuntimeComponents 登记到这里，
供 API 层（如审批恢复接口）获取当前进程的 adapter / session_factory / finalizer。

与 app.state.runtime_components 并存：不依赖 FastAPI lifespan 的单测也能使用。
"""
from __future__ import annotations

from typing import Any, Optional

_components: Optional[Any] = None


def set_runtime_components(components: Any) -> None:
    global _components
    _components = components


def get_runtime_components() -> Optional[Any]:
    return _components


def clear_runtime_components() -> None:
    global _components
    _components = None
