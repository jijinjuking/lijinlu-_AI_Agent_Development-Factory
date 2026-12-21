"""
EventBridge — EventBus 的统一出口：落库 / SSE / WebSocket

约定（单一事实来源）：
- EventBus 内部与 events 表使用大写 EventType（TASK_STARTED / WORKFLOW_NODE_ENTERED …）
- 前端 SSE / WebSocket 契约使用 lowercase 事件名（task_started / workflow_node_entered …）
- 任务生命周期事件（started / paused / resumed / completed / failed / cancelled）
  由 TaskFinalizer 落库并直接推 SSE；本桥接层对这些事件**不再转发**，
  避免同一动作出现两条 SSE（看板重复卡片、重复时间线气泡）

接入方式：`install_event_bridges(session_factory=...)`
  在 EventBus 上挂一个 subscriber，按「SSE → WebSocket → events 表持久化」扇出；
  任一出口失败只记日志，不影响事件发布方与其它出口。

为什么持久化必须「入队 + 后台串行」而不是在 publish 里同步写库：
  事件发布常发生在调用方**尚未提交的写事务**里（例如 LLMService.chat 先
  INSERT/FLUSH llm_calls，再 publish LLM_CALL_COMPLETE，最后才 commit）。
  若桥接层在 publish 内另开一个 session 去写 events，新会话要等调用方的写锁，
  调用方又要等 publish 返回才能提交 —— SQLite 单写者下就是自死锁（30s 后
  以 `database is locked` 失败）。改为 `put_nowait` + 后台单 worker，发布方
  立即返回，落库由后台在调用方事务提交后串行完成。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Callable
from uuid import UUID

from app.core.event_types import EventType

logger = logging.getLogger("ai_runtime_os.event_bridge")


# TaskFinalizer 负责落库 + SSE 的生命周期事件（桥接层不再转发 / 不再落库）
LIFECYCLE_EVENT_VALUES: frozenset[str] = frozenset({
    EventType.TASK_STARTED.value,
    EventType.TASK_PAUSED.value,
    EventType.TASK_RESUMED.value,
    EventType.TASK_COMPLETED.value,
    EventType.TASK_FAILED.value,
    EventType.TASK_CANCELLED.value,
})


def sse_event_name(event_type: Any) -> str:
    """EventType / 大写名 → 前端 SSE 契约（lowercase）。"""
    raw = getattr(event_type, "value", event_type)
    return str(raw or "").strip().lower()


def _to_uuid(value: Any) -> UUID | None:
    if value is None or value == "":
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _json_safe(obj: Any) -> Any:
    """递归转成 JSON 可序列化结构（payload 来自各发布方，可能含枚举 / 自定义对象）。"""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_json_safe(v) for v in obj]
    return str(obj)


def _parse_produced_at(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


class EventBusPersister:
    """EventBus → events 表 的持久化 subscriber（支持 Replay / 事件页 / Trace）。

    - 跳过 LIFECYCLE 事件：由 TaskFinalizer / cancel 接口在业务事务里落库，避免重复行
    - 跳过 task_id 为空或非 UUID 的事件（events.task_id 是指向 tasks.id 的外键）
    - `__call__` 只做过滤与入队（`put_nowait`），绝不阻塞发布方，也不在发布方
      事务内开新会话写库（避免 SQLite 单写者自死锁，见模块 docstring）
    - 后台 worker 串行消费队列，每次写入用独立短事务；失败计数，不抛异常
    - `flush()` 排空队列（测试用）。没有事件循环时退化为直接写入
    """

    def __init__(self, session_factory: Callable[[], Any], *, maxsize: int = 4096):
        self._session_factory = session_factory
        self.written = 0
        self.failed = 0
        self._queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=maxsize)
        self._worker: asyncio.Task | None = None
        self._stopping = False

    # ── 过滤 ──

    @staticmethod
    def _should_persist(data: dict) -> bool:
        event_type = str(data.get("type", "") or "")
        if not event_type or event_type in LIFECYCLE_EVENT_VALUES:
            return False
        return _to_uuid(data.get("task_id")) is not None

    # ── worker 生命周期 ──

    def _ensure_worker(self) -> bool:
        """确保后台 worker 已启动；无运行中事件循环时返回 False。"""
        if self._worker is not None and not self._worker.done():
            return True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        self._stopping = False
        self._worker = loop.create_task(self._run(), name="event-bus-persister")
        return True

    async def _run(self) -> None:
        while True:
            data = await self._queue.get()
            try:
                if data is None:  # 停止哨兵
                    return
                await self._write(data)
            finally:
                self._queue.task_done()

    async def stop(self) -> None:
        """停止 worker（先排空队列再退出）。"""
        worker = self._worker
        if worker is None:
            return
        self._stopping = True
        try:
            self._queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        try:
            await asyncio.wait_for(worker, timeout=5.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            worker.cancel()
        self._worker = None

    async def flush(self) -> None:
        """等待当前队列里的写入全部完成（测试 / 关停用）。"""
        if self._worker is not None and not self._worker.done():
            await self._queue.join()

    # ── 写入 ──

    async def _write(self, data: dict) -> None:
        event_type = str(data.get("type", "") or "")
        task_uuid = _to_uuid(data.get("task_id"))
        if task_uuid is None:
            return
        try:
            from app.models.event import Event as EventRow

            row = EventRow(
                task_id=task_uuid,
                event_type=event_type[:64],
                event_payload=_json_safe(data.get("payload") or {}),
                produced_by=str(data.get("produced_by") or "")[:128] or None,
            )
            produced_at = _parse_produced_at(data.get("produced_at"))
            if produced_at is not None:
                row.produced_at = produced_at
            async with self._session_factory() as db:
                db.add(row)
                await db.commit()
            self.written += 1
        except Exception:
            self.failed += 1
            logger.debug("EventBus persist failed: type=%s task=%s", event_type, task_uuid, exc_info=True)

    async def __call__(self, data: dict) -> None:
        if not self._should_persist(data):
            return
        if self._ensure_worker():
            try:
                self._queue.put_nowait(data)
                return
            except asyncio.QueueFull:
                self.failed += 1
                logger.warning("EventBus persist queue full, dropping event type=%s", data.get("type"))
                return
        # 没有运行中的事件循环（同步上下文 / 简单脚本）：直接写
        await self._write(data)


async def publish_to_sse(data: dict) -> None:
    """EventBus 事件 → SSE Manager（lowercase 事件名；生命周期事件与无任务事件跳过）。"""
    event_type = str(data.get("type", "") or "")
    task_id = str(data.get("task_id", "") or "")
    if not event_type or not task_id or event_type in LIFECYCLE_EVENT_VALUES:
        return
    try:
        from app.core.sse_manager import sse_manager

        await sse_manager.publish(sse_event_name(event_type), data.get("payload") or {}, task_id)
    except Exception:
        logger.debug("EventBus → SSE failed: type=%s task=%s", event_type, task_id, exc_info=True)


async def publish_to_websocket(data: dict) -> None:
    """EventBus 事件 → WebSocket Manager（与 SSE 同规则）。"""
    event_type = str(data.get("type", "") or "")
    task_id = str(data.get("task_id", "") or "")
    if not event_type or not task_id or event_type in LIFECYCLE_EVENT_VALUES:
        return
    try:
        from app.core.websocket_manager import manager

        await manager.send_to_task(task_id, sse_event_name(event_type), data.get("payload") or {})
    except Exception:
        logger.debug("EventBus → WebSocket failed: type=%s task=%s", event_type, task_id, exc_info=True)


_installed_bus_ids: set[int] = set()
_installed_fanouts: dict[int, tuple[Any, Any, EventBusPersister | None]] = {}


def install_event_bridges(
    *,
    session_factory: Callable[[], Any] | None = None,
    bus: Any = None,
) -> EventBusPersister | None:
    """在 EventBus 上安装统一扇出（SSE / WebSocket / 可选落库），幂等。

    返回安装的 EventBusPersister（未启用持久化时为 None）。
    """
    if bus is None:
        from app.core.event_bus import event_bus as bus

    bus_id = id(bus)
    if bus_id in _installed_bus_ids:
        return None

    persister: EventBusPersister | None = None
    if session_factory is not None:
        persister = EventBusPersister(session_factory)

    async def _fanout(data: dict) -> None:
        await publish_to_sse(data)
        await publish_to_websocket(data)
        if persister is not None:
            # 非阻塞入队；后台 worker 串行落库（不在发布方事务里写 events）
            await persister(data)

    bus.subscribe_all(_fanout)
    _installed_bus_ids.add(bus_id)
    _installed_fanouts[bus_id] = (bus, _fanout, persister)
    logger.info("EventBus 桥接已建立（persist=%s）", persister is not None)
    return persister


async def uninstall_event_bridges(bus: Any = None) -> None:
    """卸载 EventBus 扇出（仅测试 / 关停用）。"""
    if bus is None:
        from app.core.event_bus import event_bus as bus
    bus_id = id(bus)
    entry = _installed_fanouts.pop(bus_id, None)
    _installed_bus_ids.discard(bus_id)
    if entry is not None:
        target_bus, fanout, persister = entry
        remover = getattr(target_bus, "unsubscribe_all", None)
        if remover is not None:
            remover(fanout)
        if persister is not None:
            await persister.stop()


def reset_event_bridges() -> None:
    """清除所有安装标记（仅测试用；不等待持久化队列）。"""
    for _bus, fanout, persister in list(_installed_fanouts.values()):
        remover = getattr(_bus, "unsubscribe_all", None)
        if remover is not None:
            remover(fanout)
        if persister is not None and persister._worker is not None:
            persister._worker.cancel()
    _installed_fanouts.clear()
    _installed_bus_ids.clear()
