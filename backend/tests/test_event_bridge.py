"""
EventBridge 测试：EventBus → events 表落库 / SSE / WebSocket 统一出口

覆盖：
1. sse_event_name：EventType 枚举 / 大写名 / 字符串 → lowercase 前端契约
2. 非生命周期事件：写 events 表（task_id / event_type / payload / produced_by / produced_at）
   并同时扇出到 SSE 与 WebSocket，事件名为 lowercase
3. 生命周期事件（TASK_STARTED / PAUSED / RESUMED / COMPLETED / FAILED / CANCELLED）：
   桥接层不落库、不转发（由 TaskFinalizer 负责，避免重复）
4. task_id 为空 / 非 UUID：不写库、不推送
5. 出口失败隔离：SSE / WebSocket / 落库任一异常不影响 publish 方与其它出口
6. install_event_bridges 幂等；reset_event_bridges 后可重新安装
"""
from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models.agent  # noqa: F401
import app.models.event  # noqa: F401
import app.models.task  # noqa: F401
from app.core.event_bridge import (
    LIFECYCLE_EVENT_VALUES,
    EventBusPersister,
    install_event_bridges,
    publish_to_sse,
    publish_to_websocket,
    reset_event_bridges,
    sse_event_name,
)
from app.core.event_bus import Event, EventBus
from app.core.event_types import EventType
from app.database import Base
from app.models.event import Event as EventRow


@pytest_asyncio.fixture
async def eb_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'event_bridge.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


def test_sse_event_name_lowercase():
    assert sse_event_name(EventType.WORKFLOW_NODE_ENTERED) == "workflow_node_entered"
    assert sse_event_name("LLM_CALL_COMPLETE") == "llm_call_complete"
    assert sse_event_name("task_started") == "task_started"
    assert sse_event_name(None) == ""


def test_lifecycle_events_declared():
    assert LIFECYCLE_EVENT_VALUES == {
        "TASK_STARTED", "TASK_PAUSED", "TASK_RESUMED",
        "TASK_COMPLETED", "TASK_FAILED", "TASK_CANCELLED",
    }


@pytest.mark.asyncio
async def test_persists_non_lifecycle_event(eb_factory):
    persister = EventBusPersister(eb_factory)
    tid = str(uuid.uuid4())

    await persister({
        "type": "LLM_CALL_COMPLETE",
        "task_id": tid,
        "payload": {"model": "m1", "tokens": 12, "nested": {"ok": True}},
        "produced_by": "agent-1",
        "produced_at": "2026-12-21T10:00:00+00:00",
    })
    await persister.flush()
    await persister.stop()
    assert persister.written == 1 and persister.failed == 0

    async with eb_factory() as db:
        rows = (await db.execute(select(EventRow))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert str(row.task_id) == tid
    assert row.event_type == "LLM_CALL_COMPLETE"
    assert row.event_payload == {"model": "m1", "tokens": 12, "nested": {"ok": True}}
    assert row.produced_by == "agent-1"
    assert row.produced_at.year == 2026


@pytest.mark.asyncio
async def test_skips_lifecycle_events(eb_factory):
    persister = EventBusPersister(eb_factory)
    tid = str(uuid.uuid4())
    for et in ("TASK_STARTED", "TASK_PAUSED", "TASK_RESUMED",
               "TASK_COMPLETED", "TASK_FAILED", "TASK_CANCELLED"):
        await persister({"type": et, "task_id": tid, "payload": {}})
    assert persister.written == 0
    async with eb_factory() as db:
        assert (await db.execute(select(EventRow))).scalars().all() == []


@pytest.mark.asyncio
async def test_skips_missing_or_invalid_task_id(eb_factory):
    persister = EventBusPersister(eb_factory)
    await persister({"type": "LLM_CALL_COMPLETE", "task_id": "", "payload": {}})
    await persister({"type": "WORKFLOW_NODE_ENTERED", "task_id": "not-a-uuid", "payload": {}})
    await persister({"type": "", "task_id": str(uuid.uuid4()), "payload": {}})
    assert persister.written == 0


@pytest.mark.asyncio
async def test_persist_failure_is_isolated():
    class _BoomFactory:
        def __call__(self):
            raise RuntimeError("db down")

    persister = EventBusPersister(_BoomFactory())
    # 不抛异常，计数失败
    await persister({"type": "LLM_CALL_COMPLETE", "task_id": str(uuid.uuid4()), "payload": {}})
    await persister.flush()
    await persister.stop()
    assert persister.failed == 1 and persister.written == 0


@pytest.mark.asyncio
async def test_sse_and_ws_forward_lowercase_and_skip_lifecycle(monkeypatch):
    from app.core import sse_manager as sse_mod
    from app.core import websocket_manager as ws_mod

    sse_calls, ws_calls = [], []

    async def _sse_publish(event_type, data, task_id=None):
        sse_calls.append((event_type, data, task_id))

    async def _ws_send(task_id, event_type, data):
        ws_calls.append((task_id, event_type, data))

    monkeypatch.setattr(sse_mod.sse_manager, "publish", _sse_publish)
    monkeypatch.setattr(ws_mod.manager, "send_to_task", _ws_send)

    tid = str(uuid.uuid4())
    await publish_to_sse({"type": "TOOL_EXECUTION_COMPLETED", "task_id": tid, "payload": {"tool": "t"}})
    await publish_to_websocket({"type": "LLM_CALL_STARTED", "task_id": tid, "payload": {"model": "m"}})

    # 生命周期 / 空 task_id 不推
    await publish_to_sse({"type": "TASK_COMPLETED", "task_id": tid, "payload": {}})
    await publish_to_websocket({"type": "TASK_COMPLETED", "task_id": tid, "payload": {}})
    await publish_to_sse({"type": "LLM_CALL_STARTED", "task_id": "", "payload": {}})
    await publish_to_websocket({"type": "LLM_CALL_STARTED", "task_id": "", "payload": {}})

    assert sse_calls == [("tool_execution_completed", {"tool": "t"}, tid)]
    assert ws_calls == [(tid, "llm_call_started", {"model": "m"})]


@pytest.mark.asyncio
async def test_sse_failure_does_not_raise(monkeypatch):
    from app.core import sse_manager as sse_mod
    from app.core import websocket_manager as ws_mod

    async def _boom(*args, **kwargs):
        raise RuntimeError("sse down")

    monkeypatch.setattr(sse_mod.sse_manager, "publish", _boom)
    monkeypatch.setattr(ws_mod.manager, "send_to_task", _boom)

    # 均不抛出
    await publish_to_sse({"type": "LLM_CALL_COMPLETE", "task_id": str(uuid.uuid4()), "payload": {}})
    await publish_to_websocket({"type": "LLM_CALL_COMPLETE", "task_id": str(uuid.uuid4()), "payload": {}})


@pytest.mark.asyncio
async def test_install_event_bridges_fanout_and_idempotent(eb_factory, monkeypatch):
    from app.core import sse_manager as sse_mod
    from app.core import websocket_manager as ws_mod

    sse_calls, ws_calls = [], []

    async def _sse_publish(event_type, data, task_id=None):
        sse_calls.append((event_type, data, task_id))

    async def _ws_send(task_id, event_type, data):
        ws_calls.append((task_id, event_type, data))

    monkeypatch.setattr(sse_mod.sse_manager, "publish", _sse_publish)
    monkeypatch.setattr(ws_mod.manager, "send_to_task", _ws_send)

    bus = EventBus()
    reset_event_bridges()
    try:
        persister = install_event_bridges(session_factory=eb_factory, bus=bus)
        assert persister is not None
        # 幂等：重复安装不新增 subscriber
        n_subs = len(bus._subscribers["events:*"])
        assert install_event_bridges(session_factory=eb_factory, bus=bus) is None
        assert len(bus._subscribers["events:*"]) == n_subs == 1

        tid = str(uuid.uuid4())
        await bus.publish(Event(EventType.WORKFLOW_NODE_ENTERED, tid,
                                {"node_id": "think"}, produced_by="node_executor"))
        await bus.publish(Event(EventType.TASK_COMPLETED, tid, {}, produced_by="langgraph_adapter"))
        await persister.flush()

        # SSE / WS 收到 lowercase 的节点事件，不收生命周期事件
        assert [c[0] for c in sse_calls] == ["workflow_node_entered"]
        assert sse_calls[0][2] == tid
        assert [c[1] for c in ws_calls] == ["workflow_node_entered"]

        # 只有非生命周期事件进 events 表
        async with eb_factory() as db:
            rows = (await db.execute(select(EventRow))).scalars().all()
        assert [(r.event_type, r.produced_by) for r in rows] == [
            ("WORKFLOW_NODE_ENTERED", "node_executor"),
        ]
        assert rows[0].event_payload == {"node_id": "think"}
    finally:
        reset_event_bridges()


@pytest.mark.asyncio
async def test_publish_inside_uncommitted_write_tx_does_not_deadlock(eb_factory):
    """回归：发布方持有未提交写事务时发布事件，不能被落库阻塞（SQLite 单写者自死锁）。

    旧实现会在 publish 内另开 session 写 events → 等发布方写锁；发布方等 publish
    返回才能 commit → 30s 后 database is locked。现在只入队，立即返回。
    """
    import asyncio

    persister = EventBusPersister(eb_factory)
    tid = str(uuid.uuid4())
    try:
        async with eb_factory() as db:
            db.add(EventRow(task_id=uuid.UUID(tid), event_type="LLM_CALL_COMPLETE", event_payload={"a": 1}))
            await db.flush()  # 写锁已持有、事务未提交
            await asyncio.wait_for(
                persister({"type": "WORKFLOW_NODE_ENTERED", "task_id": tid, "payload": {"b": 2}}),
                timeout=1.0,
            )
            await db.commit()
        await asyncio.wait_for(persister.flush(), timeout=5.0)
        assert persister.written == 1 and persister.failed == 0
        async with eb_factory() as db:
            types = [r.event_type for r in (await db.execute(select(EventRow))).scalars().all()]
        assert sorted(types) == ["LLM_CALL_COMPLETE", "WORKFLOW_NODE_ENTERED"]
    finally:
        await persister.stop()
