"""
Checkpointer Adapter — 把 LangGraph BaseCheckpointSaver 落到项目数据库（P1 重写）

相比旧实现（只存 LightweightState 快照、无 pending writes、无父子链、字段错位），这里按
LangGraph 1.2.4 的真实协议逐项实现：

- `aget_tuple` / `alist`  : 读取 checkpoint + channel_values(按 blob 版本) + metadata + parent_config + pending_writes
- `aput`                  : 写入 checkpoint 本体，删除 channel_values 后单独序列化存 blob（按 channel+version）
- `aput_writes`           : 写入节点输出 / `__interrupt__` / `__resume__` 等中间写入（带 WRITES_IDX_MAP 语义）
- `adelete_thread`        : 删除该 thread 全部 checkpoint / blob / writes
- 真实序列化             : 使用 BaseCheckpointSaver.serde（JsonPlusSerializer），Interrupt 等对象可完整还原
- 同一套表结构           : SQLite(aiosqlite) 与 PostgreSQL(asyncpg) 均可用

thread_id 约定（P1 统一）: thread_id = task_id（全局统一，见 LangGraphAdapter 的 _thread_config）。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Iterator, Optional, Sequence

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    get_checkpoint_metadata,
)
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.checkpoint import (
    WorkflowCheckpoint,
    WorkflowCheckpointBlob,
    WorkflowCheckpointWrite,
)

logger = logging.getLogger("ai_runtime_os.checkpointer_adapter")

# 存储层占位类型：与 InMemorySaver 一致
_EMPTY = ("empty", b"")


class CheckpointerAdapter(BaseCheckpointSaver):
    """LangGraph BaseCheckpointSaver 的数据库实现。

    用法：
        adapter = CheckpointerAdapter(async_session_factory)
        graph = builder.compile(checkpointer=adapter)
        config = {"configurable": {"thread_id": task_id}}
    """

    def __init__(self, session_or_factory: Any):
        super().__init__()
        self._source = session_or_factory
        # 同一 adapter 实例内的写操作串行化（SQLite 单写者、避免同 thread 竞争）
        self._write_lock = asyncio.Lock()

    # ── session 管理 ──

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[AsyncSession]:
        source = self._source
        if isinstance(source, AsyncSession):
            yield source
            return
        if source is None:
            raise RuntimeError("CheckpointerAdapter 未配置数据库 session/factory")
        async with source() as session:
            yield session

    @staticmethod
    def _thread_id(config: RunnableConfig | dict | None) -> str:
        """从 config 提取 thread_id（兼容 dict 与 RunnableConfig）。"""
        if not config:
            return ""
        configurable = config.get("configurable") if isinstance(config, dict) else getattr(config, "configurable", {})
        if not configurable:
            return ""
        return configurable.get("thread_id", "") or ""

    @staticmethod
    def _conf(config: RunnableConfig | dict | None) -> dict[str, Any]:
        if not config:
            return {}
        configurable = config.get("configurable") if isinstance(config, dict) else getattr(config, "configurable", {})
        return dict(configurable or {})

    # ── 读取：单个 tuple ──

    async def aget_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        conf = self._conf(config)
        thread_id = conf.get("thread_id") or ""
        if not thread_id:
            return None
        checkpoint_ns = conf.get("checkpoint_ns", "") or ""
        checkpoint_id = conf.get("checkpoint_id")

        async with self._session() as session:
            stmt = select(WorkflowCheckpoint).where(
                WorkflowCheckpoint.thread_id == thread_id,
                WorkflowCheckpoint.checkpoint_ns == checkpoint_ns,
            )
            if checkpoint_id:
                stmt = stmt.where(WorkflowCheckpoint.checkpoint_id == checkpoint_id)
            else:
                stmt = stmt.order_by(WorkflowCheckpoint.seq.desc())
            stmt = stmt.limit(1)
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            return await self._build_tuple(session, row, thread_id, checkpoint_ns)

    async def _build_tuple(
        self,
        session: AsyncSession,
        row: WorkflowCheckpoint,
        thread_id: str,
        checkpoint_ns: str,
    ) -> CheckpointTuple:
        checkpoint: Checkpoint = self.serde.loads_typed((row.type, row.checkpoint_blob))
        metadata: CheckpointMetadata = self.serde.loads_typed((row.meta_type, row.meta_blob))

        # 按 channel_versions 载入 blob（与 InMemorySaver._load_blobs 一致：缺失 / empty 跳过）
        channel_versions = checkpoint.get("channel_versions", {}) or {}
        channel_values: dict[str, Any] = {}
        if channel_versions:
            blob_rows = (
                await session.execute(
                    select(WorkflowCheckpointBlob).where(
                        WorkflowCheckpointBlob.thread_id == thread_id,
                        WorkflowCheckpointBlob.checkpoint_ns == checkpoint_ns,
                        WorkflowCheckpointBlob.channel.in_(list(channel_versions.keys())),
                    )
                )
            ).scalars().all()
            by_key = {(b.channel, b.version): b for b in blob_rows}
            for channel, version in channel_versions.items():
                blob = by_key.get((channel, str(version)))
                if blob is None:
                    continue
                if blob.type == "empty":
                    continue
                channel_values[channel] = self.serde.loads_typed((blob.type, blob.blob))

        checkpoint = {**checkpoint, "channel_values": channel_values}

        write_rows = (
            await session.execute(
                select(WorkflowCheckpointWrite)
                .where(
                    WorkflowCheckpointWrite.thread_id == thread_id,
                    WorkflowCheckpointWrite.checkpoint_ns == checkpoint_ns,
                    WorkflowCheckpointWrite.checkpoint_id == row.checkpoint_id,
                )
                .order_by(WorkflowCheckpointWrite.task_id, WorkflowCheckpointWrite.idx)
            )
        ).scalars().all()
        pending_writes = [
            (w.task_id, w.channel, self.serde.loads_typed((w.type, w.value)))
            for w in write_rows
        ]

        parent_config = (
            {
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": row.parent_checkpoint_id,
                }
            }
            if row.parent_checkpoint_id
            else None
        )

        return CheckpointTuple(
            config={
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": row.checkpoint_id,
                }
            },
            checkpoint=checkpoint,
            metadata=metadata,
            parent_config=parent_config,
            pending_writes=pending_writes,
        )

    # ── 读取：列表 ──

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        if config is None:
            return
        conf = self._conf(config)
        thread_id = conf.get("thread_id") or ""
        if not thread_id:
            return
        checkpoint_ns_filter = conf.get("checkpoint_ns")
        checkpoint_id_filter = conf.get("checkpoint_id")
        before_conf = self._conf(before) if before else {}
        before_id = before_conf.get("checkpoint_id")

        async with self._session() as session:
            stmt = select(WorkflowCheckpoint).where(WorkflowCheckpoint.thread_id == thread_id)
            if checkpoint_ns_filter is not None:
                stmt = stmt.where(WorkflowCheckpoint.checkpoint_ns == checkpoint_ns_filter)
            if checkpoint_id_filter:
                stmt = stmt.where(WorkflowCheckpoint.checkpoint_id == checkpoint_id_filter)
            stmt = stmt.order_by(WorkflowCheckpoint.seq.desc())
            rows = (await session.execute(stmt)).scalars().all()

            count = 0
            for row in rows:
                if before_id and row.checkpoint_id >= before_id:
                    continue
                if filter:
                    meta: CheckpointMetadata = self.serde.loads_typed((row.meta_type, row.meta_blob))
                    if not all(meta.get(k) == v for k, v in filter.items()):
                        continue
                if limit is not None and count >= limit:
                    break
                count += 1
                yield await self._build_tuple(
                    session, row, thread_id, row.checkpoint_ns,
                )

    # ── 写入：checkpoint ──

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: dict[str, Any],
    ) -> RunnableConfig:
        conf = self._conf(config)
        thread_id = conf.get("thread_id") or ""
        if not thread_id:
            return config
        checkpoint_ns = conf.get("checkpoint_ns", "") or ""
        parent_id = conf.get("checkpoint_id")

        # 复制并剥离 channel_values（channel 值按版本存 blob，与 InMemorySaver 一致）
        cp_copy = checkpoint.copy()
        values: dict[str, Any] = cp_copy.pop("channel_values", {}) or {}  # type: ignore[misc]

        stored_meta = get_checkpoint_metadata(config, metadata)

        async with self._write_lock:
            async with self._session() as session:
                # 幂等：同一 checkpoint_id 已存在时先删旧行（重放 / 重试）
                existing = (
                    await session.execute(
                        select(WorkflowCheckpoint).where(
                            WorkflowCheckpoint.thread_id == thread_id,
                            WorkflowCheckpoint.checkpoint_ns == checkpoint_ns,
                            WorkflowCheckpoint.checkpoint_id == checkpoint["id"],
                        )
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    await session.delete(existing)

                for channel, version in (new_versions or {}).items():
                    version_key = str(version)
                    if channel in values:
                        blob_type, blob_bytes = self.serde.dumps_typed(values[channel])
                    else:
                        blob_type, blob_bytes = _EMPTY
                    old_blob = (
                        await session.execute(
                            select(WorkflowCheckpointBlob).where(
                                WorkflowCheckpointBlob.thread_id == thread_id,
                                WorkflowCheckpointBlob.checkpoint_ns == checkpoint_ns,
                                WorkflowCheckpointBlob.channel == channel,
                                WorkflowCheckpointBlob.version == version_key,
                            )
                        )
                    ).scalar_one_or_none()
                    if old_blob is not None:
                        await session.delete(old_blob)
                    session.add(
                        WorkflowCheckpointBlob(
                            thread_id=thread_id,
                            checkpoint_ns=checkpoint_ns,
                            channel=channel,
                            version=version_key,
                            type=blob_type,
                            blob=blob_bytes,
                        )
                    )

                row = WorkflowCheckpoint(
                    thread_id=thread_id,
                    checkpoint_ns=checkpoint_ns,
                    checkpoint_id=checkpoint["id"],
                    parent_checkpoint_id=parent_id,
                    type=self.serde.dumps_typed(cp_copy)[0],
                    checkpoint_blob=self.serde.dumps_typed(cp_copy)[1],
                    meta_type=self.serde.dumps_typed(stored_meta)[0],
                    meta_blob=self.serde.dumps_typed(stored_meta)[1],
                )
                session.add(row)
                await session.commit()

        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint["id"],
            }
        }

    # ── 写入：pending writes ──

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        conf = self._conf(config)
        thread_id = conf.get("thread_id") or ""
        checkpoint_ns = conf.get("checkpoint_ns", "") or ""
        checkpoint_id = conf.get("checkpoint_id")
        if not thread_id or not checkpoint_id:
            return

        async with self._write_lock:
            async with self._session() as session:
                for idx, (channel, value) in enumerate(writes):
                    write_idx = WRITES_IDX_MAP.get(channel, idx)
                    # 与 InMemorySaver 一致：同名非特殊写入（idx>=0）首次写入后不覆盖
                    if write_idx >= 0:
                        exists = (
                            await session.execute(
                                select(WorkflowCheckpointWrite).where(
                                    WorkflowCheckpointWrite.thread_id == thread_id,
                                    WorkflowCheckpointWrite.checkpoint_ns == checkpoint_ns,
                                    WorkflowCheckpointWrite.checkpoint_id == checkpoint_id,
                                    WorkflowCheckpointWrite.task_id == task_id,
                                    WorkflowCheckpointWrite.idx == write_idx,
                                )
                            )
                        ).scalar_one_or_none()
                        if exists is not None:
                            continue

                    value_type, value_bytes = self.serde.dumps_typed(value)
                    existing = (
                        await session.execute(
                            select(WorkflowCheckpointWrite).where(
                                WorkflowCheckpointWrite.thread_id == thread_id,
                                WorkflowCheckpointWrite.checkpoint_ns == checkpoint_ns,
                                WorkflowCheckpointWrite.checkpoint_id == checkpoint_id,
                                WorkflowCheckpointWrite.task_id == task_id,
                                WorkflowCheckpointWrite.idx == write_idx,
                            )
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        existing.channel = channel
                        existing.type = value_type
                        existing.value = value_bytes
                        existing.task_path = task_path
                    else:
                        session.add(
                            WorkflowCheckpointWrite(
                                thread_id=thread_id,
                                checkpoint_ns=checkpoint_ns,
                                checkpoint_id=checkpoint_id,
                                task_id=task_id,
                                idx=write_idx,
                                channel=channel,
                                type=value_type,
                                value=value_bytes,
                                task_path=task_path,
                            )
                        )
                await session.commit()

    # ── 删除 ──

    async def adelete_thread(self, thread_id: str) -> None:
        if not thread_id:
            return
        async with self._write_lock:
            async with self._session() as session:
                await session.execute(delete(WorkflowCheckpointWrite).where(WorkflowCheckpointWrite.thread_id == thread_id))
                await session.execute(delete(WorkflowCheckpointBlob).where(WorkflowCheckpointBlob.thread_id == thread_id))
                await session.execute(delete(WorkflowCheckpoint).where(WorkflowCheckpoint.thread_id == thread_id))
                await session.commit()
        logger.info("adelete_thread: deleted thread %s", thread_id)

    async def adelete_checkpoint(
        self,
        thread_id: str,
        checkpoint_id: str,
        checkpoint_ns: str = "",
    ) -> bool:
        """删除单条 checkpoint 及其 pending writes（blobs 由版本引用共享，保留）。"""
        if not thread_id or not checkpoint_id:
            return False
        async with self._write_lock:
            async with self._session() as session:
                await session.execute(
                    delete(WorkflowCheckpointWrite).where(
                        WorkflowCheckpointWrite.thread_id == thread_id,
                        WorkflowCheckpointWrite.checkpoint_ns == checkpoint_ns,
                        WorkflowCheckpointWrite.checkpoint_id == checkpoint_id,
                    )
                )
                result = await session.execute(
                    delete(WorkflowCheckpoint).where(
                        WorkflowCheckpoint.thread_id == thread_id,
                        WorkflowCheckpoint.checkpoint_ns == checkpoint_ns,
                        WorkflowCheckpoint.checkpoint_id == checkpoint_id,
                    )
                )
                await session.commit()
        deleted = bool(getattr(result, "rowcount", 0))
        if deleted:
            logger.info("adelete_checkpoint: deleted %s/%s", thread_id, checkpoint_id)
        return deleted

    async def acopy_writes(
        self,
        thread_id: str,
        src_checkpoint_id: str,
        dst_checkpoint_id: str,
        checkpoint_ns: str = "",
    ) -> int:
        """把某 checkpoint 的 pending writes 复制到另一个 checkpoint（fork 用）。

        fork 出来的 checkpoint 与父 checkpoint 行为等价（例如审批中断的
        `__interrupt__` write 必须一起带过来，否则从 fork 恢复会丢中断）。
        """
        if not (thread_id and src_checkpoint_id and dst_checkpoint_id):
            return 0
        async with self._write_lock:
            async with self._session() as session:
                rows = (
                    await session.execute(
                        select(WorkflowCheckpointWrite).where(
                            WorkflowCheckpointWrite.thread_id == thread_id,
                            WorkflowCheckpointWrite.checkpoint_ns == checkpoint_ns,
                            WorkflowCheckpointWrite.checkpoint_id == src_checkpoint_id,
                        )
                    )
                ).scalars().all()
                for w in rows:
                    session.add(
                        WorkflowCheckpointWrite(
                            thread_id=w.thread_id,
                            checkpoint_ns=w.checkpoint_ns,
                            checkpoint_id=dst_checkpoint_id,
                            task_id=w.task_id,
                            idx=w.idx,
                            channel=w.channel,
                            type=w.type,
                            value=w.value,
                            task_path=w.task_path,
                        )
                    )
                await session.commit()
        return len(rows)

    # ── 同步接口：LangGraph 异步执行路径不使用，显式声明不支持 ──

    def get_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        raise NotImplementedError("CheckpointerAdapter 只支持异步接口（aget_tuple/alist/aput/aput_writes）")

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        raise NotImplementedError("CheckpointerAdapter 只支持异步接口（alist）")

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: dict[str, Any],
    ) -> RunnableConfig:
        raise NotImplementedError("CheckpointerAdapter 只支持异步接口（aput）")

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        raise NotImplementedError("CheckpointerAdapter 只支持异步接口（aput_writes）")

    def delete_thread(self, thread_id: str) -> None:
        raise NotImplementedError("CheckpointerAdapter 只支持异步接口（adelete_thread）")
