"""
TaskSubmitter — 统一任务提交入口（P3）

所有「让任务跑起来」的入口最终都汇聚到这里：

    API POST /tasks/{id}/execute
    Pipeline step（agent 类型）
    Issue 派发（dispatch / dispatch_single）
    Kernel 提交
        │
        ▼
    TaskSubmitter.submit()
        ├─ 校验任务 / Agent / 状态 / 并发上限（429）
        ├─ Agent + Task → WorkflowSpec（agent_workflow）
        ├─ 标记 tasks.status=running / kanban=in_progress / started_at
        ├─ 入 Scheduler（Scheduler → LangGraphAdapter → NodeExecutor）
        └─ 执行收口：TaskFinalizer（终态落库 + SSE + events）

并发控制：模块级 _active_executions（与旧 API 兼容的同一份注册表），
由上（提交）、下（Scheduler 完成回调 / 取消）两端共同维护。

开关：settings.execution_engine
- "langgraph"（默认）：唯一执行链路 LangGraph
- "legacy"：人工回滚入口（仅手动改配置生效；LangGraph 失败绝不自动回退）
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from sqlalchemy import select

from app.config import settings

logger = logging.getLogger("ai_runtime_os.task_submitter")

# ── 并发注册表（与 app.api.tasks 共享同一 dict 对象） ──
_active_executions: dict[str, Any] = {}
MAX_CONCURRENT_EXECUTIONS = 5

# 不可重复执行的任务状态（与旧任务 API 语义一致）
_NOT_EXECUTABLE = frozenset({"running", "completed", "cancelled"})


class SubmitError(Exception):
    """带 HTTP 语义的提交失败。"""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _active() -> dict[str, Any]:
    return _active_executions


# ═══════════════════════════════════════════════════════════════
# 全局存取（TaskFinalizer / Scheduler / API 共享）
# ═══════════════════════════════════════════════════════════════

_finalizer_singleton: Any = None


def get_task_finalizer(session_factory: Any = None) -> Any:
    global _finalizer_singleton
    if _finalizer_singleton is not None:
        return _finalizer_singleton
    if session_factory is None:
        from app.database import async_session_factory as session_factory
    from app.services.task_finalizer import TaskFinalizer
    _finalizer_singleton = TaskFinalizer(session_factory)
    return _finalizer_singleton


def reset_task_finalizer() -> None:
    global _finalizer_singleton
    _finalizer_singleton = None


def get_task_submitter(
    session_factory: Any = None,
    scheduler: Any = None,
    adapter: Any = None,
    finalizer: Any = None,
    db: Any = None,
) -> "TaskSubmitter":
    """按当前进程装配构造 Submitter（API / Pipeline / Issue 派发使用）。"""
    if session_factory is None:
        from app.database import async_session_factory as session_factory
    if scheduler is None:
        from app.runtime.scheduler import default_scheduler as scheduler
    if adapter is None:
        adapter = getattr(scheduler, "_adapter", None)
    if finalizer is None:
        finalizer = getattr(scheduler, "_finalizer", None)
    if finalizer is None:
        finalizer = get_task_finalizer(session_factory)
    checkpointer = getattr(adapter, "checkpointer_adapter", None) if adapter else None
    return TaskSubmitter(
        session_factory=session_factory,
        scheduler=scheduler,
        adapter=adapter,
        finalizer=finalizer,
        checkpointer=checkpointer,
        default_db=db,
    )


# ═══════════════════════════════════════════════════════════════
# TaskSubmitter
# ═══════════════════════════════════════════════════════════════

class TaskSubmitter:
    """统一提交：标记运行 → 构造工作流 → 入调度 →（可选）等同终态 / 审批恢复。"""

    def __init__(
        self,
        session_factory: Callable[[], Any],
        scheduler: Any,
        adapter: Any,
        finalizer: Any,
        checkpointer: Any = None,
        default_db: Any = None,
    ):
        self._session_factory = session_factory
        self._scheduler = scheduler
        self._adapter = adapter
        self._finalizer = finalizer
        self._checkpointer = checkpointer
        # 调用方默认请求会话（Pipeline 步骤在后台任务里复用请求 session 会跨线程，故仅显式传入时使用）
        self._default_db = default_db

    # ── 内部小工具 ──

    @staticmethod
    def _uid(task_id: str) -> uuid.UUID:
        try:
            return uuid.UUID(str(task_id))
        except (ValueError, TypeError):
            raise SubmitError(404, "Task not found")

    def _engine(self) -> str:
        return getattr(settings, "execution_engine", "langgraph")

    # ═══════════════════════════════════════════
    # 提交（API / Pipeline / Issue 统一入口）
    # ═══════════════════════════════════════════

    async def submit(
        self,
        task_id: str,
        *,
        agent_id: str | None = None,
        priority: int | None = None,
        source: str = "api",
        require_approval: bool = False,
        approval_message: str | None = None,
        db: Any = None,
        wait_timeout: float = 0.0,
    ) -> dict[str, Any]:
        """校验 + 标记 running + 入调度（统一 LangGraph），立即返回。

        Args:
            db: 可选请求级 AsyncSession（HTTP API 复用请求事务，使标记 running 对
                调用方可见）；None 时用 session_factory 开独立短会话
            wait_timeout: >0 时阻塞等待终态（Pipeline 步骤 / 同步调用方）
        返回：{"status": "started", "task_id": ..., "via": "scheduler"}
        失败抛 SubmitError（404 / 400 / 409 / 429 / 503）。
        """
        if db is None:
            db = self._default_db
        if self._scheduler is None or not hasattr(self._scheduler, "submit"):
            raise SubmitError(503, "Scheduler unavailable")
        if self._engine() == "legacy":
            # P0–P3 回滚开关：仅手动改配置生效（LangGraph 失败不会自动回退）
            return await self._submit_legacy(
                task_id, agent_id=agent_id, priority=priority,
                source=source, db=db, wait_timeout=wait_timeout,
            )

        uid = self._uid(task_id)

        # ① 并发上限（先于 DB 读取做快速失败，避免无谓写）
        if len(_active()) >= MAX_CONCURRENT_EXECUTIONS and task_id not in _active():
            raise SubmitError(429, "Too many concurrent executions")

        from app.models.agent import Agent
        from app.models.task import Task
        from app.services.agent_workflow import (
            build_agent_initial_messages,
            build_agent_workflow_spec,
        )
        from app.services.task_finalizer import _json_safe

        async def _do(db_session: Any) -> dict[str, Any]:
            task = (await db_session.execute(select(Task).where(Task.id == uid))).scalar_one_or_none()
            if task is None:
                raise SubmitError(404, "Task not found")

            effective_agent_id = agent_id or (str(task.agent_id) if task.agent_id else None)
            if not effective_agent_id:
                raise SubmitError(400, "Task has no assigned agent")
            if task.status in _NOT_EXECUTABLE:
                raise SubmitError(409, f"Task is already {task.status}")

            try:
                agent_uid = uuid.UUID(str(effective_agent_id))
            except (ValueError, TypeError):
                raise SubmitError(400, f"Invalid agent id: {effective_agent_id}")
            agent = (await db_session.execute(
                select(Agent).where(Agent.id == agent_uid)
            )).scalar_one_or_none()
            if agent is None:
                raise SubmitError(400, f"Agent not found: {effective_agent_id}")

            # ② 组装工作流（Agent + Task → WorkflowSpec）
            spec = await build_agent_workflow_spec(
                agent, task, require_approval=require_approval,
            )
            initial_messages = build_agent_initial_messages(task, agent)

            # ③ 标记 running（看板进入 in_progress）
            now = datetime.now(timezone.utc)
            task.status = "running"
            task.kanban_column = "in_progress"
            task.started_at = now
            task.completed_at = None
            task.paused_at = None
            task.duration = 0
            task.token_usage = 0
            task.cost = 0.0
            task.workflow_graph_json = _json_safe(spec.model_dump(mode="json"))
            old_state = dict(_json_safe(task.state_json or {})) if isinstance(task.state_json, dict) else {}
            old_meta = old_state.get("metadata") if isinstance(old_state.get("metadata"), dict) else {}
            old_state.update({
                "task_id": task_id,
                "workflow_status": "running",
                "current_node": "",
                "approval_needed": False,
                "approval_result": None,
                "messages": [],
                "steps": [],
                "artifact_refs": [],
                "error_count": 0,
                "metadata": {
                    **old_meta,
                    "agent_id": str(agent.id),
                    "agent_name": agent.name,
                    "agent_role": agent.role,
                    "source": source,
                },
            })
            if approval_message:
                old_state["metadata"]["approval_message"] = approval_message
            task.state_json = old_state
            await db_session.commit()

            return {
                "agent": {
                    "id": str(agent.id),
                    "name": agent.name,
                    "role": agent.role,
                    "model": agent.model,
                },
                "goal": task.goal_description or task.name or "",
                "priority": int(
                    priority if priority is not None
                    else (getattr(task, "priority_level", 5) or 5)
                ),
                "task_name": task.name,
                "task_title": task.title or "",
                "project_id": str(task.project_id) if getattr(task, "project_id", None) else None,
                "approval_message": approval_message or "",
            }, spec, initial_messages

        if db is not None:
            info, spec, initial_messages = await _do(db)
        else:
            async with self._session_factory() as sess:
                info, spec, initial_messages = await _do(sess)

        agent_snapshot = info["agent"]

        # ④ 清理上一次执行留下的原生 checkpoint（同 thread 重跑）
        await self._clear_thread(task_id)

        # ⑤ 入调度（统一由 Scheduler → LangGraphAdapter 执行）
        from app.runtime.scheduler.models import ScheduledTask

        scheduled = ScheduledTask(
            task_id=task_id,
            capability="agent",
            workflow_spec=spec,
            priority=info["priority"],
            metadata={
                "mode": "agent",
                "agent_id": agent_snapshot["id"],
                "agent_name": agent_snapshot["name"],
                "agent_role": agent_snapshot["role"],
                "agent_model": agent_snapshot["model"],
                "goal": info["goal"],
                "task_name": info["task_name"],
                "task_title": info["task_title"],
                "project_id": info["project_id"],
                "approval_message": info["approval_message"],
                "require_approval": bool(require_approval),
                "source": source,
                "initial_messages": initial_messages,
                "retry_disabled": True,
            },
        )
        _active()[task_id] = None

        # 事件 + 启动 SSE（先 task_started / agent_thinking，再真正开跑，保证前端顺序）
        try:
            await self._finalizer.on_started(task_id, agent_snapshot["id"])
        except Exception:
            logger.debug("finalizer.on_started failed for %s", task_id, exc_info=True)

        await self._start_execution(scheduled)

        logger.info(
            "Task %s submitted to LangGraph pipeline (agent=%s source=%s active=%d)",
            task_id, agent_snapshot["name"], source, len(_active()),
        )
        if wait_timeout and wait_timeout > 0:
            return await self.wait_for_terminal(task_id, timeout=wait_timeout)
        return {"status": "started", "task_id": task_id, "via": "scheduler"}

    async def _start_execution(self, scheduled: Any) -> None:
        """调度器在跑 → 入队由调度循环执行；否则进程内直接驱动同一 LangGraph 执行函数。"""
        scheduler = self._scheduler
        if getattr(scheduler, "_running", False):
            await scheduler.submit(scheduled)
            return
        # 单元测试 / 未启动调度循环：不起第二条执行路径，直接跑 Scheduler._execute_workflow
        logger.info(
            "Scheduler not running; driving LangGraph in-process for task %s", scheduled.task_id,
        )
        task_id = scheduled.task_id

        async def _run() -> None:
            try:
                await scheduler._execute_workflow(scheduled)
            except Exception:
                logger.exception("In-process LangGraph execution failed: task=%s", task_id)
            finally:
                _active().pop(task_id, None)

        async_task = asyncio.create_task(_run())
        _active()[task_id] = async_task

    # ═══════════════════════════════════════════
    # legacy 回滚路径（P0–P3 开关；P4 退役）
    # ═══════════════════════════════════════════

    async def _submit_legacy(
        self,
        task_id: str,
        *,
        agent_id: str | None = None,
        priority: int | None = None,
        source: str = "api",
        db: Any = None,
        wait_timeout: float = 0.0,
    ) -> dict[str, Any]:
        from app.models.task import Task

        uid = self._uid(task_id)
        if len(_active()) >= MAX_CONCURRENT_EXECUTIONS and task_id not in _active():
            raise SubmitError(429, "Too many concurrent executions")

        async def _mark(sess: Any) -> str:
            task = (await sess.execute(select(Task).where(Task.id == uid))).scalar_one_or_none()
            if task is None:
                raise SubmitError(404, "Task not found")
            effective = agent_id or (str(task.agent_id) if task.agent_id else None)
            if not effective:
                raise SubmitError(400, "Task has no assigned agent")
            if task.status in _NOT_EXECUTABLE:
                raise SubmitError(409, f"Task is already {task.status}")
            task.status = "running"
            task.started_at = datetime.now(timezone.utc)
            await sess.commit()
            return effective

        if db is not None:
            effective_agent = await _mark(db)
        else:
            async with self._session_factory() as sess:
                effective_agent = await _mark(sess)

        async def _run() -> None:
            try:
                async with self._session_factory() as sess:
                    from app.services.agent_executor import AgentExecutor
                    await AgentExecutor(sess).execute(task_id, str(effective_agent))
            except Exception:
                logger.exception("Legacy AgentExecutor failed: task=%s", task_id)
            finally:
                _active().pop(task_id, None)

        _active()[task_id] = asyncio.create_task(_run())
        if wait_timeout and wait_timeout > 0:
            return await self.wait_for_terminal(task_id, timeout=wait_timeout)
        return {"status": "started", "task_id": task_id, "via": "legacy"}

    async def submit_and_wait(
        self,
        task_id: str,
        *,
        timeout: float = 120.0,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """提交并等待终态（Pipeline 步骤 / 同步调用方）。返回 {"status": DB 状态, "task_id"}。"""
        await self.submit(task_id, **kwargs)
        return await self.wait_for_terminal(task_id, timeout=timeout)

    async def wait_for_terminal(self, task_id: str, *, timeout: float = 120.0) -> dict[str, Any]:
        """等待任务在 DB 中落入终态（completed / failed / cancelled / waiting_approval）。"""
        deadline = asyncio.get_event_loop().time() + timeout
        from app.models.task import Task

        while True:
            async with self._session_factory() as db:
                row = (await db.execute(
                    select(Task.status).where(Task.id == self._uid(task_id))
                )).one_or_none()
            status = row[0] if row else None
            if status in ("completed", "failed", "cancelled", "waiting_approval"):
                return {"status": status, "task_id": task_id}
            if asyncio.get_event_loop().time() >= deadline:
                return {"status": status or "unknown", "task_id": task_id, "timeout": True}
            await asyncio.sleep(0.05)

    # ═══════════════════════════════════════════
    # 审批恢复
    # ═══════════════════════════════════════════

    async def approve(
        self,
        task_id: str,
        approved: bool,
        reason: str = "",
    ) -> dict[str, Any]:
        """人工审批：`Command(resume=...)` 恢复 LangGraph 执行，并收口终态。"""
        uid = self._uid(task_id)
        from app.models.task import Task
        from app.runtime.execution_engine.workflow_schema import WorkflowSpec

        async with self._session_factory() as db:
            task = (await db.execute(select(Task).where(Task.id == uid))).scalar_one_or_none()
            if task is None:
                raise SubmitError(404, "Task not found")
            if task.status != "waiting_approval":
                raise SubmitError(
                    409, f"Task is not waiting for approval (current: {task.status})",
                )
            if not task.workflow_graph_json:
                raise SubmitError(409, "Task has no workflow graph to resume")
            spec = WorkflowSpec.model_validate(task.workflow_graph_json)

        if self._adapter is None:
            raise SubmitError(503, "Execution adapter unavailable")

        graph = self._adapter.build(spec)
        await self._finalizer.on_resumed(task_id, bool(approved), reason or "")

        last: dict[str, Any] | None = None
        state: dict[str, Any] = {}
        try:
            async for evt in self._adapter.resume(graph, task_id, bool(approved), reason or ""):
                last = evt
        except Exception as e:
            logger.exception("Approval resume failed for task %s", task_id)
            await self._finalizer.finalize_failure(task_id, e, None)
            return {"status": "failed", "task_id": task_id, "error": type(e).__name__}

        if last is None:
            await self._finalizer.finalize_failure(
                task_id, RuntimeError("workflow resume produced no events"), None,
            )
            return {"status": "failed", "task_id": task_id, "error": "no events"}

        outcome = await self._settle_final_event(task_id, last)
        return {"task_id": task_id, **outcome}

    async def _settle_final_event(self, task_id: str, last: dict[str, Any]) -> dict[str, Any]:
        """把 LangGraph 最后一个事件收口成 DB 终态 + SSE。"""
        event = last.get("event")
        state = last.get("state") or {}

        if event == "interrupted":
            info = last.get("interrupt") or {}
            await self._finalizer.on_interrupted(task_id, state, info)
            return {"status": "waiting_approval", "node_id": info.get("node_id", "")}

        if event == "completed":
            await self._finalizer.finalize_success(task_id, state)
            return {"status": "completed"}

        if event == "rejected":
            await self._finalizer.on_rejected(task_id, state, last.get("reason", ""))
            return {"status": "cancelled", "reason": last.get("reason", "")}

        if event == "error":
            await self._finalizer.finalize_failure(
                task_id,
                RuntimeError(last.get("error") or "workflow error"),
                state,
            )
            return {"status": "failed", "error": last.get("error", "")}

        await self._finalizer.finalize_success(task_id, state)
        return {"status": "completed"}

    # ═══════════════════════════════════════════
    # 取消
    # ═══════════════════════════════════════════

    async def cancel_running(self, task_id: str) -> None:
        """取消正在排队的任务（已开始执行的由 finalizer 守卫，不覆盖 cancelled）。"""
        _active().pop(task_id, None)
        try:
            if self._scheduler is not None and hasattr(self._scheduler, "cancel_task"):
                await self._scheduler.cancel_task(task_id)
        except Exception:
            logger.debug("scheduler.cancel_task failed for %s", task_id, exc_info=True)

    # ═══════════════════════════════════════════
    # 内部
    # ═══════════════════════════════════════════

    async def _clear_thread(self, task_id: str) -> None:
        cp = self._checkpointer
        if cp is None:
            return
        try:
            await cp.adelete_thread(task_id)
        except Exception:
            logger.debug("adelete_thread failed for %s", task_id, exc_info=True)
