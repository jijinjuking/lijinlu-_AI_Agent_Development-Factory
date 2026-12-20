"""
LangGraph 原生 Checkpoint 持久化模型（P1）

与既有 `TaskCheckpoint`（只存 LightweightState 快照，供 AgentExecutor 使用）并存：
- `WorkflowCheckpoint`       : LangGraph Checkpoint 本体（不含 channel_values）+ 元数据 + 父 checkpoint id
- `WorkflowCheckpointBlob`   : 按 (channel, version) 存储的 channel 值（与 InMemorySaver 同语义）
- `WorkflowCheckpointWrite`  : pending writes（`__interrupt__` / `__resume__` / 节点输出）

设计目标：
- 真实序列化（BaseCheckpointSaver.serde，msgpack/jsonplus），可恢复 Interrupt 对象
- 支持父子 checkpoint 链、节点内多 pending writes、并行任务 task_id 隔离
- 同一套模型同时跑 SQLite（aiosqlite）与 PostgreSQL（asyncpg）
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, LargeBinary, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow


class WorkflowCheckpoint(Base):
    """LangGraph checkpoint 主表"""

    __tablename__ = "workflow_checkpoints"
    __table_args__ = (
        UniqueConstraint(
            "thread_id", "checkpoint_ns", "checkpoint_id",
            name="uq_workflow_checkpoints_thread_ns_cp",
        ),
    )

    # 自增 seq 用于稳定排序（等价于 InMemorySaver 按 checkpoint_id/uuid6 排序）
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    checkpoint_ns: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    checkpoint_id: Mapped[str] = mapped_column(String(128), nullable=False)
    parent_checkpoint_id: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # 序列化后的 Checkpoint（不含 channel_values，channel 值在 blob 表）
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    checkpoint_blob: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)

    # 序列化后的 CheckpointMetadata
    meta_type: Mapped[str] = mapped_column(String(32), nullable=False)
    meta_blob: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )


class WorkflowCheckpointBlob(Base):
    """按 channel + version 存储的 channel 值（保留历史版本，支持恢复与并行合并）"""

    __tablename__ = "workflow_checkpoint_blobs"

    thread_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    checkpoint_ns: Mapped[str] = mapped_column(String(128), primary_key=True, default="")
    channel: Mapped[str] = mapped_column(String(128), primary_key=True)
    version: Mapped[str] = mapped_column(String(64), primary_key=True)

    type: Mapped[str] = mapped_column(String(32), nullable=False)  # "empty" 表示该版本无值
    blob: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, default=b"")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )


class WorkflowCheckpointWrite(Base):
    """pending writes（节点输出 / interrupt / resume 等中间写入）"""

    __tablename__ = "workflow_checkpoint_writes"

    thread_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    checkpoint_ns: Mapped[str] = mapped_column(String(128), primary_key=True, default="")
    checkpoint_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    idx: Mapped[int] = mapped_column(Integer, primary_key=True)

    channel: Mapped[str] = mapped_column(String(128), nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    value: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, default=b"")
    task_path: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )
