"""
Scheduler — 基于 Capability 的中央任务调度器

整合:
- TaskQueue: 优先级队列
- WorkerPool: Worker 管理与能力索引
- Router: 能力路由
- RetryPolicy: 重试策略
- TimeoutPolicy: 超时控制
- LangGraphAdapter: 工作流执行
- EventBus: 事件发布

调度循环:
  submit → enqueue → dequeue → route → execute → handle result
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select

from app.core.event_bus import Event, event_bus
from app.core.event_types import EventType
from app.runtime.execution_engine.langgraph_adapter import LangGraphAdapter
from app.runtime.execution_engine.node_executor import NodeExecutor
from app.runtime.execution_engine.workflow_schema import WorkflowSpec, create_default_state
from app.runtime.checkpoint_manager.checkpoint_manager import CheckpointManager
from app.runtime.scheduler.models import (
    Capability,
    RetryConfig,
    ScheduleResult,
    ScheduledTask,
    TaskStatus,
    TimeoutConfig,
    WorkerInfo,
)
from app.runtime.scheduler.retry_policy import RetryPolicy
from app.runtime.scheduler.router import Router
from app.runtime.scheduler.task_queue import TaskQueue
from app.runtime.scheduler.timeout_policy import TimeoutPolicy
from app.runtime.scheduler.worker_pool import WorkerPool

logger = logging.getLogger(__name__)


def _release_agent_slot(task_id: str) -> None:
    """释放并发占位（与 /tasks/executions 共享同一份注册表）。"""
    try:
        from app.services.task_submitter import _active_executions
        _active_executions.pop(task_id, None)
    except Exception:
        pass


def _describe_error(error: BaseException) -> str:
    """异常 → 可读错误串。

    httpx.ReadTimeout / httpx.ConnectTimeout 等异常的 str(e) 为空，
    直接用 str(error) 会让重试判定与错误上报同时失效；这里补上类型名。
    """
    msg = str(error).strip()
    name = type(error).__name__
    return f"{name}: {msg}" if msg else name


class Scheduler:
    """
    Capability-based 任务调度器。

    用法:
        scheduler = Scheduler(node_executor=executor)
        await scheduler.start()
        task = ScheduledTask(
            task_id="t1",
            capability="code_generation",
            workflow_spec=spec,
            priority=3,
        )
        await scheduler.submit(task)
        # ... tasks execute automatically in background
        result = await scheduler.wait_for("t1")
        await scheduler.stop()
    """

    def __init__(
        self,
        node_executor: NodeExecutor | None = None,
        checkpoint_manager: CheckpointManager | None = None,
        retry_config: RetryConfig | None = None,
        timeout_config: TimeoutConfig | None = None,
        policy_engine: Any | None = None,
        model_router: Any | None = None,
        finalizer: Any | None = None,
    ):
        # 核心组件
        self.queue = TaskQueue()
        self.worker_pool = WorkerPool()
        self.router = Router(self.worker_pool)
        self.retry_policy = RetryPolicy(retry_config)
        self.timeout_policy = TimeoutPolicy(timeout_config)

        # 可选集成
        self.policy_engine = policy_engine
        self.model_router = model_router

        # 执行引擎
        from app.runtime.execution_engine.node_executor import default_node_executor
        self._node_executor = node_executor or default_node_executor
        self._adapter = LangGraphAdapter(
            node_executor=self._node_executor,
            checkpoint_manager=checkpoint_manager,
        )

        # P3: 终态落库器（None 时由 bootstrap / submitter 注入）
        self._finalizer = finalizer

        # 运行时状态
        self._running = False
        self._loop_task: asyncio.Task | None = None
        self._results: dict[str, ScheduleResult] = {}
        self._result_events: dict[str, asyncio.Event] = {}

    # ---- P2: 依赖注入配置 ----

    def configure(
        self,
        *,
        node_executor: NodeExecutor | None = None,
        adapter: LangGraphAdapter | None = None,
        checkpoint_manager: CheckpointManager | None = None,
        finalizer: Any | None = None,
    ) -> None:
        """由 bootstrap 注入真实依赖（不切流，仅替换执行组件）。

        - node_executor: 装配好的 NodeExecutor（真实 LLM/工具/评估）
        - adapter: 装配好的 LangGraphAdapter（带原生 checkpointer）
        - checkpoint_manager: 既有轻量快照管理器（兼容保留）
        """
        if node_executor is not None:
            self._node_executor = node_executor
        if adapter is not None:
            self._adapter = adapter
        elif node_executor is not None or checkpoint_manager is not None:
            # 仅替换 node_executor 时保持原 adapter 的其它依赖（checkpointer 等）
            self._adapter = LangGraphAdapter(
                node_executor=self._node_executor,
                checkpoint_manager=checkpoint_manager,
                interrupt_handler=getattr(self._adapter, "interrupts", None),
                checkpointer_adapter=getattr(self._adapter, "checkpointer_adapter", None),
            )
        if finalizer is not None:
            self._finalizer = finalizer
        logger.info(
            "Scheduler.configure: node_executor=%s adapter=%s finalizer=%s",
            type(self._node_executor).__name__,
            type(self._adapter).__name__,
            type(self._finalizer).__name__ if self._finalizer is not None else None,
        )

    # ---- 注册 Worker ----

    async def register_worker(self, worker_id: str, capabilities: list[Capability]) -> None:
        """注册一个 Worker"""
        worker = WorkerInfo(
            worker_id=worker_id,
            capabilities=capabilities,
            status="idle",
        )
        await self.worker_pool.register(worker)
        await self._emit(EventType.TASK_CREATED, "", {
            "action": "worker_registered",
            "worker_id": worker_id,
            "capabilities": capabilities,
        }, "scheduler")

    async def deregister_worker(self, worker_id: str) -> None:
        """注销 Worker"""
        await self.worker_pool.deregister(worker_id)

    async def worker_heartbeat(self, worker_id: str) -> None:
        """Worker 心跳"""
        await self.worker_pool.heartbeat(worker_id)

    # ---- 提交任务 ----

    async def submit(self, task: ScheduledTask) -> str:
        """提交任务到调度队列"""
        if not task.task_id:
            task.task_id = str(uuid.uuid4())
        task.status = TaskStatus.QUEUED
        task.dispatched_at = datetime.now(timezone.utc)

        await self.queue.enqueue(task)
        await self._emit(EventType.TASK_CREATED, task.task_id, {
            "capability": task.capability,
            "priority": task.priority,
        }, "scheduler")

        logger.info(f"Task {task.task_id} queued (capability={task.capability}, priority={task.priority})")
        return task.task_id

    async def submit_spec(
        self,
        workflow_spec: WorkflowSpec,
        capability: Capability,
        priority: int = 5,
        metadata: dict | None = None,
    ) -> str:
        """快捷方法: 直接提交 WorkflowSpec"""
        task_id = str(uuid.uuid4())
        task = ScheduledTask(
            task_id=task_id,
            capability=capability,
            workflow_spec=workflow_spec,
            priority=priority,
            metadata=metadata or {},
        )
        return await self.submit(task)

    async def submit_agent_task(
        self,
        task_id: str,
        agent_id: str,
        capability: Capability = "agent",
        priority: int = 5,
        metadata: dict | None = None,
        *,
        workflow_spec: WorkflowSpec | None = None,
    ) -> str:
        """提交 Agent 任务（统一经 LangGraph 执行）。

        task_id 即数据库 tasks.id；调度循环把任务分发到 `_execute_workflow`，
        agent 分支按 metadata 构造/携带 WorkflowSpec 后驱动 LangGraph 图，
        终态由 TaskFinalizer 落库。
        """
        if not task_id or not agent_id:
            raise ValueError("submit_agent_task requires task_id and agent_id")
        merged = dict(metadata or {})
        merged["mode"] = "agent"
        merged["agent_id"] = str(agent_id)
        task = ScheduledTask(
            task_id=str(task_id),
            capability=capability,
            workflow_spec=workflow_spec,
            priority=priority,
            metadata=merged,
        )
        return await self.submit(task)

    # ---- 等待结果 ----

    async def wait_for(self, task_id: str, timeout: float | None = None) -> Optional[ScheduleResult]:
        """阻塞等待任务完成（已完成的任务立即返回）"""
        # 如果结果已存在，直接返回
        if task_id in self._results:
            return self._results.pop(task_id)

        if task_id not in self._result_events:
            self._result_events[task_id] = asyncio.Event()

        try:
            await asyncio.wait_for(self._result_events[task_id].wait(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

        return self._results.pop(task_id, None)

    # ---- 调度循环 ----

    async def start(self) -> None:
        """启动调度循环"""
        if self._running:
            return
        self._running = True
        self._loop_task = asyncio.create_task(self._scheduler_loop())
        logger.info("Scheduler started")

    async def stop(self) -> None:
        """停止调度循环"""
        self._running = False
        if self._loop_task:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None
        logger.info("Scheduler stopped")

    async def _scheduler_loop(self) -> None:
        """主调度循环"""
        while self._running:
            try:
                task = await self.queue.dequeue()
                if task is None:
                    # 无任务，短暂等待
                    await asyncio.sleep(0.1)
                    continue

                await self._dispatch(task)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Scheduler loop error: {e}")

    async def _dispatch(self, task: ScheduledTask) -> None:
        """分发单个任务: route → execute → handle result"""
        await self._emit(EventType.TASK_STARTED, task.task_id, {
            "capability": task.capability,
            "priority": task.priority,
        }, "scheduler")

        # 0. 策略引擎检查（可选）
        if self.policy_engine:
            try:
                policy_result = await self.policy_engine.check(task)
                if not policy_result.get("allowed", True):
                    logger.warning("Task %s blocked by policy: %s", task.task_id, policy_result.get("reason", "unknown"))
                    task.status = TaskStatus.CANCELLED
                    await self.queue.cancel(task.task_id)
                    return
            except Exception as e:
                logger.exception("Policy engine check failed for task %s: %s", task.task_id, e)

        # 1. 路由到 Worker（可选使用 model_router）
        worker = None
        if self.model_router:
            try:
                worker = await self.model_router.route(task.capability, task.metadata)
            except Exception as e:
                logger.exception("Model router failed for task %s: %s", task.task_id, e)
        
        if worker is None:
            worker = await self.router.route(task.capability)
        
        if worker is None:
            # 没有可用 Worker，放回队列（加延迟防止 tight loop）
            await self._emit(EventType.TASK_PAUSED, task.task_id, {
                "reason": f"no worker available for capability={task.capability}",
            }, "scheduler")
            task.status = TaskStatus.QUEUED
            await self.queue.enqueue(task)
            await asyncio.sleep(0.1)  # 避免立即重新出队
            return

        # 2. 获取 Worker 资源
        acquired = await self.worker_pool.acquire(worker.worker_id)
        if not acquired:
            task.status = TaskStatus.QUEUED
            await self.queue.enqueue(task)
            return

        task.assigned_worker_id = worker.worker_id
        task.status = TaskStatus.DISPATCHED
        await self._emit(EventType.TASK_STARTED, task.task_id, {
            "worker_id": worker.worker_id,
        }, "scheduler")

        # 3. 执行
        task.started_at = datetime.now(timezone.utc)

        try:
            result = await self._execute_with_retry(task)
        finally:
            await self.worker_pool.release(worker.worker_id)

        # 4. 记录结果
        task.completed_at = datetime.now(timezone.utc)
        self._results[task.task_id] = result
        is_agent = (task.metadata or {}).get("mode") == "agent"
        # agent 模式：终态落库 / SSE 由 TaskFinalizer 在 _execute_workflow 内完成；
        # 这里只释放并发占位、通知等待者
        if is_agent:
            if result.status != TaskStatus.COMPLETED:
                # 超时 / 节点外异常：_execute_workflow 内部未能落终态，这里兜底
                try:
                    await self._get_finalizer().finalize_failure(
                        task.task_id,
                        RuntimeError(result.error or f"scheduler status={result.status.value}"),
                        None,
                    )
                except Exception:
                    logger.warning("finalize_failure fallback failed: task=%s", task.task_id, exc_info=True)
            _release_agent_slot(task.task_id)

        # 5. 通知等待者
        if task.task_id in self._result_events:
            self._result_events[task.task_id].set()

        if is_agent:
            return

        # 6. 终态事件（纯工作流任务）
        if result.status == TaskStatus.COMPLETED:
            await self._emit(EventType.TASK_COMPLETED, task.task_id, {
                "duration": result.duration,
                "worker_id": worker.worker_id,
            }, "scheduler")
        else:
            await self._emit(EventType.TASK_FAILED, task.task_id, {
                "error": result.error,
                "retry_count": result.retry_count,
                "worker_id": worker.worker_id,
            }, "scheduler")

    async def _execute_with_retry(self, task: ScheduledTask) -> ScheduleResult:
        """执行任务，带重试"""
        start = datetime.now(timezone.utc)
        attempt = 0

        while True:
            attempt += 1
            task.status = TaskStatus.RUNNING if attempt == 1 else TaskStatus.RETRYING

            # 带超时执行
            result_or_none, timed_out, error = await self.timeout_policy.with_timeout(
                self._execute_workflow,
                task.capability,
                task,
            )

            duration = (datetime.now(timezone.utc) - start).total_seconds()

            if timed_out:
                error_msg = f"timeout after {self.timeout_policy.timeout_seconds(task.capability)}s"
                if (not (task.metadata or {}).get("retry_disabled")
                        and self.timeout_policy.timeout_action == "retry"
                        and self.retry_policy.should_retry("timeout", attempt)):
                    await self.retry_policy.backoff(attempt, "timeout")
                    task.retry_count = attempt
                    continue
                task.status = TaskStatus.TIMED_OUT
                return ScheduleResult(
                    task_id=task.task_id,
                    status=TaskStatus.TIMED_OUT,
                    worker_id=task.assigned_worker_id,
                    error=error_msg,
                    duration=duration,
                    retry_count=task.retry_count,
                )

            if error is not None:
                error_str = _describe_error(error)
                if not (task.metadata or {}).get("retry_disabled") and self.retry_policy.should_retry(error_str, attempt):
                    await self.retry_policy.backoff(attempt, error_str)
                    task.retry_count = attempt
                    continue
                task.status = TaskStatus.FAILED
                return ScheduleResult(
                    task_id=task.task_id,
                    status=TaskStatus.FAILED,
                    worker_id=task.assigned_worker_id,
                    error=error_str,
                    duration=duration,
                    retry_count=task.retry_count,
                )

            # 成功
            task.status = TaskStatus.COMPLETED
            return ScheduleResult(
                task_id=task.task_id,
                status=TaskStatus.COMPLETED,
                worker_id=task.assigned_worker_id,
                output=result_or_none or {},
                duration=duration,
                retry_count=task.retry_count,
            )

    # ── P3: 统一执行（LangGraph 唯一引擎） ──

    def _get_finalizer(self):
        """终态落库器（由 bootstrap 注入；缺席时懒构造，测试无 DB 时为 no-op）。"""
        if getattr(self, "_finalizer", None) is not None:
            return self._finalizer
        from app.services.task_submitter import get_task_finalizer
        self._finalizer = get_task_finalizer()
        return self._finalizer

    async def _execute_workflow(self, task: ScheduledTask) -> dict:
        """执行任务：agent 任务与纯工作流都走 LangGraph（不再有第二条执行路径）。

        - agent 模式（metadata.mode == "agent"）：构造 Agent 工作流并驱动图，
          现场把流事件旁路成旧的 lowercase SSE（agent_thinking / tool_call_* /
          token_usage / evaluation_completed 等）；终态由 TaskFinalizer 落库。
        - 纯工作流模式：保持原协议（workflow_spec → astream → 末事件 error 抛错）。
        """
        meta = task.metadata or {}
        is_agent = meta.get("mode") == "agent"

        if is_agent and task.workflow_spec is None:
            agent = await self._resolve_agent(task, meta)
            if agent is None:
                return await self._fail_agent_task(
                    task, f"Agent not found: {meta.get('agent_id')}",
                )
            from app.services.agent_workflow import build_agent_workflow_spec
            task.workflow_spec = await build_agent_workflow_spec(
                agent, self._task_proxy(task, meta),
                require_approval=bool(meta.get("require_approval")),
            )

        if task.workflow_spec is None:
            raise ValueError(f"Task {task.task_id} has no workflow_spec")

        graph = self._adapter.build(task.workflow_spec)
        state = create_default_state(task_id=task.task_id)
        state["metadata"] = {
            "agent_id": str(meta.get("agent_id", "") or ""),
            "agent_name": str(meta.get("agent_name", "") or ""),
            "agent_role": str(meta.get("agent_role", "") or ""),
            "agent_model": str(meta.get("agent_model", "") or ""),
            "source": str(meta.get("source", "api") or "api"),
        }
        if meta.get("goal"):
            state["current_goal"] = str(meta["goal"])
        if meta.get("initial_messages"):
            state["messages"] = list(meta["initial_messages"])

        finalizer = self._get_finalizer()
        last: Optional[dict[str, Any]] = None
        interrupted_info: Optional[dict[str, Any]] = None
        try:
            async for evt in self._adapter.astream(graph, state, task.task_id):
                last = evt
                if is_agent:
                    interrupted_info = await self._relay_agent_event(task, evt, interrupted_info)
        except Exception as e:
            if is_agent:
                await finalizer.finalize_failure(task.task_id, e, (last or {}).get("state"))
            raise

        if last is None:
            err = RuntimeError(f"Workflow produced no events for task {task.task_id}")
            if is_agent:
                await finalizer.finalize_failure(task.task_id, err, None)
            raise err

        final_state = last.get("state", {}) or {}
        event = last.get("event")

        if is_agent:
            if event == "interrupted":
                await finalizer.on_interrupted(
                    task.task_id, final_state, interrupted_info or {},
                )
                return final_state
            if event == "rejected":
                await finalizer.on_rejected(task.task_id, final_state, last.get("reason", ""))
                return final_state
            if event == "completed":
                await finalizer.finalize_success(task.task_id, final_state)
                return final_state
            err = RuntimeError(
                f"Workflow failed for task {task.task_id}: "
                f"{(final_state.get('metadata') or {}).get('error', 'node error')}"
            )
            await finalizer.finalize_failure(task.task_id, err, final_state)
            raise err

        # 纯工作流（非 agent）
        if event == "error":
            raise RuntimeError(
                f"Workflow failed for task {task.task_id}: "
                f"{(final_state.get('metadata') or {}).get('error', 'node error')}"
            )
        return final_state

    # ── P3: agent 模式辅助 ──

    async def _resolve_agent(self, task: ScheduledTask, meta: dict) -> Any:
        """按 metadata.agent_id 从 DB 取 Agent（独立短会话）。"""
        from app.database import async_session_factory
        from app.models.agent import Agent

        agent_id = meta.get("agent_id")
        if not agent_id:
            return None
        try:
            uid = uuid.UUID(str(agent_id))
        except (ValueError, TypeError):
            return None
        try:
            async with async_session_factory() as db:
                return (await db.execute(select(Agent).where(Agent.id == uid))).scalar_one_or_none()
        except Exception:
            logger.warning("resolve agent failed: task=%s agent=%s", task.task_id, agent_id, exc_info=True)
            return None

    @staticmethod
    def _task_proxy(task: ScheduledTask, meta: dict) -> Any:
        """给 build_agent_workflow_spec 的最小 Task 视图。"""
        from types import SimpleNamespace

        return SimpleNamespace(
            id=task.task_id,
            name=(meta.get("task_name") or f"task-{str(task.task_id)[:8]}"),
            title=meta.get("task_title", "") or "",
            goal_description=meta.get("goal", "") or "",
            project_id=meta.get("project_id"),
            _approval_message=meta.get("approval_message", "") or "",
        )

    async def _fail_agent_task(self, task: ScheduledTask, message: str) -> dict:
        """agent 无法解析等早期失败：落库 failed 并抛错（交给重试/失败处理）。"""
        err = RuntimeError(message)
        try:
            await self._get_finalizer().finalize_failure(task.task_id, err, None)
        except Exception:
            logger.warning("finalize_failure failed for %s", task.task_id, exc_info=True)
        raise err

    async def _relay_agent_event(
        self,
        task: ScheduledTask,
        evt: dict[str, Any],
        interrupted: Optional[dict[str, Any]],
    ) -> Optional[dict[str, Any]]:
        """把 LangGraph 流事件旁路成旧 AgentExecutor 的 SSE 事件（名称/字段对齐前端）。

        - node_exited 的 state 是当前累积快照：提取 steps / messages / usage 增量
        - interrupted：记录审批信息（终态落库在 _execute_workflow 收口）
        - 所有推送 best-effort，失败不影响图执行
        """
        try:
            from app.core.sse_manager import sse_manager

            async def _sse(name: str, data: dict) -> None:
                try:
                    await sse_manager.publish(name, data, task.task_id)
                except Exception:
                    pass

            event = evt.get("event")
            state = evt.get("state") or {}
            meta = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}

            if event == "node_exited":
                node_id = evt.get("node_id", "")
                steps = state.get("steps") or []
                step = steps[-1] if steps else None
                outcome = (step or {}).get("outcome", "success")
                # 推理起点：LLM 节点开始前
                if node_id == "think":
                    agent_name = meta.get("agent_name") or (task.metadata or {}).get("agent_name", "")
                    await _sse("agent_thinking", {
                        "task_id": task.task_id,
                        "message": f"{agent_name or 'Agent'} 正在分析任务...",
                    })
                # token 用量：每个 LLM 节点完成即上报累计值（旧实现为一次汇总，前端只做展示）
                if node_id in ("think", "respond"):
                    await _sse("token_usage", {
                        "task_id": task.task_id,
                        "usage": {
                            "total_tokens": int(state.get("total_tokens", 0) or 0),
                            "llm_call_count": int(state.get("llm_call_count", 0) or 0),
                        },
                        "cost": float(state.get("total_cost", 0.0) or 0.0),
                    })
                if node_id == "act":
                    tool_calls = meta.get("last_tool_calls") if isinstance(meta, dict) else None
                    tool_msgs = [
                        m for m in (state.get("messages") or [])
                        if isinstance(m, dict) and m.get("role") == "tool"
                    ]
                    recent = tool_msgs[-max(1, len(tool_calls or [])):] if tool_calls else tool_msgs[-1:]
                    for m in recent:
                        await _sse("tool_call_result", {
                            "task_id": task.task_id,
                            "tool_name": m.get("tool_name") or m.get("name", ""),
                            "status": m.get("status", "completed"),
                            "output_preview": str(m.get("content", ""))[:200],
                            "error": None if m.get("status") == "completed" else str(m.get("content", ""))[:200],
                            "duration_ms": int(m.get("duration_ms", 0) or 0),
                        })
                if node_id == "evaluate":
                    evaluation = meta.get("evaluation") if isinstance(meta, dict) else None
                    if isinstance(evaluation, dict):
                        await _sse("evaluation_completed", {
                            "task_id": task.task_id,
                            "node_id": node_id,
                            "overall_score": evaluation.get("overall_score"),
                            "passed": evaluation.get("passed"),
                            "issues_count": len(evaluation.get("issues") or []),
                            "critical_count": len(evaluation.get("critical_issues") or []),
                        })
                if outcome == "error":
                    logger.warning(
                        "Agent task %s node %s outcome=error detail=%s",
                        task.task_id, node_id, (step or {}).get("detail", ""),
                    )

            elif event == "interrupted":
                info = dict(evt.get("interrupt") or {})
                info.setdefault("node_id", evt.get("node_id", ""))
                info.setdefault("message", evt.get("message", ""))
                info["interrupt_id"] = evt.get("interrupt_id", "")
                interrupted = info

            elif event == "rejected":
                interrupted = None

            return interrupted
        except Exception:
            return interrupted

    # ---- 事件发布 ----

    async def _emit(
        self,
        event_type: EventType,
        task_id: str,
        payload: dict,
        produced_by: str = "scheduler",
    ) -> None:
        """发布事件到 EventBus"""
        try:
            await event_bus.publish(Event(
                type=event_type,
                task_id=task_id,
                payload=payload,
                produced_by=produced_by,
            ))
        except Exception as e:
            logger.debug("Event publish failed (non-critical): %s", e)  # 事件发布失败不影响调度

    # ---- 查询 ----

    async def cancel_task(self, task_id: str) -> bool:
        """取消任务"""
        return await self.queue.cancel(task_id)

    async def task_status(self, task_id: str) -> Optional[TaskStatus]:
        return await self.queue.status(task_id)

    async def get_result(self, task_id: str) -> Optional[ScheduleResult]:
        return self._results.get(task_id)

    @property
    async def queue_size(self) -> int:
        return await self.queue.size

    @property
    async def worker_count(self) -> int:
        return await self.worker_pool.size

    async def stats(self) -> dict[str, Any]:
        """调度器统计信息"""
        return {
            "queue_size": await self.queue.size,
            "queue_total": await self.queue.total,
            "worker_count": await self.worker_pool.size,
            "available_workers": len(await self.worker_pool.list_available()),
            "capabilities": list(await self.router.capabilities()),
            "running": self._running,
        }


# 全局默认调度器
default_scheduler = Scheduler()
