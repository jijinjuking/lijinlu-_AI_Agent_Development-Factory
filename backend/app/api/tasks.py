"""
AI Runtime OS — Task API（Kanban 看板后端）
提供：Task CRUD + Kanban 列视图 + 任务执行触发 + 取消
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.task import Task
from app.schemas.task import TaskCreate, TaskUpdate
from app.api._orm import task_to_dict, COLUMN_MAP
from app.core.sse_manager import sse_manager
from app.api.auth import get_current_user
from app.models.user import User

logger = logging.getLogger("ai_runtime_os.tasks")
router = APIRouter()

# ── 执行追踪（P4: 并发注册表由 TaskSubmitter 独占管理，此处仅查询/释放） ──
from app.services.task_submitter import (
    MAX_CONCURRENT_EXECUTIONS,
    SubmitError,
    active_executions,
    get_task_submitter,
    release_active,
)


# ========== Kanban 看板专用 ==========

@router.get("/kanban")
async def get_kanban_board(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """返回 KanbanColumn[] 数组，每列包含 type/title/tasks。"""
    result = await db.execute(select(Task))
    tasks = result.scalars().all()

    columns = {
        "todo":          {"id": "col-todo",          "type": "todo",          "title": "待办",   "tasks": []},
        "in_progress":  {"id": "col-in-progress",  "type": "in_progress",  "title": "进行中", "tasks": []},
        "review":        {"id": "col-review",        "type": "review",        "title": "审查中", "tasks": []},
        "done":          {"id": "col-done",          "type": "done",          "title": "已完成", "tasks": []},
        "failed":        {"id": "col-failed",        "type": "failed",        "title": "已失败", "tasks": []},
    }

    for t in tasks:
        d = task_to_dict(t)
        raw_col = t.kanban_column or "todo"
        col_key = COLUMN_MAP.get(raw_col, raw_col)
        col = columns.get(col_key, columns["todo"])
        col["tasks"].append(d)

    return list(columns.values())


@router.get("/executions")
async def list_executions(current_user: User = Depends(get_current_user)):
    """列出当前正在运行的任务。"""
    active = active_executions()
    return {
        "active_count": len(active),
        "max_concurrent": MAX_CONCURRENT_EXECUTIONS,
        "task_ids": list(active.keys()),
    }


# 优先级字符串 → 调度权重（越小越先执行，与 Scheduler 堆排序一致）
PRIORITY_LEVELS: dict[str, int] = {"critical": 1, "high": 3, "medium": 5, "low": 7}


# ========== 普通 CRUD ==========

@router.get("")
async def list_tasks(
    status: str | None = Query(None),
    kanban_column: str | None = Query(None),
    agent_id: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = select(Task)
    if status:
        stmt = stmt.where(Task.status == status)
    if kanban_column:
        stmt = stmt.where(Task.kanban_column == kanban_column)
    if agent_id:
        uid = uuid.UUID(agent_id)
        stmt = stmt.where(Task.agent_id == uid)
    result = await db.execute(stmt)
    return [task_to_dict(t) for t in result.scalars().all()]


@router.get("/{task_id}")
async def get_task(task_id: str, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    uid = uuid.UUID(task_id)
    result = await db.execute(select(Task).where(Task.id == uid))
    t = result.scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    return task_to_dict(t)


@router.post("", status_code=201)
async def create_task(body: TaskCreate, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    agent_id = uuid.UUID(body.agent_id) if body.agent_id else None
    t = Task(
        name=body.name,
        goal_description=body.goal_description or "",
        title=body.title or body.name,
        kanban_column="todo",
        agent_id=agent_id,
        priority=body.priority,
        priority_level=PRIORITY_LEVELS.get(body.priority, 5),
        tags=",".join(body.tags) if body.tags else "",
    )
    if body.acceptance_cases:
        t.state_json = {"metadata": {"acceptance_cases": body.acceptance_cases}}
    if agent_id:
        from app.models.agent import Agent
        ar = await db.execute(select(Agent).where(Agent.id == agent_id))
        agent = ar.scalar_one_or_none()
        if agent:
            t.agent_name = agent.name
    db.add(t)
    await db.commit()
    await db.refresh(t)
    return task_to_dict(t)


@router.put("/{task_id}")
async def update_task(task_id: str, body: TaskUpdate, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    uid = uuid.UUID(task_id)
    result = await db.execute(select(Task).where(Task.id == uid))
    t = result.scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")

    data = body.model_dump(exclude_unset=True)
    # 防御：agent_id 变更时自动查表填充 agent_name（如果调用方未提供）
    auto_agent_name = False
    if "agent_id" in data and data["agent_id"] and "agent_name" not in data:
        auto_agent_name = True
    # 如果调用方显式传了 agent_name=""，也视为需要自动填充
    if "agent_id" in data and data.get("agent_name") == "" and data["agent_id"]:
        auto_agent_name = True

    old_name = t.name
    for k, v in data.items():
        if k == "tags" and isinstance(v, list):
            v = ",".join(v)
        if k == "agent_id" and v:
            v = uuid.UUID(v)
        setattr(t, k, v)

    # 优先级字符串同步调度权重
    if data.get("priority"):
        t.priority_level = PRIORITY_LEVELS.get(data["priority"], 5)
    # 名称变更时同步标题（标题未单独指定且仍等于旧名称）
    if "name" in data and data["name"] and "title" not in data:
        if not t.title or t.title == old_name:
            t.title = data["name"]

    # 自动填充 agent_name
    if auto_agent_name and t.agent_id:
        try:
            from app.models.agent import Agent
            r = await db.execute(select(Agent).where(Agent.id == t.agent_id))
            agent = r.scalar_one_or_none()
            if agent:
                t.agent_name = agent.name
        except Exception:
            pass

    await db.commit()
    await db.refresh(t)
    return task_to_dict(t)


@router.delete("/{task_id}")
async def delete_task(task_id: str, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    uid = uuid.UUID(task_id)
    result = await db.execute(select(Task).where(Task.id == uid))
    t = result.scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    await db.delete(t)
    await db.commit()
    return {"status": "deleted"}


# ========== 任务执行 ==========


def _submitter():
    """按当前进程组件装配 TaskSubmitter（未装配时降级为默认单例）。"""
    return get_task_submitter()


def _to_http(err: SubmitError) -> HTTPException:
    return HTTPException(status_code=err.status_code, detail=err.detail)


@router.post("/{task_id}/execute")
async def execute_task(
    task_id: str,
    body: dict | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """触发 Agent 执行任务。

    唯一执行路径：TaskSubmitter → Scheduler → LangGraph（TaskFinalizer 终态落库）。
    - 404 任务不存在 / 400 未分配 Agent / 409 运行中或已完成 / 429 并发超限
    - 可选 body: {"require_approval": bool, "approval_message": str}
      （true 时在 Agent 回复后插入人工审批节点，任务进入 waiting_approval）
    - 可选 body: {"acceptance_cases": [...], "verification_max_attempts": int,
      "verifier_model": str}（验收闭环：沙箱真实执行 + 断言；verifier_model 为
      验收失败后修正 AI 使用的模型，缺省取 role=verifier 的验证员 Agent 绑定模型）
    """
    payload = body or {}
    try:
        return await _submitter().submit(
            task_id,
            source="api",
            db=db,
            require_approval=bool(payload.get("require_approval")),
            approval_message=payload.get("approval_message"),
            acceptance_cases=payload.get("acceptance_cases"),
            verification_max_attempts=int(payload.get("verification_max_attempts") or 3),
            verifier_model=payload.get("verifier_model"),
        )
    except SubmitError as e:
        raise _to_http(e)


@router.post("/{task_id}/cancel")
async def cancel_task(task_id: str, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """取消正在执行的任务（运行中 / 等待审批 均可取消）。"""
    uid = uuid.UUID(task_id)
    result = await db.execute(select(Task).where(Task.id == uid))
    t = result.scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    if t.status not in ("running", "waiting_approval"):
        raise HTTPException(status_code=409, detail=f"Task is not running (current: {t.status})")

    submitter = _submitter()
    bg_task = active_executions().get(task_id)
    if bg_task is not None and hasattr(bg_task, "done") and not bg_task.done():
        bg_task.cancel()
        logger.info("Task %s background execution cancelled", task_id)
    await submitter.cancel_running(task_id)

    t.status = "cancelled"
    t.kanban_column = "failed"
    t.completed_at = datetime.now(timezone.utc)
    t.paused_at = None
    await db.commit()
    await db.refresh(t)

    release_active(task_id)

    # 落 events 表 + 广播 SSE（与 TaskFinalizer 同格式）
    try:
        from app.services.task_finalizer import add_event_row
        add_event_row(db, task_id, "TASK_CANCELLED", {"reason": "user_cancel"})
        await db.commit()
    except Exception:
        logger.debug("cancel: event persist failed", exc_info=True)

    await sse_manager.publish("task_cancelled", {
        "task_id": task_id,
        "task": task_to_dict(t),
    }, task_id=task_id)

    return {"status": "cancelled", "task_id": task_id}


# ========== 人工审批（P3） ==========

async def _approve_impl(task_id: str, approved: bool, reason: str, db: AsyncSession):
    submitter = _submitter()
    try:
        return await submitter.approve(task_id, approved, reason)
    except SubmitError as e:
        raise _to_http(e)


from pydantic import BaseModel as _BaseModel  # noqa: E402


class ApprovalBody(_BaseModel):
    """审批请求体（reason/comment 均可缺省）。"""
    reason: str | None = None
    comment: str | None = None


@router.post("/{task_id}/approve")
async def approve_task(
    task_id: str,
    body: ApprovalBody | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """批准等待审批的任务：waiting_approval → 继续执行 → completed。"""
    reason = (body.reason or body.comment or "") if body else ""
    return await _approve_impl(task_id, True, reason, db)


@router.post("/{task_id}/reject")
async def reject_task(
    task_id: str,
    body: ApprovalBody | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """拒绝等待审批的任务：waiting_approval → cancelled（看板 failed 列）。"""
    reason = (body.reason or body.comment or "") if body else ""
    return await _approve_impl(task_id, False, reason, db)
