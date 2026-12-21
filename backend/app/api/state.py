"""
AI Runtime OS — State API
提供 State 读写 + Checkpoint 管理（原生 LangGraph checkpoint）
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.runtime.state_manager.state_manager import StateManager
from app.runtime.state_manager.state_validator import StateValidator, StateTooLargeError
from app.runtime.execution_engine.native_checkpoint_store import NativeCheckpointStore

logger = logging.getLogger("ai_runtime_os.api.state")
router = APIRouter()


def _get_state_mgr(db: AsyncSession = Depends(get_db)) -> StateManager:
    return StateManager(db)


def _get_checkpoint_store(db: AsyncSession = Depends(get_db)) -> NativeCheckpointStore:
    return NativeCheckpointStore(db)


# ══════════════════════════════════════════
# State API
# ══════════════════════════════════════════

@router.get("/{task_id}")
async def get_state(
    task_id: str,
    state_mgr: StateManager = Depends(_get_state_mgr),
):
    """获取任务的轻量 State"""
    state = await state_mgr.load(task_id)
    if not state:
        raise HTTPException(status_code=404, detail="State not found for this task")
    return {
        "task_id": task_id,
        "state": state.to_dict(),
        "size_bytes": StateValidator.get_size(state.to_dict()),
    }


@router.post("/{task_id}/initialize")
async def initialize_state(
    task_id: str,
    goal: str = Query(""),
    project_id: str = Query(""),
    state_mgr: StateManager = Depends(_get_state_mgr),
):
    """为新任务初始化 State"""
    state = await state_mgr.initialize(task_id, goal, project_id)
    return {
        "task_id": task_id,
        "state": state.to_dict(),
        "initialized": True,
    }


@router.put("/{task_id}")
async def update_state(
    task_id: str,
    updates: dict,
    state_mgr: StateManager = Depends(_get_state_mgr),
):
    """
    部分更新 State 字段。
    Body: {"current_node": "planner", "workflow_status": "running"}
    """
    try:
        state = await state_mgr.update_field(task_id, updates)
    except StateTooLargeError as e:
        raise HTTPException(status_code=413, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    warnings = StateValidator.validate(state.to_dict())
    return {
        "task_id": task_id,
        "state": state.to_dict(),
        "size_bytes": StateValidator.get_size(state.to_dict()),
        "warnings": [
            {"field": w.field, "message": w.message, "current_size": w.current_size}
            for w in warnings
        ] if warnings else [],
    }


@router.get("/{task_id}/size")
async def get_state_size(
    task_id: str,
    state_mgr: StateManager = Depends(_get_state_mgr),
):
    """获取 State 字节大小"""
    try:
        size = await state_mgr.get_size(task_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid task_id format (must be UUID)")
    limit = 100_000
    return {
        "task_id": task_id,
        "size_bytes": size,
        "limit_bytes": limit,
        "percent": round(size / limit * 100, 2) if limit else 0,
        "ok": size <= limit,
    }


# ══════════════════════════════════════════
# Checkpoint API（原生 LangGraph checkpoint：workflow_checkpoints 三表）
# ══════════════════════════════════════════

@router.post("/{task_id}/checkpoints")
async def save_checkpoint(
    task_id: str,
    event_seq_num: int | None = Query(None),
    store: NativeCheckpointStore = Depends(_get_checkpoint_store),
):
    """为任务保存一个原生 Checkpoint 快照（fork 最新 checkpoint / 无则用轻量 State 播种）"""
    try:
        snap = await store.save_checkpoint(task_id, event_seq_num)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {
        "id": snap.id,
        "task_id": snap.task_id,
        "created_at": snap.created_at,
        "event_seq_num": snap.event_seq_num,
        "node": snap.node,
    }


@router.get("/{task_id}/checkpoints")
async def list_checkpoints(
    task_id: str,
    store: NativeCheckpointStore = Depends(_get_checkpoint_store),
):
    """列出任务所有原生 Checkpoint（最新在前）"""
    cps = await store.list_checkpoints(task_id)
    return {"task_id": task_id, "checkpoints": cps, "count": len(cps)}


@router.get("/{task_id}/checkpoints/latest")
async def get_latest_checkpoint(
    task_id: str,
    store: NativeCheckpointStore = Depends(_get_checkpoint_store),
):
    """获取任务最新原生 Checkpoint"""
    snap = await store.load_latest(task_id)
    if not snap:
        raise HTTPException(status_code=404, detail="No checkpoint found")
    return snap.to_detail()


@router.get("/{task_id}/checkpoints/{checkpoint_id}")
async def get_checkpoint_detail(
    task_id: str,
    checkpoint_id: str,
    store: NativeCheckpointStore = Depends(_get_checkpoint_store),
):
    """获取指定原生 Checkpoint 的完整详情（含 state_snapshot）"""
    snap = await store.load_checkpoint(task_id, checkpoint_id)
    if not snap:
        raise HTTPException(status_code=404, detail="Checkpoint not found")
    return snap.to_detail()


@router.post("/{task_id}/checkpoints/{checkpoint_id}/restore")
async def restore_from_checkpoint(
    task_id: str,
    checkpoint_id: str,
    store: NativeCheckpointStore = Depends(_get_checkpoint_store),
):
    """从指定原生 Checkpoint 恢复 State"""
    try:
        state = await store.restore_from_checkpoint(task_id, checkpoint_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    return {
        "task_id": task_id,
        "checkpoint_id": checkpoint_id,
        "state": state.to_dict(),
        "restored": True,
    }


@router.delete("/{task_id}/checkpoints/{checkpoint_id}")
async def delete_checkpoint(
    task_id: str,
    checkpoint_id: str,
    store: NativeCheckpointStore = Depends(_get_checkpoint_store),
):
    """删除指定原生 Checkpoint（含其 pending writes）"""
    deleted = await store.delete_checkpoint(task_id, checkpoint_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Checkpoint not found")
    return {"deleted": True, "checkpoint_id": checkpoint_id}
