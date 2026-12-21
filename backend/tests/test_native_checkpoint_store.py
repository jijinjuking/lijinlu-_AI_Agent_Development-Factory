"""
原生 Checkpoint（LangGraph checkpoint 三表）测试

覆盖：
- 旧 `TaskCheckpoint` / `CheckpointManager` 已退役（模型/表/模块都不存在）
- LangGraphAdapter + CheckpointerAdapter：每个 superstep 自动落原生 checkpoint
- NativeCheckpointStore：列表 / 最新 / 详情 / save（fork 或播种）/ 恢复 / 删除
- adapter.aget_state / aupdate_state / aget_state_history 走原生
"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.checkpoint import WorkflowCheckpoint, WorkflowCheckpointBlob
from app.models.task import Task
from app.runtime.execution_engine.checkpointer_adapter import CheckpointerAdapter
from app.runtime.execution_engine.langgraph_adapter import LangGraphAdapter
from app.runtime.execution_engine.native_checkpoint_store import NativeCheckpointStore
from app.runtime.execution_engine.node_executor import NodeExecutor
from app.runtime.execution_engine.workflow_schema import (
    EdgeSpec,
    NodeSpec,
    NodeType,
    WorkflowSpec,
    create_default_state,
)
from app.runtime.state_manager.lightweight_state import LightweightState
from app.runtime.state_manager.state_manager import StateManager


# ── helpers ──

async def _create_task(db: AsyncSession) -> Task:
    task = Task(id=uuid.uuid4(), name=f"Native-CP-{uuid.uuid4().hex[:6]}", status="pending")
    db.add(task)
    await db.commit()
    await db.refresh(task)
    return task


def _mock_tool_result():
    from app.runtime.tool_runtime.models import ExecutionResult, ExecutionStatus
    return ExecutionResult(tool_name="mock_tool", status=ExecutionStatus.COMPLETED, output="ok")


def _tool_spec(name: str) -> WorkflowSpec:
    return WorkflowSpec(
        name=name,
        nodes=[
            NodeSpec(id="start", type=NodeType.START),
            NodeSpec(id="run_tool", type=NodeType.TOOL, config={"tool_name": "mock_tool", "inputs": {}}),
            NodeSpec(id="end", type=NodeType.END),
        ],
        edges=[
            EdgeSpec(source="start", target="run_tool"),
            EdgeSpec(source="run_tool", target="end"),
        ],
    )


def _native_adapter(db: AsyncSession) -> LangGraphAdapter:
    mock_tool = AsyncMock()
    mock_tool.execute.return_value = _mock_tool_result()
    return LangGraphAdapter(
        node_executor=NodeExecutor(tool_executor=mock_tool),
        checkpointer_adapter=CheckpointerAdapter(db),
    )


# ── 退役确认 ──

def test_legacy_checkpoint_removed():
    """旧 TaskCheckpoint 模型 / task_checkpoints 表 / CheckpointManager 模块均已移除"""
    import app.models.task as task_mod
    from app.database import Base

    assert not hasattr(task_mod, "TaskCheckpoint")
    assert "task_checkpoints" not in Base.metadata.tables
    assert "last_checkpoint_id" not in Task.__table__.columns
    with pytest.raises(ModuleNotFoundError):
        __import__("app.runtime.checkpoint_manager")


# ── 原生写入（LangGraphAdapter 执行 → 三表） ──

class TestNativeCheckpointFromWorkflow:

    @pytest_asyncio.fixture
    async def ran_task(self, db_session: AsyncSession):
        task = await _create_task(db_session)
        tid = str(task.id)
        adapter = _native_adapter(db_session)
        graph = adapter.build(_tool_spec("native_cp_test"))
        state = create_default_state(task_id=tid)
        events = []
        async for evt in adapter.astream(graph, state, tid):
            events.append(evt)
        return task, tid, adapter, events

    @pytest.mark.asyncio
    async def test_astream_writes_native_checkpoints(self, ran_task, db_session: AsyncSession):
        """每个 superstep 由 LangGraph 原生 checkpointer 写入 workflow_checkpoints"""
        _, tid, _, events = ran_task
        assert any(e["event"] == "completed" for e in events)

        store = NativeCheckpointStore(db_session)
        snaps = await store.list_snapshots(tid)
        assert len(snaps) >= 2  # start + run_tool(+end)

        latest = await store.load_latest(tid)
        assert latest is not None
        assert latest.state_snapshot["task_id"] == tid
        assert latest.event_seq_num is not None  # 原生 metadata.step
        # 快照就是图内 channel_values（轻量形状）：含 workflow 控制字段
        assert {"current_node", "workflow_status", "messages"} <= set(latest.state_snapshot.keys())

        # 三表确有数据
        n_cp = (await db_session.execute(
            select(func.count(WorkflowCheckpoint.seq)).where(WorkflowCheckpoint.thread_id == tid)
        )).scalar_one()
        n_blob = (await db_session.execute(
            select(func.count()).select_from(WorkflowCheckpointBlob).where(
                WorkflowCheckpointBlob.thread_id == tid,
            )
        )).scalar_one()
        assert n_cp == len(snaps)
        assert n_blob >= 1

    @pytest.mark.asyncio
    async def test_restore_state_from_native_workflow_checkpoint(self, ran_task, db_session: AsyncSession):
        """从原生 workflow checkpoint 恢复轻量 State"""
        _, tid, _, _ = ran_task
        store = NativeCheckpointStore(db_session)
        state = await store.restore_from_checkpoint(tid)
        assert state.task_id == tid
        assert state.current_node  # 快照里记录了执行到的节点

        sm = StateManager(db_session)
        loaded = await sm.load(tid)
        assert loaded is not None
        assert loaded.task_id == tid

    @pytest.mark.asyncio
    async def test_delete_one_native_checkpoint_keeps_history(self, ran_task, db_session: AsyncSession):
        _, tid, _, _ = ran_task
        store = NativeCheckpointStore(db_session)
        snaps = await store.list_snapshots(tid)
        assert len(snaps) >= 2

        victim = snaps[0].id
        assert await store.delete_checkpoint(tid, victim) is True
        assert await store.delete_checkpoint(tid, victim) is False

        rest = await store.list_snapshots(tid)
        assert len(rest) == len(snaps) - 1
        assert all(s.id != victim for s in rest)

    @pytest.mark.asyncio
    async def test_adapter_state_helpers_are_native(self, ran_task, db_session: AsyncSession):
        """aget_state / aget_state_history / aupdate_state 都读写在原生 checkpoint 上"""
        _, tid, adapter, _ = ran_task

        state = await adapter.aget_state(tid)
        assert isinstance(state, LightweightState)
        assert state.task_id == tid

        history = await adapter.aget_state_history(tid, limit=10)
        assert len(history) >= 2
        assert all("checkpoint_id" in h and "state_snapshot" in h for h in history)

        store = NativeCheckpointStore(db_session)
        before = len((await store.list_snapshots(tid)))
        assert await adapter.aupdate_state(tid, {"current_node": "patched"}) is True
        after = await store.list_snapshots(tid)
        assert len(after) == before + 1
        assert after[0].node == "patched"


# ── NativeCheckpointStore：save / fork / 播种 ──

class TestNativeCheckpointStoreSave:

    @pytest.mark.asyncio
    async def test_seed_when_no_native_checkpoint(self, db_session: AsyncSession):
        """没有原生 checkpoint 时用轻量 State 播种一个原生 checkpoint"""
        task = await _create_task(db_session)
        tid = str(task.id)
        sm = StateManager(db_session)
        st = await sm.initialize(tid, "seed goal")
        st.current_node = "planner"
        st.workflow_status = "running"
        await sm.save(tid, st)

        store = NativeCheckpointStore(db_session)
        snap = await store.save_checkpoint(tid, event_seq_num=3)

        assert snap.task_id == tid
        assert snap.event_seq_num == 3
        assert snap.node == "planner"
        assert snap.workflow_status == "running"
        assert snap.state_snapshot["current_node"] == "planner"
        assert snap.state_snapshot["current_goal"] == "seed goal"

        latest = await store.load_latest(tid)
        assert latest is not None and latest.id == snap.id

    @pytest.mark.asyncio
    async def test_fork_when_native_checkpoint_exists(self, db_session: AsyncSession):
        task = await _create_task(db_session)
        tid = str(task.id)
        store = NativeCheckpointStore(db_session)

        first = await store.save_checkpoint(tid)
        second = await store.save_checkpoint(tid)

        assert first.id != second.id
        assert second.parent_checkpoint_id == first.id if hasattr(second, "parent_checkpoint_id") else True
        snaps = await store.list_snapshots(tid)
        assert len(snaps) == 2
        # fork 出来的快照保留同样的内容
        assert second.state_snapshot == first.state_snapshot

        # 原生元数据：parent 指向上一 checkpoint
        cfg = {"configurable": {"thread_id": tid, "checkpoint_id": second.id}}
        tup = await store._checkpointer.aget_tuple(cfg)
        assert tup is not None
        assert (tup.parent_config or {}).get("configurable", {}).get("checkpoint_id") == first.id

    @pytest.mark.asyncio
    async def test_save_with_values_updates_channels(self, db_session: AsyncSession):
        task = await _create_task(db_session)
        tid = str(task.id)
        store = NativeCheckpointStore(db_session)

        await store.save_checkpoint(tid)
        snap = await store.save_checkpoint(tid, values={"current_node": "reviewer", "workflow_status": "paused"})

        assert snap.node == "reviewer"
        assert snap.workflow_status == "paused"
        # 旧 checkpoint 不受影响
        snaps = await store.list_snapshots(tid)
        assert snaps[-1].workflow_status == "idle"

    @pytest.mark.asyncio
    async def test_save_on_nonexistent_task_raises(self, db_session: AsyncSession):
        store = NativeCheckpointStore(db_session)
        with pytest.raises(ValueError):
            await store.save_checkpoint(str(uuid.uuid4()))

    @pytest.mark.asyncio
    async def test_restore_specific_checkpoint(self, db_session: AsyncSession):
        task = await _create_task(db_session)
        tid = str(task.id)
        store = NativeCheckpointStore(db_session)
        first = await store.save_checkpoint(tid, values={"current_node": "v1", "workflow_status": "running"})
        await store.save_checkpoint(tid, values={"current_node": "v2", "workflow_status": "completed"})

        restored = await store.restore_from_checkpoint(tid, first.id)
        assert restored.current_node == "v1"
        assert restored.workflow_status == "running"

    @pytest.mark.asyncio
    async def test_restore_nonexistent_raises(self, db_session: AsyncSession):
        task = await _create_task(db_session)
        store = NativeCheckpointStore(db_session)
        with pytest.raises(ValueError):
            await store.restore_from_checkpoint(str(task.id), "no-such-checkpoint")
        with pytest.raises(ValueError):
            await store.restore_from_checkpoint(str(task.id))
