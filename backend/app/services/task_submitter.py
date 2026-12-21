"""
TaskSubmitter — 统一任务提交入口（P3，P4 退役 legacy 分支）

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

并发控制：模块级 _active_executions 注册表，
由上（提交）、下（Scheduler 完成回调 / 取消）两端共同维护。

P4 起执行引擎唯一（LangGraph），不存在 legacy 回退开关或第二条执行路径。
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import select

logger = logging.getLogger("ai_runtime_os.task_submitter")

# ── 并发注册表（与 Scheduler / API 共享同一 dict 对象） ──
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


def active_executions() -> dict[str, Any]:
    """当前占用并发槽位的任务注册表（API / 调度器只读查询用）。"""
    return _active_executions


def release_active(task_id: str) -> None:
    """释放任务占用的并发槽位（调度完成 / 失败兜底 / 取消）。"""
    _active_executions.pop(task_id, None)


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
        acceptance_cases: list[dict[str, Any]] | None = None,
        verification_max_attempts: int = 3,
        verifier_model: str | None = None,
        db: Any = None,
        wait_timeout: float = 0.0,
    ) -> dict[str, Any]:
        """校验 + 标记 running + 入调度（统一 LangGraph），立即返回。

        Args:
            db: 可选请求级 AsyncSession（HTTP API 复用请求事务，使标记 running 对
                调用方可见）；None 时用 session_factory 开独立短会话
            wait_timeout: >0 时阻塞等待终态（Pipeline 步骤 / 同步调用方）
            acceptance_cases: 验收用例（沙箱真实执行 + 断言）。非空时工作流在
                evaluate 前插入 VERIFICATION 节点 + 修正回环；不通过验收不算完成
            verification_max_attempts: 验收失败后最多尝试次数（含首次）
            verifier_model: 验证 AI 使用的模型（可选）。缺省时自动取 role=verifier
                的验证员 Agent 绑定的模型；都没有则回退到任务 Agent 自己的模型
        返回：{"status": "started", "task_id": ..., "via": "scheduler"}
        失败抛 SubmitError（404 / 400 / 409 / 429 / 503）。
        """
        if db is None:
            db = self._default_db
        if self._scheduler is None or not hasattr(self._scheduler, "submit"):
            raise SubmitError(503, "Scheduler unavailable")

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
            # 验收用例来源：显式参数 > task.state_json.metadata.acceptance_cases
            effective_cases = acceptance_cases
            if effective_cases is None:
                st_old = task.state_json if isinstance(task.state_json, dict) else {}
                m_old = st_old.get("metadata") if isinstance(st_old.get("metadata"), dict) else {}
                effective_cases = m_old.get("acceptance_cases")
            # 验证 AI（fix 节点）模型：显式参数 > role=verifier 的验证员 Agent > 任务 Agent 自身
            verifier_agent = None
            effective_verifier_model = (verifier_model or "").strip() or None
            effective_verifier_prompt: str | None = None
            if effective_cases:
                from sqlalchemy import case as _sa_case
                verifier_agent = (await db_session.execute(
                    select(Agent)
                    .where(Agent.role == "verifier", Agent.is_active == True)  # noqa: E712
                    .order_by(_sa_case((Agent.status == "idle", 0), else_=1))
                    .limit(1)
                )).scalar_one_or_none()
                if verifier_agent is not None:
                    effective_verifier_model = (
                        effective_verifier_model
                        or (verifier_agent.model or "").strip()
                        or None
                    )
                    effective_verifier_prompt = (
                        (verifier_agent.system_prompt or "").strip() or None
                    )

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
            # 注意顺序：先以「旧 state + 本次运行元数据」构造 running 状态，
            # 再基于它组装 workflow spec（build_agent_workflow_spec 的 context 注入读 task.goal_description，
            # 但验收用例 / 验证员信息都从 state_json.metadata 读取，必须先落进 running state）。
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
            if effective_cases:
                # 持久化到 state_json，供 build_agent_workflow_spec / 前端 / 重跑读取
                old_state["metadata"]["acceptance_cases"] = effective_cases
                if effective_verifier_model:
                    old_state["metadata"]["verifier_model"] = effective_verifier_model
                if verifier_agent is not None:
                    old_state["metadata"]["verifier_agent_id"] = str(verifier_agent.id)
                    old_state["metadata"]["verifier_agent_name"] = verifier_agent.name
            task.state_json = old_state
            spec = await build_agent_workflow_spec(
                agent, task, require_approval=require_approval,
                acceptance_cases=effective_cases,
                verification_max_attempts=verification_max_attempts,
                verifier_model=effective_verifier_model,
                verifier_prompt=effective_verifier_prompt,
            )
            initial_messages = build_agent_initial_messages(task, agent)
            task.workflow_graph_json = _json_safe(spec.model_dump(mode="json"))
            await db_session.commit()

            return {
                "agent": {
                    "id": str(agent.id),
                    "name": agent.name,
                    "role": agent.role,
                    "model": agent.model,
                },
                "verifier": {
                    "model": effective_verifier_model or "",
                    "agent_id": str(verifier_agent.id) if verifier_agent is not None else "",
                    "agent_name": verifier_agent.name if verifier_agent is not None else "",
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
                "verifier_model": info.get("verifier", {}).get("model", ""),
                "verifier_agent_id": info.get("verifier", {}).get("agent_id", ""),
                "verifier_agent_name": info.get("verifier", {}).get("agent_name", ""),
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
            now = asyncio.get_event_loop().time()
            if status in ("completed", "failed", "cancelled", "waiting_approval"):
                # 终态落库后还有收口步骤（终态 checkpoint / events / SSE / 槽位释放）：
                # 等执行真正收口完成再返回，避免调用方看到「存了终态但事件没发完」
                slot = _active().get(task_id)
                if isinstance(slot, asyncio.Task) and not slot.done():
                    try:
                        await asyncio.wait_for(slot, timeout=max(0.01, deadline - now))
                    except Exception:
                        pass
                elif task_id in _active() and now < deadline:
                    await asyncio.sleep(0.02)
                    continue
                return {"status": status, "task_id": task_id}
            if now >= deadline:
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
