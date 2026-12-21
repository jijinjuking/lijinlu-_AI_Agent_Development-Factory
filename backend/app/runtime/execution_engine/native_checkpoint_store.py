"""
Native Checkpoint Store — 原生 checkpoint 的应用层门面

LangGraph 原生 checkpoint（`workflow_checkpoints` / `workflow_checkpoint_blobs` /
`workflow_checkpoint_writes` 三张表，经 `CheckpointerAdapter` 读写）是唯一的检查点
存储。本模块把它暴露成 API / Kernel / Recovery / Adapter 需要的「快照」接口：

- 读：`load_latest` / `load_checkpoint` / `list_snapshots`（channel_values 还原为
  轻量 State 形状，前端契约保持不变）
- 写：`save_checkpoint`（走原生写入路径 `aput` + blobs：已有原生 checkpoint 时
  fork 当前 checkpoint，没有时用当前轻量 State 播种）
- 恢复：`restore_from_checkpoint`（把原生快照写回 StateManager 的轻量 State）
- 删除：`delete_checkpoint`（单条 checkpoint + 其 pending writes）

thread_id 约定：thread_id = task_id（与 LangGraphAdapter._thread_config 一致）。
"""
from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from app.runtime.execution_engine.checkpointer_adapter import CheckpointerAdapter
from app.runtime.execution_engine.workflow_schema import workflow_state_to_lightweight
from app.runtime.state_manager.lightweight_state import LightweightState
from app.runtime.state_manager.state_manager import StateManager

logger = logging.getLogger("ai_runtime_os.native_checkpoint_store")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_safe(value: Any, _depth: int = 0) -> Any:
    """递归转换为 JSON 安全结构（原生 channel_values 里可能有非 JSON 对象）。"""
    if _depth > 20:
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v, _depth + 1) for v in value]
    if isinstance(value, (datetime,)):
        return value.isoformat()
    # pydantic / dataclass / LangChain message 等
    if hasattr(value, "model_dump"):
        try:
            return _json_safe(value.model_dump(), _depth + 1)
        except Exception:
            pass
    if hasattr(value, "to_dict"):
        try:
            return _json_safe(value.to_dict(), _depth + 1)
        except Exception:
            pass
    return str(value)


def _lightweight_snapshot(values: dict[str, Any]) -> dict[str, Any]:
    """原生 channel_values → 轻量 State 形状（前端契约）+ 其余可展示 channel。"""
    safe = _json_safe(values)
    snap = workflow_state_to_lightweight(safe).to_dict()
    extras = {
        k: v for k, v in safe.items()
        if k not in snap and not str(k).startswith("__")
    }
    snap.update(extras)
    return snap


@dataclass
class CheckpointSnapshot:
    """原生 checkpoint 的快照视图（API / Kernel / Recovery 共用）"""

    id: str
    task_id: str
    checkpoint_ns: str = ""
    created_at: str | None = None
    event_seq_num: int | None = None
    state_snapshot: dict[str, Any] = field(default_factory=dict)
    node: str = ""
    workflow_status: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def state_size(self) -> int:
        return len(str(self.state_snapshot))

    def to_item(self) -> dict[str, Any]:
        """列表项（前端 CheckpointItem 契约）"""
        return {
            "id": self.id,
            "task_id": self.task_id,
            "created_at": self.created_at,
            "event_seq_num": self.event_seq_num,
            "node": self.node,
            "workflow_status": self.workflow_status,
            "state_size": self.state_size,
        }

    def to_detail(self) -> dict[str, Any]:
        """详情（前端 CheckpointDetail 契约）"""
        return {
            "id": self.id,
            "task_id": self.task_id,
            "created_at": self.created_at,
            "event_seq_num": self.event_seq_num,
            "state_snapshot": self.state_snapshot,
        }


class NativeCheckpointStore:
    """原生 checkpoint 快照接口（替代旧 CheckpointManager，数据只落原生三表）。"""

    def __init__(
        self,
        session_or_factory: Any = None,
        *,
        checkpointer: CheckpointerAdapter | None = None,
    ):
        if checkpointer is not None:
            self._checkpointer = checkpointer
            self._source = getattr(checkpointer, "_source", None)
        else:
            if session_or_factory is None:
                raise ValueError("NativeCheckpointStore 需要 session/factory 或 checkpointer")
            self._source = session_or_factory
            self._checkpointer = CheckpointerAdapter(session_or_factory)

    @classmethod
    def for_checkpointer(cls, checkpointer: CheckpointerAdapter) -> "NativeCheckpointStore":
        return cls(checkpointer=checkpointer)

    # ── session 管理 ──

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[AsyncSession]:
        source = self._source
        if isinstance(source, AsyncSession):
            yield source
            return
        if source is None:
            raise RuntimeError("NativeCheckpointStore 未配置数据库会话/工厂")
        async with source() as session:
            yield session

    @staticmethod
    def _config(task_id: str, checkpoint_id: str | None = None) -> dict[str, Any]:
        configurable: dict[str, Any] = {"thread_id": str(task_id), "checkpoint_ns": ""}
        if checkpoint_id:
            configurable["checkpoint_id"] = checkpoint_id
        return {"configurable": configurable}

    # ── 读 ──

    async def load_latest(self, task_id: str) -> CheckpointSnapshot | None:
        """任务最新原生 checkpoint（无则为 None）"""
        tup = await self._checkpointer.aget_tuple(self._config(task_id))
        return self._to_snapshot(tup, task_id) if tup is not None else None

    async def load_checkpoint(self, task_id: str, checkpoint_id: str) -> CheckpointSnapshot | None:
        """按 (task_id, checkpoint_id) 读取原生 checkpoint"""
        tup = await self._checkpointer.aget_tuple(self._config(task_id, checkpoint_id))
        return self._to_snapshot(tup, task_id) if tup is not None else None

    async def list_snapshots(self, task_id: str, limit: int | None = None) -> list[CheckpointSnapshot]:
        """任务全部原生 checkpoint（seq 倒序 = 最新在前）"""
        result: list[CheckpointSnapshot] = []
        async for tup in self._checkpointer.alist(self._config(task_id), limit=limit):
            result.append(self._to_snapshot(tup, task_id))
        return result

    async def list_checkpoints(self, task_id: str, limit: int | None = None) -> list[dict[str, Any]]:
        """任务全部 checkpoint（列表项，前端契约）"""
        return [s.to_item() for s in await self.list_snapshots(task_id, limit=limit)]

    @staticmethod
    def _to_snapshot(tup: Any, task_id: str) -> CheckpointSnapshot:
        cp = dict(tup.checkpoint or {})
        meta = dict(tup.metadata or {})
        conf = ((tup.config or {}).get("configurable") or {}) if tup.config else {}
        values = dict(cp.get("channel_values") or {})
        return CheckpointSnapshot(
            id=cp.get("id") or conf.get("checkpoint_id", ""),
            task_id=str(task_id),
            checkpoint_ns=conf.get("checkpoint_ns", ""),
            created_at=cp.get("ts"),
            event_seq_num=meta.get("step"),
            state_snapshot=_lightweight_snapshot(values),
            node=str(values.get("current_node") or ""),
            workflow_status=str(values.get("workflow_status") or ""),
            metadata=meta,
        )

    # ── 写 ──

    async def save_checkpoint(
        self,
        task_id: str,
        event_seq_num: int | None = None,
        values: dict[str, Any] | None = None,
    ) -> CheckpointSnapshot:
        """保存一个原生 checkpoint。

        - 已有原生 checkpoint：fork 当前 checkpoint（可附带 values 局部更新 channel）
        - 没有原生 checkpoint：用当前轻量 State 播种一个原生 checkpoint
        返回新 checkpoint 的快照。
        """
        thread = str(task_id)
        latest = await self._checkpointer.aget_tuple(self._config(thread))
        if latest is not None:
            new_id = await self._fork(thread, latest, values=values, seq=event_seq_num)
        else:
            new_id = await self._seed(thread, seq=event_seq_num, values=values)
        snap = await self.load_checkpoint(thread, new_id)
        if snap is None:
            raise RuntimeError(f"Native checkpoint 写入后读取失败: task={thread} id={new_id}")
        logger.info(
            "Native checkpoint saved: task=%s id=%s node=%s",
            thread, new_id, snap.node,
        )
        return snap

    async def _fork(
        self,
        thread: str,
        latest: Any,
        *,
        values: dict[str, Any] | None = None,
        seq: int | None = None,
    ) -> str:
        cp = dict(latest.checkpoint or {})
        meta = dict(latest.metadata or {})
        conf = ((latest.config or {}).get("configurable") or {}) if latest.config else {}
        parent_id = cp.get("id") or conf.get("checkpoint_id")
        checkpoint_ns = conf.get("checkpoint_ns", "")

        channel_values = dict(cp.get("channel_values") or {})
        channel_versions = dict(cp.get("channel_versions") or {})
        new_versions: dict[str, Any] = {}
        if values:
            for key, value in values.items():
                channel_values[key] = value
                new_versions[key] = self._bump_version(channel_versions.get(key))

        new_cp = {
            **cp,
            "id": str(uuid.uuid4()),
            "ts": _now_iso(),
            "channel_values": channel_values,
            "channel_versions": {**channel_versions, **new_versions},
            "updated_channels": list(values.keys()) if values else cp.get("updated_channels", []),
        }
        step = seq if seq is not None else int(meta.get("step") or 0) + 1
        new_meta = {**meta, "source": "manual", "step": step}
        await self._checkpointer.aput(
            {"configurable": {
                "thread_id": thread,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": parent_id,
            }},
            new_cp,
            new_meta,
            new_versions,
        )
        # fork 与父 checkpoint 行为等价：pending writes（如审批 __interrupt__）一并复制
        if parent_id:
            await self._checkpointer.acopy_writes(
                thread, parent_id, new_cp["id"], checkpoint_ns=checkpoint_ns,
            )
        return new_cp["id"]

    @staticmethod
    def _bump_version(current: Any) -> str:
        """把 channel 版本推进一格（原生版本号是字符串/数字，这里统一成纯数字串）。"""
        digits = str(current or "0").split(".")[0]
        try:
            base = int(digits)
        except (TypeError, ValueError):
            base = 0
        return str(base + 1)

    async def _seed(
        self,
        thread: str,
        *,
        seq: int | None = None,
        values: dict[str, Any] | None = None,
    ) -> str:
        """还没有原生 checkpoint 时：用当前轻量 State 播种一个原生 checkpoint。"""
        async with self._session() as session:
            sm = StateManager(session)
            state = await sm.load(thread)
            if state is None:
                state = LightweightState.create_for_task(thread)
                await sm.save(thread, state)
            data = state.to_dict()
        if values:
            data.update({str(k): v for k, v in values.items()})

        new_id = str(uuid.uuid4())
        checkpoint = {
            "v": 1,
            "id": new_id,
            "ts": _now_iso(),
            "channel_values": dict(data),
            "channel_versions": {k: "1" for k in data},
            "versions_seen": {},
            "updated_channels": list(data),
        }
        await self._checkpointer.aput(
            {"configurable": {"thread_id": thread, "checkpoint_ns": ""}},
            checkpoint,
            {"source": "manual", "step": seq if seq is not None else 0},
            {k: "1" for k in data},
        )
        return new_id

    # ── 恢复 / 删除 ──

    async def restore_from_checkpoint(
        self,
        task_id: str,
        checkpoint_id: str | None = None,
    ) -> LightweightState:
        """把原生 checkpoint 的快照写回 StateManager 的轻量 State。

        不传 checkpoint_id 则恢复最新。
        """
        if checkpoint_id:
            snap = await self.load_checkpoint(task_id, checkpoint_id)
            if snap is None:
                raise ValueError(f"Checkpoint {checkpoint_id} not found")
        else:
            snap = await self.load_latest(task_id)
            if snap is None:
                raise ValueError(f"No checkpoint found for task {task_id}")

        state = LightweightState.from_dict(snap.state_snapshot)
        async with self._session() as session:
            await StateManager(session).save(str(task_id), state)

        logger.info(
            "State restored from native checkpoint: task=%s checkpoint=%s",
            task_id, snap.id,
        )
        return state

    async def delete_checkpoint(self, task_id: str, checkpoint_id: str) -> bool:
        """删除单条原生 checkpoint（含其 pending writes）"""
        return await self._checkpointer.adelete_checkpoint(
            str(task_id), checkpoint_id, checkpoint_ns="",
        )
