"""
AI Runtime OS — 数据库引擎（SQLAlchemy async）
开发默认用 SQLite，生产切换到 PostgreSQL
"""
from __future__ import annotations

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings

# SQLite 并发写：原生 checkpointer 每个节点都会写 checkpoint 三表，EventBus 落库、
# TaskFinalizer、API 读请求也在同时用连接。默认 rollback journal + 5s 超时在并发下
# 会出现 "database is locked"；WAL + 30s busy_timeout 让读写互不阻塞。
_SQLITE_TIMEOUT_SECONDS = 30

engine = create_async_engine(
    settings.database_url,
    echo=settings.debug,
    # aiosqlite 异步驱动不需要 check_same_thread（仅同步 sqlite 需要）
    connect_args={"timeout": _SQLITE_TIMEOUT_SECONDS} if settings.is_sqlite else {},
)


if settings.is_sqlite:
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, connection_record):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        try:
            # busy_timeout 必须先设：之后所有 PRAGMA / 语句在锁冲突时才会等待而不是立即报错
            cursor.execute(f"PRAGMA busy_timeout={_SQLITE_TIMEOUT_SECONDS * 1000}")
            cursor.execute("PRAGMA synchronous=NORMAL")
            # journal_mode 是持久化到库文件的设置，只需首次切换成功；新连接在其它连接
            # 持锁时执行它可能直接拿到 SQLITE_BUSY，这里容错（失败说明已是 WAL 或稍后重试）
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
            except Exception:
                pass
        finally:
            cursor.close()

async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    """所有 ORM 模型的基类"""
    pass


async def get_db() -> AsyncSession:  # type: ignore[misc]
    """FastAPI 依赖注入：每次请求提供数据库会话"""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def init_db() -> None:
    """创建所有表（开发用，生产用 Alembic 迁移）"""
    # 确保所有模型已注册到 Base.metadata
    import app.models.agent  # noqa: F401
    import app.models.project  # noqa: F401  # Project 在 Issue 之前
    import app.models.issue  # noqa: F401   # Issue 在 Task 之前（Task 引用 Issue）
    import app.models.comment  # noqa: F401 # Comment 引用 Issue
    import app.models.issue_attachment  # noqa: F401
    import app.models.user  # noqa: F401   # User 在 Task/Tenant 之前
    import app.models.task  # noqa: F401
    import app.models.event  # noqa: F401
    import app.models.pipeline  # noqa: F401
    import app.models.artifact  # noqa: F401
    import app.models.skill  # noqa: F401
    import app.models.memory  # noqa: F401
    import app.models.settings  # noqa: F401
    import app.models.tool  # noqa: F401
    import app.models.context  # noqa: F401
    import app.models.checkpoint  # noqa: F401  # LangGraph 原生 checkpoint 三表（P1）

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_migrate_db)


def _migrate_db(conn) -> None:
    """开发环境自动迁移：为已有表添加缺失列（无 Alembic 时的折中方案）"""
    import sqlalchemy as sa

    inspector = sa.inspect(conn)
    # (table, column_name, column_type_sql, default_value)
    migrations: list[tuple[str, str, str, str]] = [
        ("agents", "model_mode", "VARCHAR(16)", "'bound'"),
        ("agents", "system_prompt", "TEXT", "NULL"),
        ("tasks", "issue_id", "UUID", "NULL"),
        ("tasks", "parent_task_id", "UUID", "NULL"),
        ("pipeline_runs", "result", "TEXT", "NULL"),
        ("pipeline_runs", "error", "TEXT", "NULL"),
        ("pipeline_runs", "step_states", "JSON", "NULL"),
    ]

    for table, col_name, col_type, default_val in migrations:
        if table not in inspector.get_table_names():
            continue
        existing_cols = [c["name"] for c in inspector.get_columns(table)]
        if col_name not in existing_cols:
            if default_val == "NULL":
                conn.execute(
                    sa.text(
                        f"ALTER TABLE {table} ADD COLUMN {col_name} "
                        f"{col_type}"
                    )
                )
            else:
                conn.execute(
                    sa.text(
                        f"ALTER TABLE {table} ADD COLUMN {col_name} "
                        f"{col_type} NOT NULL DEFAULT {default_val}"
                    )
                )

    _rebuild_events_table_if_needed(conn)


def _rebuild_events_table_if_needed(conn) -> None:
    """把旧库 events.id 从 BIGINT 迁回 INTEGER（SQLite 自增主键的唯一形态）。

    历史 DDL 把 events.id 建成了 `BIGINT NOT NULL PRIMARY KEY`。SQLite 只对
    `INTEGER PRIMARY KEY` 做 rowid 自增，BIGINT 主键 INSERT 不带 id 会直接
    `NOT NULL constraint failed: events.id`；而 TaskFinalizer 的异常保护会把
    这个错吞掉，表现为任务卡在 running、审批状态永远不落库。
    """
    import sqlalchemy as sa

    inspector = sa.inspect(conn)
    if "events" not in inspector.get_table_names():
        return
    cols = {c["name"]: c for c in inspector.get_columns("events")}
    id_col = cols.get("id")
    if id_col is None:
        return
    id_type = str(id_col["type"]).upper()
    if "BIGINT" not in id_type:
        return

    # SQLite 无法 ALTER COLUMN，走「建新表 → 拷数据 → 删旧表 → 改名」
    conn.execute(sa.text("ALTER TABLE events RENAME TO events_legacy"))
    conn.execute(sa.text(
        """
        CREATE TABLE events (
            id INTEGER NOT NULL,
            task_id CHAR(32),
            event_type VARCHAR(64) NOT NULL,
            event_payload JSON NOT NULL,
            produced_at DATETIME NOT NULL,
            produced_by VARCHAR(128),
            PRIMARY KEY (id),
            FOREIGN KEY(task_id) REFERENCES tasks (id)
        )
        """
    ))
    conn.execute(sa.text(
        """
        INSERT INTO events (id, task_id, event_type, event_payload, produced_at, produced_by)
        SELECT id, task_id, event_type, event_payload, produced_at, produced_by FROM events_legacy
        """
    ))
    conn.execute(sa.text("DROP TABLE events_legacy"))
