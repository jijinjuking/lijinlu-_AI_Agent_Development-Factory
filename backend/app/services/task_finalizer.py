"""
TaskFinalizer — 任务终态落库 + SSE 广播（P3）

LangGraph 执行链路（Scheduler / TaskSubmitter / 审批恢复）结束后，统一由本类完成
「任务终态」收口，替代旧 AgentExecutor 里的落库与事件逻辑：

落库（每个方法独立短会话，session_factory）：
- tasks：status / kanban_column / started_at / completed_at / duration / token_usage / cost / state_json
- artifacts：ArtifactStore.save(task_id, "test_result", 最终回答)
- evaluation_records：优先复用 state.metadata.evaluation（EVALUATION 节点已落库），
  否则调用 SelfEvaluator 补一条 TASK 级评估
- agents：按 tasks 表重算统计（total_tasks / completed_tasks / failed_tasks / ...），
  status 回写 idle / error
- events：生命周期事件（TASK_STARTED / TASK_PAUSED / TASK_RESUMED / TASK_COMPLETED /
  TASK_FAILED / TASK_CANCELLED）写入 events 表（时间线 / Replay 数据源）

SSE（与旧 AgentExecutor 完全相同的 lowercase 事件名，前端 kanbanStore 直接消费）：
- task_started / agent_thinking / token_usage / task_completed / task_failed /
  task_cancelled / evaluation_completed / task_paused（审批等待，新增）

约定：
- 所有 SSE / events 写入失败都不向上抛（终态落库优先）
- 若 session_factory 为 None（纯单测未装配 DB），全部方法降级为 no-op
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from sqlalchemy import case, func, select

logger = logging.getLogger("ai_runtime_os.task_finalizer")


# ═══════════════════════════════════════════
# 辅助
# ═══════════════════════════════════════════

def _to_uuid(value: Any) -> Optional[uuid.UUID]:
    if value is None or value == "":
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def _json_safe(obj: Any) -> Any:
    """递归转成 JSON 可序列化结构（state 来自 LangGraph，可能含枚举 / 自定义对象）。"""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_json_safe(v) for v in obj]
    return str(obj)


def _elapsed_ms(task: Any) -> int:
    """耗时 ms（SQLite 读回 naive datetime 按 UTC 处理）；保证至少 1ms。"""
    if not getattr(task, "started_at", None):
        return max(1, int(getattr(task, "duration", 0) or 0))
    start = task.started_at
    end = task.completed_at or datetime.now(timezone.utc)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return max(1, int((end - start).total_seconds() * 1000))


def _format_error(exc: BaseException) -> str:
    msg = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {msg}" if msg else name


def _last_assistant_text(state: dict[str, Any]) -> str:
    for m in reversed(state.get("messages") or []):
        if isinstance(m, dict) and m.get("role") == "assistant" and (m.get("content") or "").strip():
            return str(m["content"])
    return "Task completed"


def _append_step(state: dict[str, Any], node: str, outcome: str, detail: str = "") -> None:
    steps = state.get("steps")
    if not isinstance(steps, list):
        steps = []
        state["steps"] = steps
    steps.append({"node": node, "outcome": outcome, "detail": detail})


def add_event_row(
    db: Any,
    task_id: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
    produced_by: str = "task_finalizer",
) -> None:
    """向 events 表追加一行（调用方负责 commit）。"""
    from app.models.event import Event as EventRow

    db.add(EventRow(
        task_id=_to_uuid(task_id),
        event_type=event_type,
        event_payload=_json_safe(payload or {}),
        produced_by=produced_by,
    ))


async def refresh_agent_stats(db: Any, agent_id: Any) -> None:
    """按 tasks 表重算 Agent 冗余统计（幂等）。"""
    from app.models.agent import Agent
    from app.models.task import Task

    uid = _to_uuid(agent_id)
    if uid is None:
        return
    agent = (await db.execute(select(Agent).where(Agent.id == uid))).scalar_one_or_none()
    if agent is None:
        return
    row = (await db.execute(
        select(
            func.coalesce(func.sum(case((Task.status.in_(("completed", "failed")), 1), else_=0)), 0),
            func.coalesce(func.sum(case((Task.status == "completed", 1), else_=0)), 0),
            func.coalesce(func.sum(case((Task.status == "failed", 1), else_=0)), 0),
            func.coalesce(func.avg(case((Task.status == "completed", Task.duration))), 0),
            func.coalesce(func.sum(case((Task.status.in_(("completed", "failed")), Task.token_usage), else_=0)), 0),
            func.coalesce(func.sum(case((Task.status.in_(("completed", "failed")), Task.cost), else_=0)), 0.0),
        ).where(Task.agent_id == uid)
    )).one()
    agent.total_tasks = int(row[0] or 0)
    agent.completed_tasks = int(row[1] or 0)
    agent.failed_tasks = int(row[2] or 0)
    agent.avg_duration = int(row[3] or 0)
    agent.total_tokens = int(row[4] or 0)
    agent.total_cost = float(row[5] or 0.0)


class TaskFinalizer:
    """任务终态落库 + SSE 广播。"""

    def __init__(self, session_factory: Optional[Callable[[], Any]] = None):
        self._session_factory = session_factory

    @property
    def enabled(self) -> bool:
        return self._session_factory is not None

    # ── SSE ──

    @staticmethod
    async def _sse(event_type: str, data: dict[str, Any], task_id: str) -> None:
        try:
            from app.core.sse_manager import sse_manager
            await sse_manager.publish(event_type, data, task_id)
        except Exception:
            logger.debug("SSE publish failed: %s", event_type, exc_info=True)

    # ── 载入辅助 ──

    async def _load(self, db: Any, task_id: str):
        from app.models.agent import Agent
        from app.models.task import Task

        uid = _to_uuid(task_id)
        if uid is None:
            return None, None
        task = (await db.execute(select(Task).where(Task.id == uid))).scalar_one_or_none()
        agent = None
        if task is not None and task.agent_id:
            agent = (await db.execute(select(Agent).where(Agent.id == task.agent_id))).scalar_one_or_none()
        return task, agent

    # ═══════════════════════════════════════
    # 生命周期钩子
    # ═══════════════════════════════════════

    async def on_started(self, task_id: str, agent_id: str | None = None) -> None:
        """任务已开始执行：SSE task_started + agent_thinking，events 落库。"""
        if not self.enabled:
            return
        try:
            from app.api._orm import task_to_dict

            async with self._session_factory() as db:
                task, agent = await self._load(db, task_id)
                if task is None:
                    return
                task_dict = task_to_dict(task)
                agent_payload = (
                    {"id": str(agent.id), "name": agent.name, "role": agent.role}
                    if agent else {"id": str(agent_id or ""), "name": task.agent_name or "", "role": ""}
                )
                add_event_row(db, task_id, "TASK_STARTED", {
                    "agent_id": agent_payload["id"], "agent_name": agent_payload["name"],
                })
                await db.commit()

            await self._sse("task_started", {
                "task_id": task_id,
                "task": task_dict,
                "agent": agent_payload,
            }, task_id)
            await self._sse("agent_thinking", {
                "task_id": task_id,
                "message": f"{agent_payload['name'] or 'Agent'} 正在分析任务...",
            }, task_id)
        except Exception:
            logger.warning("TaskFinalizer.on_started failed: task=%s", task_id, exc_info=True)

    async def on_interrupted(self, task_id: str, state: dict[str, Any], info: dict[str, Any] | None = None) -> None:
        """人工审批中断：task 标 waiting_approval（看板 review 列），SSE task_paused。"""
        if not self.enabled:
            return
        info = info or {}
        try:
            from app.api._orm import task_to_dict

            async with self._session_factory() as db:
                task, _agent = await self._load(db, task_id)
                if task is None:
                    return
                now = datetime.now(timezone.utc)
                task.status = "waiting_approval"
                task.kanban_column = "review"
                task.paused_at = now

                st = _json_safe(dict(state or {}))
                st["workflow_status"] = "waiting_approval"
                st["approval_needed"] = True
                meta = st.setdefault("metadata", {})
                if isinstance(meta, dict):
                    meta["approval_needed"] = True
                    meta["approval_node"] = info.get("node_id", "")
                    meta["approval_message"] = info.get("message", "")
                task.state_json = st

                approval = {
                    "node_id": info.get("node_id", ""),
                    "message": info.get("message", ""),
                    "interrupt_id": info.get("interrupt_id", ""),
                    "task_id": task_id,
                }
                add_event_row(db, task_id, "TASK_PAUSED", {"reason": "human_approval", **approval})
                await db.commit()
                task_dict = task_to_dict(task)

            await self._sse("task_paused", {
                "task_id": task_id,
                "task": task_dict,
                "approval": approval,
            }, task_id)
        except Exception:
            logger.warning("TaskFinalizer.on_interrupted failed: task=%s", task_id, exc_info=True)

    async def on_resumed(self, task_id: str, approved: bool, reason: str = "") -> None:
        """审批恢复：task 回到 running（看板 in_progress），events TASK_RESUMED，SSE task_resumed。"""
        if not self.enabled:
            return
        try:
            from app.api._orm import task_to_dict

            async with self._session_factory() as db:
                task, _agent = await self._load(db, task_id)
                if task is None:
                    return
                task.status = "running"
                task.kanban_column = "in_progress"
                task.paused_at = None
                st = dict(task.state_json or {})
                st["workflow_status"] = "running"
                st["approval_needed"] = False
                st["approval_result"] = bool(approved)
                meta = st.setdefault("metadata", {})
                if isinstance(meta, dict):
                    meta["approval_result"] = bool(approved)
                    meta["approval_reason"] = reason or ""
                task.state_json = _json_safe(st)
                add_event_row(db, task_id, "TASK_RESUMED", {
                    "approved": bool(approved), "reason": reason or "",
                })
                await db.commit()
                task_dict = task_to_dict(task)

            await self._sse("task_resumed", {
                "task_id": task_id,
                "task": task_dict,
                "approved": bool(approved),
                "reason": reason or "",
            }, task_id)
        except Exception:
            logger.warning("TaskFinalizer.on_resumed failed: task=%s", task_id, exc_info=True)

    # ═══════════════════════════════════════
    # 终态：成功
    # ═══════════════════════════════════════

    async def _save_terminal_checkpoint(self, task_id: str, state: dict[str, Any]) -> None:
        """终态收敛后补写一个原生 checkpoint（fork 最新并覆写 channel；失败不影响主流程）。"""
        if not self._session_factory or not state:
            return
        try:
            from app.runtime.execution_engine.native_checkpoint_store import NativeCheckpointStore
            store = NativeCheckpointStore(self._session_factory)
            await store.save_checkpoint(task_id, values=dict(state))
        except Exception:
            logger.debug("terminal native checkpoint skipped: task=%s", task_id, exc_info=True)

    async def finalize_success(self, task_id: str, state: dict[str, Any]) -> Optional[dict[str, Any]]:
        """任务完成：产物 + state_json + 评估 + Agent 统计 + events + SSE。"""
        if not self.enabled:
            return None
        try:
            from app.api._orm import task_to_dict
            from app.runtime.artifact_store import ArtifactStore
            from app.models.evaluation import EvaluationRecord
            from sqlalchemy import delete as sa_delete
            from app.runtime.evaluation.models import EvaluationContext, EvaluationScope

            state = _json_safe(dict(state or {}))
            result_text = _last_assistant_text(state)
            tokens = int(state.get("total_tokens", 0) or 0)
            cost = float(state.get("total_cost", 0.0) or 0.0)

            async with self._session_factory() as db:
                task, agent = await self._load(db, task_id)
                if task is None:
                    logger.warning("finalize_success: task not found %s", task_id)
                    return None

                now = datetime.now(timezone.utc)
                # 1. 产物（state 只存引用）
                artifact_id = ""
                try:
                    artifact_id = await ArtifactStore(db).save(
                        task_id=task_id,
                        artifact_type="test_result",
                        content=result_text,
                        metadata={
                            "agent_name": task.agent_name or (agent.name if agent else ""),
                            "agent_role": agent.role if agent else "",
                        },
                    )
                except Exception:
                    logger.warning("finalize_success: artifact save failed task=%s", task_id, exc_info=True)
                    await db.rollback()

                # 2. 任务终态
                task.status = "completed"
                task.kanban_column = "done"
                task.completed_at = now
                task.duration = _elapsed_ms(task)
                task.token_usage = tokens
                task.cost = cost

                # 3. state_json 收敛
                st = state
                st["task_id"] = task_id
                st["workflow_status"] = "completed"
                st["current_node"] = "done"
                st["approval_needed"] = False
                st["total_tokens"] = tokens
                st["total_cost"] = cost
                if artifact_id:
                    refs = list(st.get("artifact_refs") or [])
                    if artifact_id not in refs:
                        refs.append(artifact_id)
                    st["artifact_refs"] = refs
                _append_step(st, "executor", "completed", result_text[:200])
                meta = st.setdefault("metadata", {})
                if isinstance(meta, dict):
                    meta["duration_ms"] = task.duration
                    meta["token_usage"] = tokens
                    meta["cost_usd"] = cost
                task.state_json = st

                # 4. 评估：优先复用 EVALUATION 节点已落库结果，否则补评估
                eval_payload: dict[str, Any] | None = None
                summary = (st.get("metadata") or {}).get("evaluation") if isinstance(st.get("metadata"), dict) else None
                if isinstance(summary, dict) and summary.get("overall_score") is not None:
                    rec_id = summary.get("evaluation_id", "")
                    if not rec_id:
                        try:
                            rows = (await db.execute(
                                select(EvaluationRecord.id)
                                .where(EvaluationRecord.task_id == task_id)
                                .order_by(EvaluationRecord.created_at.desc())
                                .limit(1)
                            )).scalars().all()
                            rec_id = str(rows[0]) if rows else ""
                        except Exception:
                            rec_id = ""
                    eval_payload = {
                        "evaluation_id": rec_id,
                        "overall_score": summary.get("overall_score"),
                        "passed": summary.get("passed"),
                        "issues_count": len(summary.get("issues") or []),
                        "critical_count": len(summary.get("critical_issues") or []),
                    }
                else:
                    eval_payload = await self._run_evaluation(
                        db, task_id, task, agent, result_text, tokens, 0,
                        error=False,
                    )

                # 5. Agent 统计
                if agent is not None:
                    await refresh_agent_stats(db, agent.id)
                    agent.status = "idle"

                # 6. events
                add_event_row(db, task_id, "TASK_COMPLETED", {
                    "duration_ms": task.duration,
                    "token_usage": tokens,
                    "cost": cost,
                    "artifact_id": artifact_id,
                })
                await db.commit()
                completed_dict = task_to_dict(task)

            # 6.5 原生 checkpoint：把收敛后的终态写成一个原生 checkpoint（回放/恢复看到终态）
            await self._save_terminal_checkpoint(task_id, st)

            # 7. SSE（旧 AgentExecutor 事件序列：token_usage → task_completed → evaluation_completed）
            await self._sse("token_usage", {
                "task_id": task_id,
                "usage": {"total_tokens": tokens},
                "cost": cost,
            }, task_id)
            await self._sse("task_completed", {
                "task_id": task_id,
                "task": completed_dict,
                "result_preview": result_text[:200],
                "artifact_id": artifact_id,
                "duration_ms": completed_dict.get("duration", 0),
                "token_usage": tokens,
                "cost": cost,
            }, task_id)
            if eval_payload:
                await self._sse("evaluation_completed", {
                    "task_id": task_id,
                    **eval_payload,
                }, task_id)

            return {"status": "completed", "task": completed_dict, "artifact_id": artifact_id}
        except Exception:
            logger.exception("finalize_success failed task=%s", task_id)
            return None

    # ═══════════════════════════════════════
    # 终态：失败 / 拒绝 / 取消
    # ═══════════════════════════════════════

    async def finalize_failure(
        self,
        task_id: str,
        error: Any,
        state: dict[str, Any] | None = None,
        *,
        agent_status: str = "error",
    ) -> Optional[dict[str, Any]]:
        """任务失败：state → failed，task failed / failed 列，Agent 统计，events，SSE task_failed。"""
        if not self.enabled:
            return None
        error_str = error if isinstance(error, str) else _format_error(error if isinstance(error, BaseException) else Exception(str(error)))
        error_type = type(error).__name__ if isinstance(error, BaseException) else "Error"
        try:
            from app.api._orm import task_to_dict

            async with self._session_factory() as db:
                task, agent = await self._load(db, task_id)
                if task is None:
                    logger.warning("finalize_failure: task not found %s", task_id)
                    return None

                now = datetime.now(timezone.utc)
                st = _json_safe(dict(state or task.state_json or {}))
                st["workflow_status"] = "failed"
                st["current_node"] = "error"
                st["error_count"] = int(st.get("error_count", 0) or 0) + 1
                _append_step(st, "executor", "failed", error_str[:200])
                meta = st.setdefault("metadata", {})
                if isinstance(meta, dict):
                    meta["last_error"] = error_str
                    meta["error_type"] = error_type
                task.state_json = st

                task.status = "failed"
                task.kanban_column = "failed"
                task.completed_at = now
                task.duration = _elapsed_ms(task)

                eval_payload = await self._run_evaluation(
                    db, task_id, task, agent,
                    output_text="", tokens=int(task.token_usage or 0), errors=1,
                    error=True, error_message=error_str,
                )

                if agent is not None:
                    await refresh_agent_stats(db, agent.id)
                    agent.status = agent_status

                add_event_row(db, task_id, "TASK_FAILED", {
                    "error": error_str, "error_type": error_type,
                })
                await db.commit()
                failed_dict = task_to_dict(task)

            await self._sse("task_failed", {
                "task_id": task_id,
                "task": failed_dict,
                "error": error_str,
                "error_type": error_type,
            }, task_id)
            if eval_payload:
                await self._sse("evaluation_completed", {"task_id": task_id, **eval_payload}, task_id)
            return {"status": "failed", "task": failed_dict, "error": error_str}
        except Exception:
            logger.exception("finalize_failure failed task=%s", task_id)
            return None

    async def on_rejected(self, task_id: str, state: dict[str, Any], reason: str = "") -> Optional[dict[str, Any]]:
        """审批被拒绝：task cancelled（看板 failed 列），events TASK_CANCELLED，SSE task_cancelled。"""
        if not self.enabled:
            return None
        try:
            from app.api._orm import task_to_dict

            async with self._session_factory() as db:
                task, agent = await self._load(db, task_id)
                if task is None:
                    return None
                now = datetime.now(timezone.utc)
                st = _json_safe(dict(state or task.state_json or {}))
                st["workflow_status"] = "rejected"
                st["approval_needed"] = False
                st["approval_result"] = False
                meta = st.setdefault("metadata", {})
                if isinstance(meta, dict):
                    meta["rejected_reason"] = reason
                _append_step(st, "approval", "rejected", (reason or "rejected")[:200])
                task.state_json = st
                task.status = "cancelled"
                task.kanban_column = "failed"
                task.completed_at = now
                task.duration = _elapsed_ms(task)

                if agent is not None:
                    await refresh_agent_stats(db, agent.id)
                    agent.status = "idle"

                add_event_row(db, task_id, "TASK_CANCELLED", {
                    "reason": reason or "rejected", "status": "rejected",
                })
                await db.commit()
                failed_dict = task_to_dict(task)

            await self._sse("task_cancelled", {
                "task_id": task_id,
                "task": failed_dict,
                "reason": reason or "rejected",
            }, task_id)
            return {"status": "cancelled", "task": failed_dict, "reason": reason}
        except Exception:
            logger.exception("on_rejected failed task=%s", task_id)
            return None

    # ═══════════════════════════════════════
    # 评估
    # ═══════════════════════════════════════

    async def _run_evaluation(
        self,
        db: Any,
        task_id: str,
        task: Any,
        agent: Any,
        output_text: str,
        tokens: int,
        errors: int,
        *,
        error: bool = False,
        error_message: str = "",
    ) -> Optional[dict[str, Any]]:
        """SelfEvaluator → evaluation_records（失败不影响主流程）。"""
        try:
            from app.models.evaluation import EvaluationRecord
            from app.runtime.evaluation import SelfEvaluator, EvaluatorConfig
            from app.runtime.evaluation.models import EvaluationContext, EvaluationScope

            agent_name = (agent.name if agent else "") or getattr(task, "agent_name", "") or ""
            ctx = EvaluationContext(
                task_id=task_id,
                agent_name=agent_name,
                goal_description=getattr(task, "goal_description", "") or getattr(task, "name", "") or "",
                output_text=output_text or "",
                tokens_used=tokens,
                error_count=errors,
                execution_time_ms=float(getattr(task, "duration", 0) or 0),
            )
            evaluator = SelfEvaluator(EvaluatorConfig())
            result = await evaluator.evaluate(
                task_id=task_id,
                ctx=ctx,
                scope=EvaluationScope.TASK,
                agent_name=agent_name,
            )
            record = EvaluationRecord.from_evaluation_result(result, task_id=task_id, agent_name=agent_name)
            record.agent_id = str(getattr(task, "agent_id", "") or "")
            db.add(record)
            await db.flush()
            return {
                "evaluation_id": str(record.id),
                "overall_score": result.overall_score,
                "passed": result.passed,
                "issues_count": len(getattr(result, "issues", []) or []),
                "critical_count": len(getattr(result, "critical_issues", []) or []),
            }
        except Exception:
            logger.warning("_run_evaluation failed task=%s error=%s", task_id, error, exc_info=True)
            return None
