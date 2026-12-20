"""
Runtime Bootstrap — 依赖注入装配（P2）

把现有业务能力装配进 LangGraph 执行链路：

    ToolRegistry.register_builtins()
        └─ ToolExecutor(db_factory)         # 权限 / 校验 / 沙箱 / 超时 / 追踪 / 审计(db)
             └─ NodeExecutor(tool_executor, llm_callable=LLMRunner,
                             evaluator=SelfEvaluator, session_factory=db_factory)
                  └─ LangGraphAdapter(node_executor, checkpointer_adapter=CheckpointerAdapter(db_factory),
                                      interrupt_handler=InterruptHandler)
                       └─ Scheduler.configure(node_executor=..., adapter=...)

设计要点：
- 不依赖 import 期全局构造（Scheduler/LangGraphAdapter 的默认单例仍在，但启动时由
  bootstrap 用真实依赖覆盖，避免「默认实例拿不到真实 LLM/DB」）
- 每个任务用独立短会话（session_factory），不共享一个长生命周期 AsyncSession
- 所有装配只做「不切流」准备：执行引擎唯一（LangGraph），P3 切流后 P4 已退役 legacy
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from app.runtime.execution_engine.checkpointer_adapter import CheckpointerAdapter
from app.runtime.execution_engine.interrupt_handler import InterruptHandler
from app.runtime.execution_engine.langgraph_adapter import LangGraphAdapter
from app.runtime.execution_engine.llm_runner import LLMRunner
from app.runtime.execution_engine.node_executor import NodeExecutor
from app.runtime.tool_runtime.executor import ToolExecutor
from app.runtime.tool_runtime.registry import tool_registry

logger = logging.getLogger("ai_runtime_os.bootstrap")


@dataclass
class RuntimeComponents:
    """装配完成的运行时组件集合（可被 API / Kernel / Scheduler 共享）"""

    tool_registry: Any = None
    tool_executor: Optional[ToolExecutor] = None
    llm_runner: Optional[LLMRunner] = None
    node_executor: Optional[NodeExecutor] = None
    evaluator: Any = None
    checkpointer: Optional[CheckpointerAdapter] = None
    interrupt_handler: Optional[InterruptHandler] = None
    adapter: Optional[LangGraphAdapter] = None
    finalizer: Any = None
    extras: dict[str, Any] = field(default_factory=dict)


def ensure_tool_registry() -> Any:
    """确保内置工具已注册（幂等：已注册则不重复）"""
    if tool_registry.count() == 0:
        tool_registry.register_builtins()
        logger.info("ToolRegistry: builtins registered (%d tools)", tool_registry.count())
    return tool_registry


def build_llm_runner(
    session_factory: Optional[Callable[[], Any]] = None,
    llm_service: Any = None,
    default_model: Optional[str] = None,
    agent_name: str = "workflow_node",
) -> LLMRunner:
    """创建把 LLMService 适配成 NodeExecutor.llm_callable 的 runner"""
    return LLMRunner(
        llm_service=llm_service,
        session_factory=session_factory,
        default_model=default_model,
        agent_name=agent_name,
    )


def build_node_executor(
    session_factory: Optional[Callable[[], Any]] = None,
    llm_service: Any = None,
    tool_executor: Optional[ToolExecutor] = None,
    evaluator: Any = None,
    llm_callable: Any = None,
    agent_resolver: Any = None,
) -> NodeExecutor:
    """创建带真实依赖的 NodeExecutor"""
    ensure_tool_registry()
    if tool_executor is None:
        tool_executor = ToolExecutor(db=None, registry=tool_registry)
        if session_factory is not None:
            # 审计落库走短会话工厂：每次写独立 session，避免长事务
            tool_executor.audit = _SessionScopedAuditLogger(session_factory)
    if llm_callable is None:
        llm_callable = build_llm_runner(session_factory=session_factory, llm_service=llm_service)
    if evaluator is None:
        try:
            from app.runtime.evaluation import SelfEvaluator
            evaluator = SelfEvaluator()
        except Exception:
            logger.warning("SelfEvaluator 不可用，EVALUATION 节点将跳过", exc_info=True)
            evaluator = None
    return NodeExecutor(
        tool_executor=tool_executor,
        llm_callable=llm_callable,
        evaluator=evaluator,
        agent_resolver=agent_resolver,
        session_factory=session_factory,
    )


def build_adapter(
    node_executor: NodeExecutor,
    session_factory: Optional[Callable[[], Any]] = None,
    interrupt_handler: Optional[InterruptHandler] = None,
    checkpoint_manager: Any = None,
    checkpointer: Optional[CheckpointerAdapter] = None,
) -> LangGraphAdapter:
    """创建带原生 checkpointer 的 LangGraphAdapter"""
    if checkpointer is None and session_factory is not None:
        checkpointer = CheckpointerAdapter(session_factory)
    return LangGraphAdapter(
        node_executor=node_executor,
        checkpoint_manager=checkpoint_manager,
        interrupt_handler=interrupt_handler or InterruptHandler(),
        checkpointer_adapter=checkpointer,
    )


async def bootstrap_runtime(
    session_factory: Optional[Callable[[], Any]] = None,
    llm_service: Any = None,
    scheduler: Any = None,
    checkpoint_manager: Any = None,
    configure_scheduler: bool = True,
) -> RuntimeComponents:
    """
    装配全部运行时组件，并在需要时配置 Scheduler。

    Args:
        session_factory: async_sessionmaker 实例（用于 LLM 落库 / 审计 / checkpointer / 评估落库）
        llm_service: LLMService 实例（默认全局 llm_service）
        scheduler: Scheduler 实例（默认 default_scheduler），会被 configure()
        checkpoint_manager: 既有轻量 CheckpointManager（兼容保留）
        configure_scheduler: 是否把装配结果注入 Scheduler
    """
    registry = ensure_tool_registry()

    tool_executor = ToolExecutor(db=None, registry=registry)
    if session_factory is not None:
        # 审计日志使用短会话（每次写独立 session），不持有长事务
        tool_executor.audit = _SessionScopedAuditLogger(session_factory)

    llm_runner = build_llm_runner(session_factory=session_factory, llm_service=llm_service)
    evaluator = None
    try:
        from app.runtime.evaluation import SelfEvaluator
        evaluator = SelfEvaluator()
    except Exception:
        logger.warning("SelfEvaluator 不可用", exc_info=True)

    node_executor = NodeExecutor(
        tool_executor=tool_executor,
        llm_callable=llm_runner,
        evaluator=evaluator,
        session_factory=session_factory,
    )

    interrupt_handler = InterruptHandler()
    checkpointer = CheckpointerAdapter(session_factory) if session_factory is not None else None
    adapter = LangGraphAdapter(
        node_executor=node_executor,
        checkpoint_manager=checkpoint_manager,
        interrupt_handler=interrupt_handler,
        checkpointer_adapter=checkpointer,
    )

    # P3: 终态落库器（任务终态 / 评估 / 产物 / events / SSE 的唯一收口）
    finalizer = None
    if session_factory is not None:
        from app.services.task_finalizer import TaskFinalizer
        finalizer = TaskFinalizer(session_factory)

    components = RuntimeComponents(
        tool_registry=registry,
        tool_executor=tool_executor,
        llm_runner=llm_runner,
        node_executor=node_executor,
        evaluator=evaluator,
        checkpointer=checkpointer,
        interrupt_handler=interrupt_handler,
        adapter=adapter,
        finalizer=finalizer,
    )

    if configure_scheduler and scheduler is not None:
        if hasattr(scheduler, "configure"):
            scheduler.configure(
                node_executor=node_executor,
                adapter=adapter,
                finalizer=finalizer,
            )
            logger.info("Scheduler 已由 bootstrap 配置（node_executor + LangGraphAdapter + TaskFinalizer）")
        else:
            logger.warning("Scheduler 缺少 configure() 方法，跳过注入")

    # P3: 登记运行时组件（审批 API / TaskSubmitter 使用）
    try:
        from app.runtime.runtime_state import set_runtime_components
        set_runtime_components(components)
    except Exception:
        logger.debug("runtime_state 登记失败", exc_info=True)

    return components


# ═══════════════════════════════════════════
# 审计会话适配：每次 log 用独立短会话写 tool_executions
# ═══════════════════════════════════════════

class _SessionScopedAuditLogger:
    """把 AuditLogger 的持久化切到短会话工厂（每次写独立 session 并 commit）。"""

    def __init__(self, session_factory: Callable[[], Any]):
        from app.runtime.tool_runtime.audit import AuditLogger
        self._inner = AuditLogger(db=None)
        self._session_factory = session_factory

    async def log(self, *args, **kwargs) -> None:
        session_ctx = self._session_factory()
        session = None
        try:
            async with session_ctx as session:
                self._inner.db = session
                await self._inner.log(*args, **kwargs)
        except Exception:
            logger.warning("audit log via session_factory failed", exc_info=True)
        finally:
            self._inner.db = None

    async def get_recent(self, *args, **kwargs):
        return await self._inner.get_recent(*args, **kwargs)

    async def get_from_db(self, *args, **kwargs):
        return await self._inner.get_from_db(*args, **kwargs)

    async def get_stats(self, *args, **kwargs):
        return await self._inner.get_stats(*args, **kwargs)

    def clear_memory(self) -> None:
        self._inner.clear_memory()

    def __getattr__(self, item: str) -> Any:
        return getattr(self._inner, item)
