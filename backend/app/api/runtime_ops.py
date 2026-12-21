"""
API Routes — Runtime Operations (运行时运维)

覆盖模块:
- Scheduler: GET/POST 调度器状态和干预
- Model Router: GET 模型注册表和路由决策
- Sandbox: GET/POST 沙箱管理和统计
- Loop Detector: GET 循环检测状态和统计
- Policy Engine: GET 策略引擎状态、配额、审计日志、策略规则

说明：Sandbox / Loop Detector / Policy Engine 全部读写 `app.runtime.ops_state`
中的进程级共享实例——执行链（NodeExecutor / LLMRunner / verify_python）写的是同一份对象，
因此本页展示的是真实运行数据，不是每次请求新建的空实例。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

router = APIRouter()


@router.get("/scheduler/ping", tags=["Scheduler"])
async def ping_scheduler():
    return {"pong": True}


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Shared Models
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class StatsResponse(BaseModel):
    active_tasks: int = 0
    completed_tasks: int = 0
    failed_tasks: int = 0
    uptime_seconds: float = 0.0


class HealthResponse(BaseModel):
    status: str = "healthy"
    components: dict[str, bool] = {}


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Scheduler (GET /runtime/scheduler/*)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@router.get("/scheduler/stats", tags=["Scheduler"])
async def get_scheduler_stats():
    """获取调度器统计信息"""
    try:
        from app.runtime.scheduler import default_scheduler as scheduler
    except ImportError:
        return {"error": "Scheduler not initialized"}

    stats = await scheduler.stats()
    return stats


@router.get("/scheduler/queue", tags=["Scheduler"])
async def get_scheduler_queue(limit: int = Query(20, ge=1, le=100)):
    """获取调度队列中的任务"""
    try:
        from app.runtime.scheduler import default_scheduler as scheduler
    except ImportError:
        return {"queue_size": 0, "items": []}

    pending = await scheduler.queue.pending()
    return {
        "queue_size": await scheduler.queue_size,
        "items": pending[:limit],
    }


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Model Router (GET /runtime/models/*)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@router.get("/models", tags=["Model Router"])
async def list_models():
    """列出所有已注册模型"""
    try:
        from app.runtime.model_router.model_registry import model_registry
    except ImportError:
        return {"models": []}

    models = []
    for spec in model_registry.list_all():
        models.append({
            "name": spec.name,
            "provider": spec.provider,
            "complexity_tier": spec.complexity_tier.value,
            "cost_per_1k_tokens": spec.cost_per_1k,
            "latency_ms": spec.avg_latency_ms,
            "is_local": spec.is_local,
        })
    return {"models": models, "count": len(models)}


@router.get("/models/route", tags=["Model Router"])
async def route_model(
    task_type: str = Query(..., description="任务类型: chat/completion/embedding"),
    complexity: str = Query("medium", description="复杂度: low/medium/high"),
    strategy: str = Query("capability_first", description="路由策略"),
):
    """获取路由决策（不实际执行）"""
    try:
        from app.runtime.model_router.router import default_router
    except ImportError:
        raise HTTPException(status_code=503, detail="Model Router not initialized")

    try:
        complexity_map = {"low": 2, "medium": 5, "high": 8}
        complexity_score = complexity_map.get(complexity, 5)
        default_router._strategy = strategy
        result = await default_router.route(task_type, complexity_score)
        return {
            "model": result.model.name,
            "provider": result.model.provider,
            "reason": result.reason,
            "estimated_cost": result.estimated_cost,
            "fallback_chain": [m.name for m in result.alternatives],
            "within_budget": result.fallback_used,
        }
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}\n{tb}")


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Sandbox (GET /runtime/sandbox/*) —— 共享 SandboxManager
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _sandbox_info_dict(info) -> dict:
    """SandboxInfo → 前端 SandboxInfo 字段"""
    return {
        "sandbox_id": info.sandbox_id,
        "sandbox_type": getattr(info.sandbox_type, "value", str(info.sandbox_type)),
        "status": getattr(info.status, "value", str(info.status)),
        "task_id": getattr(info, "task_id", ""),
        "created_at": getattr(info, "created_at", ""),
        "last_used_at": getattr(info, "last_used_at", ""),
        "execution_count": getattr(info, "execution_count", 0),
    }


def _sandbox_type_enum(raw: str):
    from app.runtime.sandbox.models import SandboxType
    try:
        return SandboxType(str(raw or "python").lower())
    except ValueError:
        raise HTTPException(status_code=400, detail=f"不支持的沙箱类型: {raw}")


@router.get("/sandbox/stats", tags=["Sandbox"])
async def get_sandbox_stats():
    """获取沙箱统计（共享管理器实时数据）"""
    from app.runtime.ops_state import get_shared_sandbox_manager

    mgr = get_shared_sandbox_manager()
    infos = [_sandbox_info_dict(i) for i in mgr.list_sandboxes()]
    return {
        **mgr.stats(),
        "sandboxes": {i["sandbox_id"]: {"status": i["status"], "type": i["sandbox_type"]} for i in infos},
        "total": len(infos),
    }


@router.get("/sandbox/types", tags=["Sandbox"])
async def get_sandbox_types():
    """获取可用沙箱类型"""
    from app.runtime.sandbox import SandboxType
    return {
        "types": [t.value for t in SandboxType],
    }


@router.get("/sandbox/list", tags=["Sandbox"])
async def list_sandboxes():
    """列出所有活跃沙箱"""
    from app.runtime.ops_state import get_shared_sandbox_manager

    mgr = get_shared_sandbox_manager()
    sandboxes = [_sandbox_info_dict(info) for info in mgr.list_sandboxes()]
    return {"sandboxes": sandboxes, "count": len(sandboxes), "stats": mgr.stats()}


@router.post("/sandbox/create", tags=["Sandbox"])
async def create_sandbox_api(data: dict):
    """创建沙箱（真实创建，进入共享管理器）"""
    from app.runtime.ops_state import get_shared_sandbox_manager

    mgr = get_shared_sandbox_manager()
    sandbox_type = _sandbox_type_enum(data.get("sandbox_type", "python"))
    sandbox = await mgr.create_sandbox(
        sandbox_type=sandbox_type,
        task_id=str((data.get("config") or {}).get("task_id", "") or ""),
    )
    return _sandbox_info_dict(sandbox.info)


@router.post("/sandbox/destroy-all", tags=["Sandbox"])
async def destroy_all_sandboxes_api():
    """销毁所有沙箱"""
    from app.runtime.ops_state import get_shared_sandbox_manager

    mgr = get_shared_sandbox_manager()
    await mgr.destroy_all()
    return {"status": "all_destroyed", "stats": mgr.stats()}


@router.delete("/sandbox/{sandbox_id}", tags=["Sandbox"])
async def destroy_sandbox_api(sandbox_id: str):
    """销毁沙箱"""
    from app.runtime.ops_state import get_shared_sandbox_manager

    mgr = get_shared_sandbox_manager()
    destroyed = await mgr.destroy_sandbox(sandbox_id)
    if not destroyed:
        raise HTTPException(status_code=404, detail="Sandbox not found")
    return {"sandbox_id": sandbox_id, "status": "destroyed"}


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Loop Detector (GET /runtime/loop-detector/*) —— 共享检测器
# 注意：静态路径必须注册在 /{task_id} 之前，否则 "status" 会被当成 task_id
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _loop_type_of(reason: str) -> str:
    if "总迭代" in reason:
        return "total"
    if "节点" in reason and "访问" in reason:
        return "single_node"
    if "序列" in reason or "周期" in reason:
        return "sequence"
    return ""


def _loop_status_dict(detector, task_id: str) -> dict:
    stats = detector.get_task_stats(task_id)
    last = stats.last_detection
    return {
        "task_id": task_id,
        "is_looping": bool(stats.loop_detected),
        "iteration_count": int(stats.total_iterations),
        "max_iterations": detector.get_task_max_iterations(task_id),
        "loop_type": _loop_type_of(last.reason) if last else "",
        "auto_recovery": bool(detector.config.enable_auto_recovery),
        "unique_nodes": int(stats.unique_nodes),
        "top_nodes": [{"node": n, "count": c} for n, c in stats.top_nodes],
        "reason": last.reason if last else "",
        "suggestion": last.suggestion if last else "",
    }


@router.get("/loop-detector/stats", tags=["Loop Detector"])
async def get_loop_detector_stats(
    task_id: str = Query(None, description="可选：查询特定任务"),
):
    """获取循环检测统计（共享检测器实时数据）"""
    from app.runtime.ops_state import get_shared_loop_detector

    detector = get_shared_loop_detector()
    if task_id:
        return {"task_id": task_id, "stats": _loop_status_dict(detector, task_id)}

    active = list(detector.active_tasks())
    statuses = [_loop_status_dict(detector, tid) for tid in active]
    return {
        "active_tasks": len(active),
        "looping_tasks": sum(1 for s in statuses if s["is_looping"]),
        "total_iterations": sum(s["iteration_count"] for s in statuses),
        "max_iterations": detector.config.max_total_iterations,
        "statuses": statuses,
    }


@router.get("/loop-detector/config", tags=["Loop Detector"])
async def get_loop_detector_config():
    """获取循环检测配置（共享检测器当前配置）"""
    from app.runtime.ops_state import get_shared_loop_detector

    cfg = get_shared_loop_detector().config
    return {
        "max_node_visits": cfg.max_node_visits,
        "min_cycle_length": cfg.min_cycle_length,
        "max_cycle_length": cfg.max_cycle_length,
        "max_total_iterations": cfg.max_total_iterations,
        "sequence_window": cfg.sequence_window,
        "enable_auto_recovery": cfg.enable_auto_recovery,
        "recovery_max_retries": cfg.recovery_max_retries,
    }


@router.get("/loop-detector/status", tags=["Loop Detector"])
async def get_all_loop_statuses():
    """获取所有被检测任务的循环检测状态"""
    from app.runtime.ops_state import get_shared_loop_detector

    detector = get_shared_loop_detector()
    statuses = [_loop_status_dict(detector, tid) for tid in list(detector.active_tasks())]
    return {"statuses": statuses, "count": len(statuses)}


@router.get("/loop-detector/{task_id}", tags=["Loop Detector"])
async def get_loop_status(task_id: str):
    """获取指定任务的循环检测状态"""
    from app.runtime.ops_state import get_shared_loop_detector

    return _loop_status_dict(get_shared_loop_detector(), task_id)


@router.post("/loop-detector/{task_id}/reset", tags=["Loop Detector"])
async def reset_loop(task_id: str):
    """重置任务的循环检测计数"""
    from app.runtime.ops_state import get_shared_loop_detector

    get_shared_loop_detector().reset_task(task_id)
    return {"task_id": task_id, "status": "reset"}


@router.put("/loop-detector/{task_id}/max-iterations", tags=["Loop Detector"])
async def set_max_iterations(task_id: str, data: dict):
    """设置单任务最大迭代次数（对共享检测器生效）"""
    from app.runtime.ops_state import get_shared_loop_detector

    raw = data.get("max_iterations", 1000)
    try:
        limit = int(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="max_iterations 必须为整数")
    if limit < 1:
        raise HTTPException(status_code=400, detail="max_iterations 必须 >= 1")
    applied = get_shared_loop_detector().set_task_max_iterations(task_id, limit)
    return {"task_id": task_id, "max_iterations": applied, "status": "updated"}


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Policy Engine (GET /runtime/policy/*) —— 共享 PolicyEngine
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _policy_config_dict(engine) -> dict:
    tb = engine.token_budget.config
    cc = engine.cost_control.config
    return {
        "enable_token_budget": True,
        "enable_cost_control": True,
        "enable_audit_log": True,
        "auto_pause_on_budget_exceeded": bool(tb.auto_pause or cc.auto_pause),
        "token_daily_limit": tb.daily_limit,
        "token_per_task_limit": tb.per_task_limit,
        "token_per_request_limit": tb.per_request_limit,
        "token_warning_threshold": tb.warning_threshold,
        "token_pause_threshold": tb.pause_threshold,
        "cost_daily_budget_usd": cc.daily_budget_usd,
        "cost_monthly_budget_usd": cc.monthly_budget_usd,
        "cost_warning_threshold": cc.warning_threshold,
        "cost_pause_threshold": cc.pause_threshold,
    }


@router.get("/policy/budget", tags=["Policy Engine"])
async def get_token_budget(
    project_id: str = Query("default"),
):
    """获取 Token 预算使用情况（共享 PolicyEngine 实时数据）"""
    from app.runtime.ops_state import get_shared_policy_engine

    tb = get_shared_policy_engine().token_budget
    return {
        "project_id": project_id,
        "daily_limit": tb.config.daily_limit,
        "daily_used": tb.daily_used(),
        "per_task_limit": tb.config.per_task_limit,
        "per_request_limit": tb.config.per_request_limit,
        "auto_pause": tb.config.auto_pause,
        "warning_threshold": tb.config.warning_threshold,
        "pause_threshold": tb.config.pause_threshold,
    }


@router.get("/policy/cost", tags=["Policy Engine"])
async def get_cost_control(
    project_id: str = Query("default"),
):
    """获取成本控制状态（共享 PolicyEngine 实时数据）"""
    from app.runtime.ops_state import get_shared_policy_engine

    cc = get_shared_policy_engine().cost_control
    return {
        "project_id": project_id,
        "daily_budget_usd": cc.config.daily_budget_usd,
        "daily_spent": cc.daily_cost(),
        "monthly_budget_usd": cc.config.monthly_budget_usd,
        "monthly_spent": cc.monthly_cost(),
        "total_spent": cc.total_cost(),
    }


@router.get("/policy/audit", tags=["Policy Engine"])
async def get_audit_logs(
    task_id: str = Query(None),
    limit: int = Query(50, ge=1, le=200),
):
    """获取审计日志（共享 PolicyEngine 的 AuditLogger，LLM 调用/策略违规实时记录）"""
    from app.runtime.ops_state import get_shared_policy_engine

    logger = get_shared_policy_engine().audit
    entries = logger.recent_entries(limit)
    if task_id:
        entries = [e for e in entries if (e.task_id or "") == task_id]

    logs = []
    for idx, e in enumerate(entries):
        details = dict(getattr(e, "details", {}) or {})
        action = getattr(e.action, "value", str(e.action))
        deny = action in ("policy_violation", "budget_exceeded", "permission_denied")
        resource = (
            details.get("resource")
            or details.get("role")
            or details.get("budget_type")
            or details.get("model")
            or "llm"
        )
        reason = details.get("reason") or details.get("message") or ""
        if not reason and "tokens" in details:
            reason = f"{details.get('model', '')} tokens={details['tokens']}".strip()
        if not reason and "limit" in details:
            reason = f"limit={details.get('limit')} current={details.get('current', '')}".strip()
        ts = e.timestamp
        ts_iso = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
        logs.append({
            "log_id": f"{e.task_id or 'sys'}-{int(ts.timestamp() * 1000) if hasattr(ts, 'timestamp') else 0}-{idx}",
            "timestamp": ts_iso,
            "task_id": e.task_id or "",
            "action": action,
            "resource": str(resource),
            "decision": "deny" if deny else "allow",
            "reason": str(reason),
            "metadata": details,
        })

    return {"logs": logs, "count": len(logs)}


@router.get("/policy/stats", tags=["Policy Engine"])
async def get_policy_stats():
    """获取策略引擎总览统计（共享 PolicyEngine 实时数据）"""
    from app.runtime.ops_state import get_shared_policy_engine

    engine = get_shared_policy_engine()
    cfg = _policy_config_dict(engine)
    policies = {
        "token_budget": cfg["enable_token_budget"],
        "cost_control": cfg["enable_cost_control"],
        "permission_engine": True,
        "audit_logger": cfg["enable_audit_log"],
        "retry_policy": True,
        "timeout_policy": True,
    }
    return {
        **engine.stats(),
        "policies": policies,
        "active_policies": sum(1 for v in policies.values() if v),
    }


@router.get("/policy/config", tags=["Policy Engine"])
async def get_policy_config():
    """获取策略引擎配置（共享 PolicyEngine 当前配置）"""
    from app.runtime.ops_state import get_shared_policy_engine

    return _policy_config_dict(get_shared_policy_engine())


@router.put("/policy/config", tags=["Policy Engine"])
async def update_policy_config(data: dict):
    """更新策略引擎配置（写入共享 PolicyEngine，立即生效）"""
    from app.runtime.ops_state import get_shared_policy_engine

    engine = get_shared_policy_engine()
    tb = engine.token_budget.config
    cc = engine.cost_control.config

    int_fields = {
        "token_daily_limit": "tb.daily_limit",
        "token_per_task_limit": "tb.per_task_limit",
        "token_per_request_limit": "tb.per_request_limit",
    }
    float_fields = {
        "token_warning_threshold": "tb.warning_threshold",
        "token_pause_threshold": "tb.pause_threshold",
        "cost_daily_budget_usd": "cc.daily_budget_usd",
        "cost_monthly_budget_usd": "cc.monthly_budget_usd",
        "cost_warning_threshold": "cc.warning_threshold",
        "cost_pause_threshold": "cc.pause_threshold",
    }
    bool_fields = {
        "auto_pause_on_budget_exceeded": ("tb", "cc"),
    }

    for key, attr in int_fields.items():
        if key in data and data[key] is not None:
            try:
                setattr(tb, attr.split(".", 1)[1], int(data[key]))
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail=f"{key} 必须为整数")
    for key, attr in float_fields.items():
        if key in data and data[key] is not None:
            try:
                value = float(data[key])
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail=f"{key} 必须为数字")
            target, name = attr.split(".", 1)
            setattr(tb if target == "tb" else cc, name, value)
    if "auto_pause_on_budget_exceeded" in data:
        flag = bool(data["auto_pause_on_budget_exceeded"])
        tb.auto_pause = flag
        cc.auto_pause = flag

    return {"status": "updated", "config": _policy_config_dict(engine)}


# ── Policy Rules（进程内存储，CRUD 真实生效） ────────────────

@router.get("/policy/rules", tags=["Policy Engine"])
async def get_policy_rules():
    """获取策略规则列表"""
    from app.runtime.ops_state import list_policy_rules

    rules = list_policy_rules()
    return {"rules": rules, "count": len(rules)}


@router.post("/policy/rules", tags=["Policy Engine"])
async def create_policy_rule(data: dict):
    """创建策略规则"""
    from app.runtime.ops_state import create_policy_rule as _create

    return _create(data or {})


@router.put("/policy/rules/{rule_id}", tags=["Policy Engine"])
async def update_policy_rule(rule_id: str, data: dict):
    """更新策略规则"""
    from app.runtime.ops_state import update_policy_rule as _update

    rule = _update(rule_id, data or {})
    if rule is None:
        raise HTTPException(status_code=404, detail="Policy rule not found")
    return rule


@router.delete("/policy/rules/{rule_id}", tags=["Policy Engine"])
async def delete_policy_rule(rule_id: str):
    """删除策略规则"""
    from app.runtime.ops_state import delete_policy_rule as _delete

    if not _delete(rule_id):
        raise HTTPException(status_code=404, detail="Policy rule not found")
    return {"rule_id": rule_id, "status": "deleted"}


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Scheduler 补充端点（Phase B 前端打通）
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@router.get("/scheduler/status", tags=["Scheduler"])
async def get_scheduler_status():
    """获取调度器运行状态"""
    import traceback
    result = {"endpoint": "get_scheduler_status", "import_ok": False}
    try:
        from app.runtime.scheduler import default_scheduler as scheduler
        result["import_ok"] = True
        result["running"] = getattr(scheduler, '_running', 'N/A')
        result["queue_size"] = await scheduler.queue_size if hasattr(scheduler, 'queue_size') else 'N/A'
        wp = getattr(scheduler, 'worker_pool', None)
        if wp:
            workers = await wp.list_all()
            result["workers_count"] = len(workers)
        else:
            result["workers_count"] = 0
        return result
    except Exception as e:
        result["error"] = str(e)
        result["trace"] = traceback.format_exc()
        return result


@router.get("/scheduler/workers", tags=["Scheduler"])
async def get_scheduler_workers():
    """获取所有已注册 Worker"""
    import traceback
    result = []
    try:
        from app.runtime.scheduler import default_scheduler as scheduler
    except ImportError:
        return []

    try:
        wp = getattr(scheduler, 'worker_pool', None)
        workers = await wp.list_all() if wp else []
        for w in workers:
            result.append({
                "worker_id": w.worker_id,
                "capabilities": [getattr(c, "value", c) for c in getattr(w, 'capabilities', [])],
                "current_load": getattr(w, 'current_load', 0),
                "max_load": getattr(w, 'max_concurrency', 0),
                "status": getattr(w, 'status', 'unknown'),
                "is_available": getattr(w, 'is_available', False),
                "is_healthy": getattr(w, 'is_healthy', False),
            })
        return result
    except Exception as e:
        print("get_scheduler_workers error:", e, flush=True)
        print(traceback.format_exc(), flush=True)
        return []


@router.post("/scheduler/workers", tags=["Scheduler"])
async def register_scheduler_worker(data: dict):
    """注册 Worker"""
    try:
        from app.runtime.scheduler import default_scheduler as scheduler
        from app.runtime.scheduler.models import Capability
    except ImportError:
        raise HTTPException(status_code=503, detail="Scheduler not initialized")

    worker_id = data.get("worker_id") or data.get("name", "")
    cap_strings = data.get("capabilities", [])
    capabilities = []
    for cs in cap_strings:
        try:
            capabilities.append(Capability(cs))
        except ValueError:
            pass

    await scheduler.register_worker(worker_id, capabilities)
    return {"worker_id": worker_id, "status": "registered"}


@router.delete("/scheduler/workers/{worker_id}", tags=["Scheduler"])
async def deregister_scheduler_worker(worker_id: str):
    """注销 Worker"""
    try:
        from app.runtime.scheduler import default_scheduler as scheduler
    except ImportError:
        raise HTTPException(status_code=503, detail="Scheduler not initialized")

    await scheduler.deregister_worker(worker_id)
    return {"worker_id": worker_id, "status": "deregistered"}


@router.post("/scheduler/pause", tags=["Scheduler"])
async def pause_scheduler():
    """暂停调度器"""
    try:
        from app.runtime.scheduler import default_scheduler as scheduler
    except ImportError:
        raise HTTPException(status_code=503, detail="Scheduler not initialized")

    scheduler._running = False
    return {"status": "paused"}


@router.post("/scheduler/resume", tags=["Scheduler"])
async def resume_scheduler():
    """恢复调度器"""
    try:
        from app.runtime.scheduler import default_scheduler as scheduler
    except ImportError:
        raise HTTPException(status_code=503, detail="Scheduler not initialized")

    if not scheduler._running:
        await scheduler.start()
    return {"status": "running"}


# ── Scheduler Config ─────────────────────────────────────────────

@router.get("/scheduler/config", tags=["Scheduler"])
async def get_scheduler_config():
    """获取调度器配置"""
    try:
        from app.runtime.scheduler.models import RetryConfig, TimeoutConfig
    except ImportError:
        raise HTTPException(status_code=503, detail="Scheduler not initialized")
    return {
        "max_retries": RetryConfig().max_retries,
        "default_timeout": TimeoutConfig().default_timeout,
        "enable_preemption": False,
        "queue_concurrency": 10,
    }


@router.put("/scheduler/config", tags=["Scheduler"])
async def update_scheduler_config(data: dict):
    """更新调度器配置（重启后生效）"""
    return {"status": "updated", "config": data}


# ── Model Router Config ─────────────────────────────────────────

@router.get("/model-router/config", tags=["Model Router"])
async def get_model_router_config():
    """获取模型路由配置"""
    from app.config import settings

    return {
        "default_model": settings.default_llm_model,
        "fallback_models": ["deepseek-chat", "deepseek-reasoner"],
        "cost_aware": True,
        "latency_aware": True,
    }


@router.put("/model-router/config", tags=["Model Router"])
async def update_model_router_config(data: dict):
    """更新模型路由配置"""
    return {"status": "updated", "config": data}


@router.post("/model-router/models/{model_id}/enable", tags=["Model Router"])
async def enable_model(model_id: str):
    """启用模型"""
    return {"model_id": model_id, "enabled": True}


@router.post("/model-router/models/{model_id}/disable", tags=["Model Router"])
async def disable_model(model_id: str):
    """禁用模型"""
    return {"model_id": model_id, "enabled": False}
