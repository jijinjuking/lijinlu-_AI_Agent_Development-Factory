"""
Pipelines API — 流程编排（真实数据库 + 后台步骤执行）
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db, async_session_factory
from app.models.pipeline import PipelineTemplate, PipelineRun
from app.schemas.pipeline import (
    PipelineTemplateResponse, PipelineTemplateCreate, PipelineRunResponse, PipelineRunRequest,
)
from app.api._orm import tpl_to_dict, run_to_dict

router = APIRouter()


# ---- 根路由 ----

@router.get("", response_model=list[PipelineRunResponse])
async def list_pipelines(db: AsyncSession = Depends(get_db)):
    """获取 Pipeline 列表（Runs）"""
    return await list_runs(status=None, db=db)


# ---- Templates ----

@router.get("/templates", response_model=list[PipelineTemplateResponse])
async def list_templates(
    category: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(PipelineTemplate)
    if category:
        stmt = stmt.where(PipelineTemplate.category == category)
    result = await db.execute(stmt)
    return [tpl_to_dict(t) for t in result.scalars().all()]


@router.get("/templates/{template_id}", response_model=PipelineTemplateResponse)
async def get_template(template_id: str, db: AsyncSession = Depends(get_db)):
    uid = uuid.UUID(template_id)
    result = await db.execute(select(PipelineTemplate).where(PipelineTemplate.id == uid))
    t = result.scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail="Template not found")
    return tpl_to_dict(t)


@router.post("/templates", response_model=PipelineTemplateResponse, status_code=201)
async def create_template(body: PipelineTemplateCreate, db: AsyncSession = Depends(get_db)):
    tpl = PipelineTemplate(
        name=body.name, description=body.description,
        icon=body.icon, category=body.category,
        tags=",".join(body.tags) if body.tags else "",
        steps_json=[s.model_dump() for s in body.steps],
    )
    db.add(tpl)
    await db.commit()
    await db.refresh(tpl)
    return tpl_to_dict(tpl)


@router.put("/templates/{template_id}", response_model=PipelineTemplateResponse)
async def update_template(template_id: str, body: PipelineTemplateCreate, db: AsyncSession = Depends(get_db)):
    uid = uuid.UUID(template_id)
    result = await db.execute(select(PipelineTemplate).where(PipelineTemplate.id == uid))
    tpl = result.scalar_one_or_none()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found")
    tpl.name = body.name
    tpl.description = body.description
    tpl.icon = body.icon
    tpl.category = body.category
    tpl.tags = ",".join(body.tags) if body.tags else ""
    tpl.steps_json = [s.model_dump() for s in body.steps]
    tpl.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(tpl)
    return tpl_to_dict(tpl)


# ---- Runs ----

@router.get("/runs", response_model=list[PipelineRunResponse])
async def list_runs(
    status: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(PipelineRun).order_by(PipelineRun.started_at.desc())
    if status:
        stmt = stmt.where(PipelineRun.status == status)
    result = await db.execute(stmt)
    return [run_to_dict(r) for r in result.scalars().all()]


@router.get("/runs/{run_id}", response_model=PipelineRunResponse)
async def get_run(run_id: str, db: AsyncSession = Depends(get_db)):
    uid = uuid.UUID(run_id)
    result = await db.execute(select(PipelineRun).where(PipelineRun.id == uid))
    r = result.scalar_one_or_none()
    if not r:
        raise HTTPException(status_code=404, detail="Run not found")
    return run_to_dict(r)


# ══════════════════════════════════════════════════════════════
# Pipeline 执行内核
# ══════════════════════════════════════════════════════════════

#: 同时运行的 pipeline 后台任务（run_id → asyncio.Task）；用于 resume 去重
_active_runs: dict[str, asyncio.Task] = {}

#: 步骤 type → agent.role 默认值（模板里 agent_role 为空或存了 UUID 时的兜底）
_STEP_TYPE_DEFAULT_ROLE: dict[str, str] = {
    "review": "reviewer",
    "deploy": "deployer",
}

#: 运行中/暂停态的 run 状态集合
_LIVE_RUN_STATUSES = frozenset({"running", "paused"})


def _compute_duration_ms(started, finished) -> int:
    """耗时 ms（SQLite 读回 naive datetime 按 UTC 处理）。"""
    if not started or not finished:
        return 0
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    if finished.tzinfo is None:
        finished = finished.replace(tzinfo=timezone.utc)
    return max(0, int((finished - started).total_seconds() * 1000))


def _normalize_steps(raw_steps: list | None) -> list[dict]:
    """模板 steps_json 规范化：缺 id/name/type 的补默认值，保证执行循环有稳定下标与名字。"""
    steps: list[dict] = []
    for i, step in enumerate(raw_steps or []):
        if not isinstance(step, dict):
            continue
        item = dict(step)
        item.setdefault("id", f"step-{i + 1}")
        item.setdefault("name", f"Step {i + 1}")
        item.setdefault("type", "agent")
        steps.append(item)
    return steps


def _agent_step_failure(step: dict, i: int, error: str) -> str:
    """步骤失败原因（带步骤序号/名称，落到 run.error 与 step_states）。"""
    return f"Step {i + 1} '{step.get('name', '')}' failed: {error}"


async def _reload_run(db: AsyncSession, run: PipelineRun) -> None:
    """结束当前读事务后重读 run（SQLite 长事务会持有旧快照，看不到 pause/恢复写入）。"""
    await db.rollback()
    await db.refresh(run)


async def _execute_pipeline_run(run_id: uuid.UUID):
    """后台执行 Pipeline 的步骤序列（支持暂停续跑；任何一步失败都会让 run 如实失败）。"""
    async with async_session_factory() as db:
        run: PipelineRun | None = None
        try:
            result = await db.execute(
                select(PipelineRun).where(PipelineRun.id == run_id)
            )
            run = result.scalar_one_or_none()
            if not run:
                return

            # 暂停态的 run 不推进（保留现场，等 resume 重新调度续跑）
            if run.status == "paused":
                return
            if run.status not in _LIVE_RUN_STATUSES:
                # 已终态（completed / failed / cancelled）：不重复执行
                return

            steps = _normalize_steps(await _load_steps(db, run.template_id))
            run.total_steps = len(steps)

            if not steps:
                run.status = "completed"
                run.completed_at = datetime.now(timezone.utc)
                run.duration = _compute_duration_ms(run.started_at, run.completed_at)
                await db.commit()
                return

            # 续跑：从首个未成功的步骤继续（已成功的步骤直接跳过）
            states: list[dict] = [dict(s) for s in (run.step_states or []) if isinstance(s, dict)]
            if len(states) < len(steps):
                states.extend(
                    {"id": s.get("id", ""), "name": s.get("name", ""), "status": "pending"}
                    for s in steps[len(states):]
                )
            states = states[: len(steps)]

            resume_from = 0
            while (
                resume_from < len(steps)
                and states[resume_from].get("status") == "success"
            ):
                resume_from += 1

            run.error = ""
            run.failed_steps = 0
            run.completed_steps = resume_from
            await db.commit()

            for i in range(resume_from, len(steps)):
                step = steps[i]
                step_name = str(step.get("name", f"Step {i + 1}"))
                step_type = str(step.get("type", "agent") or "agent")

                # 暂停/取消检查：pause 或 cancel 只改 DB 状态，执行内核在步骤边界让出，
                # 由 resume 接口重新调度（从首个未成功步骤续跑）
                await _reload_run(db, run)
                if run.status != "running":
                    return

                run.current_step = step_name
                await db.commit()

                started_at = datetime.now(timezone.utc)
                step_state = {
                    "id": str(step.get("id", "")),
                    "name": step_name,
                    "type": step_type,
                    "status": "running",
                    "started_at": started_at.isoformat(),
                }
                states[i] = dict(step_state)
                run.step_states = [dict(x) for x in states]
                await db.commit()

                try:
                    if step_type == "agent":
                        output = await _execute_agent_step(db, step, run)
                    elif step_type == "condition":
                        output = await _execute_condition_step(step, states, i)
                    else:
                        output = await _execute_generic_step(db, step, step_type, run)
                except Exception as e:
                    finished_at = datetime.now(timezone.utc)
                    reason = str(e).strip() or type(e).__name__
                    step_state.update({
                        "status": "failed",
                        "finished_at": finished_at.isoformat(),
                        "duration_ms": _compute_duration_ms(started_at, finished_at),
                        "error": reason[:500],
                    })
                    states[i] = dict(step_state)
                    run.step_states = [dict(x) for x in states]
                    run.failed_steps = 1
                    run.error = _agent_step_failure(step, i, reason)
                    # 任一步失败即终止流程（不再静默跳过、也不无条件标 completed）
                    run.status = "failed"
                    run.completed_at = finished_at
                    run.duration = _compute_duration_ms(run.started_at, finished_at)
                    await db.commit()
                    return

                finished_at = datetime.now(timezone.utc)
                step_state.update({
                    "status": "success",
                    "finished_at": finished_at.isoformat(),
                    "duration_ms": _compute_duration_ms(started_at, finished_at),
                    "output": str(output or "")[:500],
                })
                states[i] = dict(step_state)
                run.step_states = [dict(x) for x in states]
                run.completed_steps = i + 1
                run.current_step = step_name
                await db.commit()

                # condition 不满足：后续步骤标 skipped，run 以 completed 收尾并记录原因
                if step_type == "condition" and isinstance(output, str) and output.startswith("SKIP:"):
                    for j in range(i + 1, len(steps)):
                        states[j] = {
                            "id": str(steps[j].get("id", "")),
                            "name": str(steps[j].get("name", f"Step {j + 1}")),
                            "type": str(steps[j].get("type", "agent")),
                            "status": "skipped",
                            "error": output[5:],
                        }
                    run.step_states = [dict(x) for x in states]
                    run.result = output[5:]
                    break

            # 全部步骤成功（或 condition 跳过余下步骤）才算 completed
            if run.status == "running":
                run.status = "completed"
                run.completed_at = datetime.now(timezone.utc)
                run.duration = _compute_duration_ms(run.started_at, run.completed_at)
                if not run.result:
                    run.result = f"Completed {run.completed_steps}/{len(steps)} steps"
                await db.commit()

        except asyncio.CancelledError:
            raise
        except Exception as e:
            # 顶层异常：标记为失败
            try:
                if run is None:
                    run = (await db.execute(
                        select(PipelineRun).where(PipelineRun.id == run_id)
                    )).scalar_one_or_none()
                if run is not None:
                    run.status = "failed"
                    run.error = f"{type(e).__name__}: {e}"[:500]
                    run.failed_steps = max(1, int(run.failed_steps or 0))
                    run.completed_at = datetime.now(timezone.utc)
                    run.duration = _compute_duration_ms(run.started_at, run.completed_at)
                    await db.commit()
            except Exception:
                pass  # 连数据库都不可用则放弃


async def _load_steps(db: AsyncSession, template_id: uuid.UUID | None) -> list[dict]:
    """加载模板的步骤定义"""
    if not template_id:
        return []
    result = await db.execute(
        select(PipelineTemplate).where(PipelineTemplate.id == template_id)
    )
    tpl = result.scalar_one_or_none()
    return tpl.steps_json if tpl else []


async def _resolve_step_agent(db: AsyncSession, step: dict):
    """为 agent 步骤解析出可用的 Agent。

    解析顺序（兼容历史模板与前端两种写入格式）：
    1. step.agent_id（UUID）→ 按主键查；
    2. step.agent_role 是 UUID → 按主键查；是角色名 → 按 role 查；
    3. 空串 / 未知角色 → 回退到同类型步骤默认角色（review→reviewer、deploy→deployer，其余 developer）；
    4. 仍未命中 → 任意可用 active Agent（不再静默跳过）。

    每组查询都 id=idle 优先，无 idle 则任意 active。都没有时抛 RuntimeError（计入失败步骤）。
    """
    from app.models.agent import Agent

    candidates: list[str] = []
    step_type = str(step.get("type", "agent") or "agent")

    raw_agent_id = str(step.get("agent_id", "") or "").strip()
    raw_agent_role = str(step.get("agent_role", "") or "").strip()

    if raw_agent_id:
        candidates.append(raw_agent_id)
    if raw_agent_role:
        candidates.append(raw_agent_role)

    fallback_role = _STEP_TYPE_DEFAULT_ROLE.get(step_type, "developer")
    if fallback_role and fallback_role not in candidates:
        candidates.append(fallback_role)
    if "developer" not in candidates:
        candidates.append("developer")

    for token in candidates:
        try:
            uid = uuid.UUID(token)
        except (ValueError, TypeError):
            uid = None

        if uid is not None:
            agent = (await db.execute(
                select(Agent).where(Agent.id == uid, Agent.is_active == True)
            )).scalar_one_or_none()
            if agent:
                return agent
            continue

        for only_idle in (True, False):
            stmt = select(Agent).where(
                Agent.role == token,
                Agent.is_active == True,
            )
            if only_idle:
                stmt = stmt.where(Agent.status == "idle")
            agent = (await db.execute(stmt.limit(1))).scalar_one_or_none()
            if agent:
                return agent

    # 兜底：任意可用 active Agent（避免模板配置错一个角色就整条流水线不跑）
    agent = (await db.execute(
        select(Agent).where(Agent.is_active == True).limit(1)
    )).scalar_one_or_none()
    if agent:
        return agent

    raise RuntimeError(
        f"No active agent available for step '{step.get('name', '')}' "
        f"(agent_id={raw_agent_id!r}, agent_role={raw_agent_role!r})"
    )


async def _execute_agent_step(db: AsyncSession, step: dict, run: PipelineRun) -> str:
    """执行 agent 类型步骤：解析 Agent → 建 Task → 统一提交（TaskSubmitter → LangGraph）。

    与 /tasks/{id}/execute 走同一条执行链路（同一并发上限 / 同一终态落库）。
    任务以 `source="pipeline:{run.id}"` 标记在 metadata，便于追溯。
    返回步骤结果摘要（助手回复/产物引用），供 step_states 记录。
    """
    from app.models.task import Task
    from app.services.task_submitter import SubmitError, get_task_submitter

    step_name = str(step.get("name", "Pipeline Step") or "Pipeline Step")
    step_desc = str(step.get("description", "") or step_name)

    agent = await _resolve_step_agent(db, step)

    # 创建任务（复用 Pipeline step 的执行上下文）
    task = Task(
        id=uuid.uuid4(),
        name=f"[Pipeline] {step_name}",
        title=step_name,
        goal_description=step_desc,
        agent_id=agent.id,
        agent_name=agent.name,
        status="pending",
        kanban_column="todo",
        priority="medium",
        created_at=datetime.now(timezone.utc),
    )
    db.add(task)
    await db.commit()

    # 统一提交并等待终态（失败抛错，由 _execute_pipeline_run 记为 failed_steps）
    submitter = get_task_submitter()
    outcome = await submitter.submit_and_wait(
        str(task.id),
        agent_id=str(agent.id),
        source=f"pipeline:{run.id}",
        wait_timeout=120.0,
    )
    status = outcome.get("status")
    if status != "completed":
        raise RuntimeError(f"task {task.id} ended with status={status}")

    # 读取任务产物摘要（任务完成时 TaskFinalizer 写了 test_result 产物）
    await db.refresh(task)
    state = task.state_json if isinstance(task.state_json, dict) else {}
    result_text = ""
    for m in reversed(state.get("messages") or []):
        if isinstance(m, dict) and m.get("role") == "assistant" and (m.get("content") or "").strip():
            result_text = str(m["content"])
            break
    return result_text or f"task {task.id} completed"


async def _execute_condition_step(step: dict, states: list[dict], index: int) -> str:
    """condition 类型步骤：检查前序步骤是否全部成功。

    - 前序全部 success → 返回 "condition passed"
    - 存在失败/跳过 → 返回 "SKIP:<原因>"，由执行循环把后续步骤标 skipped
    """
    prev = [s for s in states[:index] if s.get("status") != "success"]
    if prev:
        names = ", ".join(str(s.get("name", "")) for s in prev[:3])
        return f"SKIP:previous steps not all successful ({names})"
    return "condition passed"


async def _execute_generic_step(db: AsyncSession, step: dict, step_type: str, run: PipelineRun | None = None) -> str:
    """执行非 agent 步骤（review / deploy / notify）。

    语义（显式记录，不再 sleep 空转）：
    - review   → 人工审查节点：进入时要求 run 处于暂停态（由调用方或前端确认），否则直接通过并记录
                 提示 "manual review not confirmed (auto-pass)"；
    - deploy   → 需前序步骤全部成功；记录部署动作（不改真实基础设施，仅审计）；
    - notify   → 发送通知（记录）；
    - 其它未知类型 → 忽略并记录 "no-op"。
    """
    step_name = str(step.get("name", step_type) or step_type)
    if step_type == "review":
        return f"review '{step_name}' recorded (manual gate not blocking in headless run)"
    if step_type == "deploy":
        return f"deploy '{step_name}' recorded (dry-run; no infrastructure target configured)"
    if step_type == "notify":
        return f"notify '{step_name}' recorded"
    return f"noop step '{step_name}' ({step_type})"


# ══════════════════════════════════════════════════════════════
# 启动 / 暂停 / 恢复
# ══════════════════════════════════════════════════════════════

def _schedule_run(run_id: uuid.UUID) -> asyncio.Task:
    """启动后台执行（同 run 已有在跑任务时先取消旧的，保证 single-writer）。"""
    key = str(run_id)
    old = _active_runs.get(key)
    if old is not None and not old.done():
        old.cancel()

    async def _runner():
        try:
            await _execute_pipeline_run(run_id)
        finally:
            cur = _active_runs.get(key)
            if cur is asyncio.current_task():
                _active_runs.pop(key, None)

    task = asyncio.create_task(_runner())
    _active_runs[key] = task
    return task


@router.post("/start", response_model=PipelineRunResponse, status_code=201)
async def start_pipeline(body: PipelineRunRequest, db: AsyncSession = Depends(get_db)):
    uid = uuid.UUID(body.template_id)
    result = await db.execute(
        select(PipelineTemplate).where(PipelineTemplate.id == uid)
    )
    tpl = result.scalar_one_or_none()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found")

    steps = _normalize_steps(tpl.steps_json or [])
    run = PipelineRun(
        template_id=tpl.id,
        template_name=tpl.name,
        status="running",
        started_at=datetime.now(timezone.utc),
        current_step=steps[0]["name"] if steps else "",
        total_steps=len(steps),
        completed_steps=0,
        failed_steps=0,
        triggered_by="API",
        cost=0.0,
        step_states=[
            {"id": str(s.get("id", "")), "name": str(s.get("name", "")),
             "type": str(s.get("type", "agent")), "status": "pending"}
            for s in steps
        ],
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)

    # 后台异步执行步骤
    _schedule_run(run.id)

    return run_to_dict(run)


@router.put("/runs/{run_id}/pause")
async def pause_run(run_id: str, db: AsyncSession = Depends(get_db)):
    uid = uuid.UUID(run_id)
    result = await db.execute(select(PipelineRun).where(PipelineRun.id == uid))
    r = result.scalar_one_or_none()
    if not r:
        raise HTTPException(status_code=404, detail="Run not found")
    if r.status not in _LIVE_RUN_STATUSES:
        raise HTTPException(status_code=409, detail=f"Run is not running (current: {r.status})")
    r.status = "paused"
    await db.commit()
    return {"status": "ok", "run_status": "paused"}


@router.put("/runs/{run_id}/resume")
async def resume_run(run_id: str, db: AsyncSession = Depends(get_db)):
    uid = uuid.UUID(run_id)
    result = await db.execute(select(PipelineRun).where(PipelineRun.id == uid))
    r = result.scalar_one_or_none()
    if not r:
        raise HTTPException(status_code=404, detail="Run not found")
    if r.status not in ("paused", "running"):
        raise HTTPException(status_code=409, detail=f"Run cannot be resumed (current: {r.status})")

    was_paused = r.status == "paused"
    r.status = "running"
    await db.commit()

    # 暂停态恢复：重新调度执行（从首个未成功步骤续跑）；执行中重复 resume 幂等返回
    if was_paused:
        key = str(uid)
        existing = _active_runs.get(key)
        if existing is None or existing.done():
            _schedule_run(uid)

    return {"status": "ok", "run_status": "running"}
