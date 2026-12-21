"""
AI Runtime OS — FastAPI 应用入口
集成所有 Runtime 组件（Kernel / EventBus / SSE / Scheduler / ModelRouter / PolicyEngine / Sandbox / LoopDetector）
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.database import init_db, async_session_factory

logger = logging.getLogger("ai_runtime_os")

# ---------------------------------------------------------------------------
# Runtime Kernel — 模块级变量（通过 app.state 暴露给 API）
# ---------------------------------------------------------------------------
_kernel = None


def get_kernel():
    """获取全局 RuntimeKernel 实例（供 API 层使用）"""
    return _kernel


async def _load_runtime_config(db=None) -> dict:
    """从 runtime_settings 表加载配置，返回 dict。

    每次调用用独立短会话（读完即关闭），不把长读事务挂到进程级会话上：
    WAL 下未结束的读事务会一直持有旧快照，干扰后续 checkpoint 写入。
    """
    from app.models.settings import RuntimeSetting
    from sqlalchemy import select
    default_settings = {
        "max_concurrency": 8,
        "default_timeout_minutes": 30,
        "auto_retry_count": 2,
        "log_retention_days": 30,
        "notify_on_complete": True,
        "notify_on_failure": True,
        "cost_alert_threshold": 20.0,
        "notification_channels": ["webhook"],
    }
    try:
        if db is not None:
            result = await db.execute(select(RuntimeSetting))
            rows = {r.key: r for r in result.scalars().all()}
        else:
            async with async_session_factory() as session:
                result = await session.execute(select(RuntimeSetting))
                rows = {r.key: r for r in result.scalars().all()}
        cfg = {}
        for key, default in default_settings.items():
            row = rows.get(key)
            if row:
                raw = row.value
                if isinstance(default, bool):
                    cfg[key] = raw.lower() == "true"
                elif isinstance(default, int):
                    cfg[key] = int(raw) if raw else default
                elif isinstance(default, float):
                    cfg[key] = float(raw) if raw else default
                else:
                    cfg[key] = raw
            else:
                cfg[key] = default
        return cfg
    except Exception:
        return default_settings


async def _init_runtime_kernel():
    """初始化所有 Runtime 组件并启动 Kernel"""
    global _kernel

    # --- Lazy imports（避免模块级循环依赖）---
    from app.runtime.state_manager import StateManager
    from app.runtime.execution_engine.native_checkpoint_store import NativeCheckpointStore
    from app.runtime.model_router import default_router
    from app.runtime.scheduler import default_scheduler, Scheduler
    from app.runtime.ops_state import (
        get_shared_loop_detector,
        get_shared_policy_engine,
        get_shared_sandbox_manager,
    )
    from app.runtime.kernel import RuntimeKernel
    from app.core.event_bus import event_bus
    from app.core.sse_manager import sse_manager
    from app.services.llm_service import llm_service

    # --- 加载运行时配置（独立短会话，不占用长期会话）---
    runtime_config = await _load_runtime_config()

    # --- 基础组件 ---
    # Kernel 仅作状态聚合 / 组件健康检查入口（执行链走 Scheduler → LangGraph → TaskFinalizer）。
    # 组件用会话工厂而不是长期会话：需要时各自开短事务，避免进程级长事务占住 WAL 快照。
    state_mgr = StateManager(async_session_factory)
    # 原生 checkpoint 门面（数据只落 workflow_checkpoints 三表，经 CheckpointerAdapter 读写）
    checkpoint_store = NativeCheckpointStore(async_session_factory)
    # 运维组件用进程级共享实例：/runtime/* 运维页与执行链（NodeExecutor / LLMRunner / verify）
    # 读写同一份对象，页面展示的是真实运行数据
    policy_engine = get_shared_policy_engine()
    loop_detector = get_shared_loop_detector()
    sandbox_mgr = get_shared_sandbox_manager()

    # --- Scheduler（复用全局单例）---
    scheduler: Scheduler = default_scheduler

    # --- Kernel ---
    kernel = RuntimeKernel(
        state_manager=state_mgr,
        scheduler=scheduler,
        checkpoint_store=checkpoint_store,
        policy_engine=policy_engine,
        model_router=default_router,
        loop_detector=loop_detector,
        sandbox_manager=sandbox_mgr,
        event_bus=event_bus,
        sse_manager=sse_manager,
        llm_service=llm_service,
        runtime_config=runtime_config,
    )

    # --- 注入 Recovery Manager ---
    try:
        from app.runtime.recovery_manager import (
            FailureDetector, StateRollback, RecoveryOrchestrator,
        )
        detector = FailureDetector()
        rollback = StateRollback(checkpoint_store, state_mgr)
        recovery_mgr = RecoveryOrchestrator(detector, rollback)
        await kernel.inject_recovery_manager(recovery_mgr)
        logger.info("RecoveryOrchestrator 注入完成")
    except (ImportError, TypeError) as e:
        logger.warning(f"RecoveryOrchestrator 注入跳过: {e}")

    # --- 启动 Kernel ---
    await kernel.start()
    _kernel = kernel
    logger.info("RuntimeKernel 初始化完成")

    # --- P2: 组件装配（bootstrap DI）---
    # 把真实 LLM / 工具执行器 / 自评估 / 原生 checkpointer 注入 Scheduler 的 LangGraph 执行链。
    # P4 起唯一执行路径：Scheduler → LangGraph → TaskFinalizer（无 legacy 回退开关）。
    try:
        from app.bootstrap import bootstrap_runtime
        from app.runtime.scheduler import default_scheduler as _sched
        _components = await bootstrap_runtime(
            session_factory=async_session_factory,
            scheduler=_sched,
        )
        app.state.runtime_components = _components
        logger.info("Bootstrap 组件装配完成（P2）")
    except Exception:
        logger.exception("Bootstrap 组件装配失败（不影响降级运行）")

    # --- 启动默认 Scheduler + 注册内置 Agent Worker ---
    # 让 POST /tasks/{id}/execute 真正经「Scheduler 调度循环 → LangGraph → TaskFinalizer」执行
    try:
        if not getattr(scheduler, "_running", False):
            await scheduler.register_worker("builtin-agent-worker", ["agent", "general"])
            await scheduler.start()
        logger.info("Scheduler 已启动，内置 Agent Worker 已注册")
    except Exception:
        logger.exception("Scheduler 启动失败（任务执行将回退为进程内后台任务）")

    return kernel


async def _shutdown_runtime_kernel(kernel):
    """关闭 Runtime Kernel 并清理资源"""
    global _kernel
    try:
        from app.runtime.scheduler import default_scheduler as scheduler
        if getattr(scheduler, "_running", False):
            await scheduler.stop()
    except Exception:
        logger.exception("Scheduler 停止失败")
    await kernel.stop()
    _kernel = None
    logger.info("RuntimeKernel 已停止")


def _setup_event_bus_bridges():
    """EventBus 统一扇出：lowercase SSE / WebSocket + events 表持久化（见 app/core/event_bridge.py）。"""
    from app.core.event_bridge import install_event_bridges

    install_event_bridges(session_factory=async_session_factory)


# ============================================================================
# FastAPI 应用
# ============================================================================


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """应用生命周期：初始化 DB → 启动 Kernel → 桥接 EventBus/SSE"""
    if settings.debug:
        await init_db()
        logger.info("数据库表初始化完成")

    # 初始化 Runtime Kernel
    kernel = None
    try:
        kernel = await _init_runtime_kernel()
        app.state.kernel = kernel

        # EventBus 统一出口：SSE / WebSocket / events 表
        _setup_event_bus_bridges()
    except Exception:
        logger.exception("RuntimeKernel 初始化失败，后端将以降级模式运行")

    # Federation 后台任务（必须在事件循环内启动）
    from app.api.federation import start_federation_background
    start_federation_background()

    yield

    # 清理
    try:
        from app.core.event_bridge import uninstall_event_bridges
        await uninstall_event_bridges()
    except Exception:
        logger.warning("卸载 EventBus 桥接失败", exc_info=True)
    from app.api.federation import stop_federation_background
    try:
        await stop_federation_background()
    except Exception:
        logger.warning("停止 Federation 后台任务失败", exc_info=True)
    if kernel:
        await _shutdown_runtime_kernel(kernel)


app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs" if settings.debug else None,
    redoc_url="/redoc" if settings.debug else None,
)

# ── 全局异常处理器（开发模式：把所有异常返回 JSON detail）───
if settings.debug:
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    @app.exception_handler(Exception)
    async def _global_exc_handler(request: Request, exc: Exception):
        import traceback
        tb = traceback.format_exc()
        print(f"GLOBAL EXCEPTION: {type(exc).__name__}: {exc}\n{tb}", flush=True)
        return JSONResponse(
            status_code=500,
            content={"detail": f"{type(exc).__name__}: {str(exc)[:500]}"},
        )


# CORS — 允许前端 dev server 和 Tauri
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 注册 API 路由
from app.api.router import api_router  # noqa: E402
app.include_router(api_router, prefix=settings.api_prefix)

# 注册 Auth 路由（直接注册，绕过 router.py 排查）
from app.api.auth import router as auth_router  # noqa: E402
app.include_router(auth_router, prefix=f"{settings.api_prefix}/auth")

# 注册 WebSocket 路由
from app.api.ws import router as ws_router  # noqa: E402
app.include_router(ws_router, prefix=f"{settings.api_prefix}")


# ── 临时 WebSocket 测试端点（绕过路由，直接挂载）───
@app.websocket("/api/v1/ws-test")
async def websocket_test_endpoint(websocket: WebSocket):
    """临时测试端点，无认证，验证 WebSocket 基础功能"""
    print(f"[DEBUG] WebSocket test endpoint HIT! client={websocket.client}", flush=True)
    logger.info(f"WebSocket test endpoint HIT! client={websocket.client}")
    await websocket.accept()
    print(f"[DEBUG] WebSocket accepted!", flush=True)
    logger.info("WebSocket test endpoint connected")
    try:
        while True:
            data = await websocket.receive_text()
            await websocket.send_text(f"Echo: {data}")
    except Exception:
        logger.info("WebSocket test endpoint disconnected")


@app.get("/health")
async def health_check():
    from app.core.event_bus import event_bus
    kernel = _kernel

    kernel_status = None
    if kernel:
        ks = kernel.get_status()
        kernel_status = {
            "active_tasks": ks.active_tasks,
            "completed_tasks": ks.completed_tasks,
            "failed_tasks": ks.failed_tasks,
            "paused_tasks": ks.paused_tasks,
            "total_tasks": ks.total_tasks,
            "uptime_seconds": round(ks.uptime_seconds, 1),
            "version": ks.version,
        }
        component_statuses = kernel.get_component_statuses()
    else:
        kernel_status = None
        component_statuses = {"event_bus": "not_configured", "sse_manager": "not_configured"}

    return {
        "status": "ok",
        "app": settings.app_name,
        "version": settings.version,
        "database": "sqlite" if settings.is_sqlite else "postgresql",
        "kernel": kernel_status,
        "runtime_components": component_statuses,
    }
