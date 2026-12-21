"""
W3 单元测试 — State Manager + 原生 Checkpoint（NativeCheckpointStore）+ State API
覆盖：State 生命周期 / 原生 checkpoint 持久化 / 验证器 / API 端点
"""
from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from httpx import AsyncClient

from app.runtime.state_manager.lightweight_state import LightweightState
from app.runtime.state_manager.state_validator import StateValidator, StateTooLargeError
from app.runtime.state_manager.state_manager import StateManager
from app.runtime.execution_engine.native_checkpoint_store import NativeCheckpointStore
from app.models.task import Task


@pytest_asyncio.fixture
async def task_with_state(db_session, sample_agent):
    uid = uuid.uuid4()
    task = Task(
        id=uid, name="State Test Task",
        goal_description="测试 State Manager",
        agent_id=uuid.UUID(sample_agent), agent_name="Test-Agent",
        status="pending", state_json={},
    )
    db_session.add(task)
    await db_session.commit()
    return str(uid)


@pytest_asyncio.fixture
async def state_mgr(db_session):
    return StateManager(db_session)


@pytest_asyncio.fixture
async def cp_mgr(db_session):
    """原生 checkpoint 门面（数据只落 workflow_checkpoints 三表）"""
    return NativeCheckpointStore(db_session)


# ══════════════════════════════════════════
# LightweightState 数据结构（同步测试）
# ══════════════════════════════════════════

def test_create_for_task():
    state = LightweightState.create_for_task("task-123", "分析代码质量")
    assert state.task_id == "task-123"
    assert state.current_goal == "分析代码质量"
    assert state.workflow_status == "idle"


def test_add_message_truncates():
    state = LightweightState()
    for i in range(60):
        state.add_message("user", f"msg {i}")
    assert len(state.messages) == 50


def test_add_artifact_ref_dedup():
    state = LightweightState()
    state.add_artifact_ref("art-1")
    state.add_artifact_ref("art-1")
    assert len(state.artifact_refs) == 1


def test_to_dict_from_dict_roundtrip():
    original = LightweightState.create_for_task("t1", "goal")
    original.add_message("user", "hello")
    original.metadata = {"cost": 0.05}
    restored = LightweightState.from_dict(original.to_dict())
    assert restored.task_id == original.task_id


def test_from_dict_ignores_unknown_fields():
    state = LightweightState.from_dict({"task_id": "t1", "goo_field": "x"})
    assert state.task_id == "t1"


# ══════════════════════════════════════════
# StateValidator（同步测试）
# ══════════════════════════════════════════

def test_small_state_passes():
    warnings = StateValidator.validate(LightweightState.create_for_task("t1").to_dict())
    assert len(warnings) == 0


def test_size_limit_enforced():
    state = LightweightState.create_for_task("t1").to_dict()
    state["messages"] = [{"role": "user", "content": "x" * 100}] * 2000
    with pytest.raises(StateTooLargeError):
        StateValidator.validate(state)


def test_get_validator_size():
    size = StateValidator.get_size(LightweightState.create_for_task("t1").to_dict())
    assert size > 0


def test_warns_on_many_messages():
    state = LightweightState.create_for_task("t1").to_dict()
    state["messages"] = [{"role": "user", "content": "hi"}] * 120
    warnings = StateValidator.validate(state)
    assert any(w.field == "messages" for w in warnings)


# ══════════════════════════════════════════
# StateManager
# ══════════════════════════════════════════

@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_initialize_and_load(state_mgr, task_with_state):
    state = await state_mgr.initialize(task_with_state, "goal")
    assert state.task_id == task_with_state
    loaded = await state_mgr.load(task_with_state)
    assert loaded is not None


@pytest.mark.asyncio
async def test_load_nonexistent(state_mgr):
    assert await state_mgr.load(str(uuid.uuid4())) is None


@pytest.mark.asyncio
async def test_save_and_update(state_mgr, task_with_state):
    state = await state_mgr.initialize(task_with_state)
    state.workflow_status = "running"
    state.current_node = "planner"
    await state_mgr.save(task_with_state, state)
    loaded = await state_mgr.load(task_with_state)
    assert loaded.workflow_status == "running"


@pytest.mark.asyncio
async def test_update_field(state_mgr, task_with_state):
    await state_mgr.initialize(task_with_state)
    updated = await state_mgr.update_field(task_with_state, {
        "workflow_status": "paused", "current_node": "reviewer",
    })
    assert updated.workflow_status == "paused"


@pytest.mark.asyncio
async def test_get_state_size(state_mgr, task_with_state):
    await state_mgr.initialize(task_with_state)
    assert await state_mgr.get_size(task_with_state) > 0


@pytest.mark.asyncio
async def test_cache_clearing(state_mgr, task_with_state):
    await state_mgr.initialize(task_with_state)
    state_mgr.clear_cache(task_with_state)
    assert await state_mgr.load(task_with_state) is not None


@pytest.mark.asyncio
async def test_size_limit_rejected(state_mgr, task_with_state):
    state = await state_mgr.initialize(task_with_state)
    state.messages = [{"role": "user", "content": "x" * 100}] * 2000
    with pytest.raises(StateTooLargeError):
        await state_mgr.save(task_with_state, state)


# ══════════════════════════════════════════
# NativeCheckpointStore（原生三表）
# ══════════════════════════════════════════

@pytest.mark.asyncio
async def test_save_and_load_latest_cp(cp_mgr, state_mgr, task_with_state):
    await state_mgr.initialize(task_with_state, "goal")
    cp = await cp_mgr.save_checkpoint(task_with_state, event_seq_num=1)
    assert cp.task_id == task_with_state
    latest = await cp_mgr.load_latest(task_with_state)
    assert latest is not None and latest.id == cp.id


@pytest.mark.asyncio
async def test_checkpoint_persisted_in_native_tables(cp_mgr, state_mgr, task_with_state):
    """数据只落原生 workflow_checkpoints（不再有 task_checkpoints 写入）"""
    from sqlalchemy import func, select

    from app.models.checkpoint import WorkflowCheckpoint, WorkflowCheckpointBlob

    await state_mgr.initialize(task_with_state, "goal")
    cp = await cp_mgr.save_checkpoint(task_with_state)

    async with cp_mgr._session() as session:
        n_cp = (await session.execute(
            select(func.count(WorkflowCheckpoint.seq)).where(
                WorkflowCheckpoint.thread_id == task_with_state,
            )
        )).scalar_one()
        n_blob = (await session.execute(
            select(func.count()).select_from(WorkflowCheckpointBlob).where(
                WorkflowCheckpointBlob.thread_id == task_with_state,
            )
        )).scalar_one()
    assert n_cp == 1 and n_blob >= 1
    assert cp.id


@pytest.mark.asyncio
async def test_restore_from_checkpoint(cp_mgr, state_mgr, task_with_state):
    state = await state_mgr.initialize(task_with_state)
    state.workflow_status = "running"
    state.current_node = "executor"
    await state_mgr.save(task_with_state, state)
    cp = await cp_mgr.save_checkpoint(task_with_state)
    await state_mgr.update_field(task_with_state, {
        "workflow_status": "completed", "current_node": "done",
    })
    restored = await cp_mgr.restore_from_checkpoint(task_with_state, cp.id)
    assert restored.workflow_status == "running"


@pytest.mark.asyncio
async def test_restore_latest_cp(cp_mgr, state_mgr, task_with_state):
    await state_mgr.initialize(task_with_state)
    await cp_mgr.save_checkpoint(task_with_state)
    # 状态变更走原生写入（fork + 覆写 channel），不再依赖轻量 State 缓存
    await cp_mgr.save_checkpoint(task_with_state, values={"workflow_status": "running"})
    restored = await cp_mgr.restore_from_checkpoint(task_with_state)
    assert restored.workflow_status == "running"


@pytest.mark.asyncio
async def test_fork_save_keeps_snapshot(cp_mgr, state_mgr, task_with_state):
    """有原生 checkpoint 时 save 是 fork：时间线只增（原生 history 不裁剪）"""
    await state_mgr.initialize(task_with_state)
    first = await cp_mgr.save_checkpoint(task_with_state)
    second = await cp_mgr.save_checkpoint(task_with_state)
    assert first.id != second.id
    latest = await cp_mgr.load_latest(task_with_state)
    assert latest.id == second.id


@pytest.mark.asyncio
async def test_list_checkpoints(cp_mgr, state_mgr, task_with_state):
    await state_mgr.initialize(task_with_state)
    await cp_mgr.save_checkpoint(task_with_state)
    await cp_mgr.save_checkpoint(task_with_state)
    cps = await cp_mgr.list_checkpoints(task_with_state)
    assert len(cps) == 2
    assert {"id", "task_id", "created_at", "event_seq_num", "node",
            "workflow_status", "state_size"} <= set(cps[0].keys())


@pytest.mark.asyncio
async def test_delete_checkpoint(cp_mgr, state_mgr, task_with_state):
    await state_mgr.initialize(task_with_state)
    cp = await cp_mgr.save_checkpoint(task_with_state)
    assert await cp_mgr.delete_checkpoint(task_with_state, cp.id) is True
    assert await cp_mgr.delete_checkpoint(task_with_state, cp.id) is False


@pytest.mark.asyncio
async def test_get_checkpoint_detail(cp_mgr, state_mgr, task_with_state):
    await state_mgr.initialize(task_with_state)
    cp = await cp_mgr.save_checkpoint(task_with_state)
    detail = await cp_mgr.load_checkpoint(task_with_state, cp.id)
    assert detail is not None
    assert detail.to_detail()["state_snapshot"]["task_id"] == task_with_state


@pytest.mark.asyncio
async def test_no_checkpoint_for_nonexistent(cp_mgr):
    assert await cp_mgr.load_latest(str(uuid.uuid4())) is None


@pytest.mark.asyncio
async def test_native_history_not_pruned(cp_mgr, state_mgr, task_with_state):
    """原生 checkpoint 是 LangGraph 历史（恢复/回放依赖），不做 20 条裁剪"""
    await state_mgr.initialize(task_with_state)
    for _ in range(25):
        await cp_mgr.save_checkpoint(task_with_state)
    cps = await cp_mgr.list_checkpoints(task_with_state)
    assert len(cps) == 25


# ══════════════════════════════════════════
# State API 端点（client 来自 conftest，prefix=/api/v1）
# ══════════════════════════════════════════

@pytest.mark.asyncio
async def test_api_get_state(client: AsyncClient, task_with_state):
    await client.post(f"/state/{task_with_state}/initialize")
    r = await client.get(f"/state/{task_with_state}")
    assert r.status_code == 200
    data = r.json()
    assert data["task_id"] == task_with_state
    assert "state" in data


@pytest.mark.asyncio
async def test_api_get_state_404(client: AsyncClient):
    r = await client.get(f"/state/{uuid.uuid4()}")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_api_initialize_state(client: AsyncClient, task_with_state):
    r = await client.post(f"/state/{task_with_state}/initialize?goal=test-goal")
    assert r.status_code == 200
    assert r.json()["initialized"] is True


@pytest.mark.asyncio
async def test_api_update_state(client: AsyncClient, task_with_state):
    await client.post(f"/state/{task_with_state}/initialize")
    r = await client.put(
        f"/state/{task_with_state}",
        json={"workflow_status": "running", "current_node": "planner"},
    )
    assert r.status_code == 200
    assert r.json()["state"]["workflow_status"] == "running"


@pytest.mark.asyncio
async def test_api_get_state_size(client: AsyncClient, task_with_state):
    await client.post(f"/state/{task_with_state}/initialize")
    r = await client.get(f"/state/{task_with_state}/size")
    assert r.status_code == 200
    assert "percent" in r.json()


@pytest.mark.asyncio
async def test_api_save_and_list_checkpoints(client: AsyncClient, task_with_state):
    await client.post(f"/state/{task_with_state}/initialize")
    await client.post(f"/state/{task_with_state}/checkpoints")
    r = await client.get(f"/state/{task_with_state}/checkpoints")
    assert r.status_code == 200
    assert r.json()["count"] >= 1


@pytest.mark.asyncio
async def test_api_get_latest_checkpoint(client: AsyncClient, task_with_state):
    await client.post(f"/state/{task_with_state}/initialize")
    await client.post(f"/state/{task_with_state}/checkpoints")
    r = await client.get(f"/state/{task_with_state}/checkpoints/latest")
    assert r.status_code == 200
    assert "state_snapshot" in r.json()


@pytest.mark.asyncio
async def test_api_restore_from_checkpoint(client: AsyncClient, task_with_state):
    await client.post(f"/state/{task_with_state}/initialize")
    await client.put(f"/state/{task_with_state}", json={"workflow_status": "running"})
    cp_id = (await client.post(f"/state/{task_with_state}/checkpoints")).json()["id"]
    await client.put(f"/state/{task_with_state}", json={"workflow_status": "completed"})
    r = await client.post(f"/state/{task_with_state}/checkpoints/{cp_id}/restore")
    assert r.status_code == 200
    assert r.json()["state"]["workflow_status"] == "running"


@pytest.mark.asyncio
async def test_api_delete_checkpoint(client: AsyncClient, task_with_state):
    await client.post(f"/state/{task_with_state}/initialize")
    cp_id = (await client.post(f"/state/{task_with_state}/checkpoints")).json()["id"]
    r = await client.delete(f"/state/{task_with_state}/checkpoints/{cp_id}")
    assert r.status_code == 200
