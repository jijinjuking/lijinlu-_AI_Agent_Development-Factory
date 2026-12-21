"""
Pipelines 执行内核测试（修复断链 ②）

覆盖：
1. _resolve_step_agent：agent_id(UUID) / agent_role 为 UUID / agent_role 为角色名 /
   agent_role 为空串回退 developer / 未知角色回退 developer / 无可用 Agent 抛 RuntimeError
2. _execute_pipeline_run 全成功：status=completed、completed_steps==total、step_states 全 success
3. 任一步失败：status=failed、failed_steps=1、error 记录步骤名与原因、step_states 标记 failed，
   后续步骤不再执行（不再静默跳过、不再无条件 completed）
4. 非 agent 步骤不再 sleep 空转：_execute_generic_step 不调用 asyncio.sleep 且返回可读摘要
5. condition 步骤：前序失败会 SKIP（后续标 skipped）；没有前序失败则通过
6. 整个流程步骤类型为 agent + review + notify 的混合模板能正常完成
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models.agent  # noqa: F401
import app.models.event  # noqa: F401
import app.models.pipeline  # noqa: F401
import app.models.task  # noqa: F401
from app.api import pipelines
from app.models.agent import Agent
from app.models.pipeline import PipelineRun, PipelineTemplate
from app.models.task import Task
from app.database import Base


@pytest_asyncio.fixture
async def pl_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'pipelines.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


async def _mk_agent(factory, *, role="developer", status="idle", name=None):
    aid = uuid.uuid4()
    async with factory() as db:
        db.add(Agent(
            id=aid, name=name or f"PL-{role}-{aid.hex[:6]}", role=role,
            model="test-model", status=status, is_active=True,
        ))
        await db.commit()
    return str(aid)


# ═══════════════════════════════════════════
# 1. Agent 解析
# ═══════════════════════════════════════════

@pytest.mark.asyncio
async def test_resolve_agent_by_agent_id(pl_factory):
    aid = await _mk_agent(pl_factory, role="developer")
    async with pl_factory() as db:
        ag = await pipelines._resolve_step_agent(db, {"type": "agent", "agent_id": aid})
    assert str(ag.id) == aid


@pytest.mark.asyncio
async def test_resolve_agent_by_uuid_in_agent_role(pl_factory):
    """历史模板把 Agent 的 UUID 写进了 agent_role 字段。"""
    aid = await _mk_agent(pl_factory, role="architect")
    async with pl_factory() as db:
        ag = await pipelines._resolve_step_agent(
            db, {"type": "agent", "agent_role": aid},
        )
    assert str(ag.id) == aid


@pytest.mark.asyncio
async def test_resolve_agent_by_role_name_prefers_idle(pl_factory):
    busy = await _mk_agent(pl_factory, role="tester", status="running")
    idle = await _mk_agent(pl_factory, role="tester", status="idle")
    async with pl_factory() as db:
        ag = await pipelines._resolve_step_agent(db, {"type": "agent", "agent_role": "tester"})
    assert str(ag.id) == idle
    assert str(ag.id) != busy


@pytest.mark.asyncio
async def test_resolve_agent_empty_role_falls_back_to_developer(pl_factory):
    """agent_role 为空串时不再查空角色 → 回退 developer（断链 ② 根因之一）。"""
    dev = await _mk_agent(pl_factory, role="developer")
    async with pl_factory() as db:
        ag = await pipelines._resolve_step_agent(db, {"type": "agent", "agent_role": ""})
    assert str(ag.id) == dev


@pytest.mark.asyncio
async def test_resolve_agent_unknown_role_falls_back(pl_factory):
    dev = await _mk_agent(pl_factory, role="developer")
    async with pl_factory() as db:
        ag = await pipelines._resolve_step_agent(
            db, {"type": "agent", "agent_role": "不存在的角色"},
        )
    assert str(ag.id) == dev


@pytest.mark.asyncio
async def test_resolve_agent_review_type_defaults_to_reviewer(pl_factory):
    dev = await _mk_agent(pl_factory, role="developer")
    reviewer = await _mk_agent(pl_factory, role="reviewer")
    async with pl_factory() as db:
        ag = await pipelines._resolve_step_agent(db, {"type": "review", "agent_role": ""})
    assert str(ag.id) == reviewer
    assert str(ag.id) != dev


@pytest.mark.asyncio
async def test_resolve_agent_none_available_raises(pl_factory):
    async with pl_factory() as db:
        with pytest.raises(RuntimeError, match="No active agent"):
            await pipelines._resolve_step_agent(db, {"name": "s", "type": "agent"})


# ═══════════════════════════════════════════
# 2~6. 执行内核
# ═══════════════════════════════════════════

async def _mk_template(factory, steps: list[dict]) -> uuid.UUID:
    tid = uuid.uuid4()
    async with factory() as db:
        db.add(PipelineTemplate(id=tid, name="PL Test", steps_json=steps))
        await db.commit()
    return tid


async def _mk_run(factory, template_id: uuid.UUID) -> uuid.UUID:
    rid = uuid.uuid4()
    async with factory() as db:
        db.add(PipelineRun(
            id=rid, template_id=template_id, template_name="PL Test",
            status="running", started_at=datetime.now(timezone.utc),
            total_steps=0, completed_steps=0, failed_steps=0,
        ))
        await db.commit()
    return rid


@pytest.mark.asyncio
async def test_run_all_steps_success(pl_factory, monkeypatch):
    monkeypatch.setattr(pipelines, "async_session_factory", pl_factory)

    async def _fake_agent(db, step, run):
        return f"done:{step['name']}"

    monkeypatch.setattr(pipelines, "_execute_agent_step", _fake_agent)

    tpl_id = await _mk_template(pl_factory, [
        {"id": "s1", "name": "编码", "type": "agent", "agent_role": "developer"},
        {"id": "s2", "name": "审查", "type": "review"},
        {"id": "s3", "name": "通知", "type": "notify"},
    ])
    rid = await _mk_run(pl_factory, tpl_id)

    await pipelines._execute_pipeline_run(rid)

    async with pl_factory() as db:
        run = await db.get(PipelineRun, rid)
        assert run.status == "completed"
        assert run.completed_steps == 3
        assert run.failed_steps == 0
        assert run.total_steps == 3
        assert run.duration is not None and run.duration >= 0
        assert "Completed 3/3" in run.result
        states = run.step_states or []
        assert [s["status"] for s in states] == ["success", "success", "success"]
        assert states[0]["output"] == "done:编码"


@pytest.mark.asyncio
async def test_run_step_failure_marks_run_failed_and_stops(pl_factory, monkeypatch):
    monkeypatch.setattr(pipelines, "async_session_factory", pl_factory)
    calls: list[str] = []

    async def _fake_agent(db, step, run):
        calls.append(step["name"])
        if step["name"] == "编码":
            raise RuntimeError("llm exploded")
        return "ok"

    monkeypatch.setattr(pipelines, "_execute_agent_step", _fake_agent)

    tpl_id = await _mk_template(pl_factory, [
        {"id": "s1", "name": "编码", "type": "agent"},
        {"id": "s2", "name": "测试", "type": "agent"},
    ])
    rid = await _mk_run(pl_factory, tpl_id)

    await pipelines._execute_pipeline_run(rid)

    async with pl_factory() as db:
        run = await db.get(PipelineRun, rid)
        assert run.status == "failed"
        assert run.failed_steps == 1
        assert run.completed_steps == 0
        assert "编码" in run.error and "llm exploded" in run.error
        assert run.completed_at is not None
        states = run.step_states or []
        assert states[0]["status"] == "failed"
        assert "llm exploded" in states[0]["error"]
        assert states[1]["status"] == "pending"
    # 失败后不再执行后续步骤
    assert calls == ["编码"]


@pytest.mark.asyncio
async def test_generic_step_does_not_sleep(pl_factory, monkeypatch):
    async def _forbidden(*args, **kwargs):
        raise AssertionError("generic step must not sleep")

    monkeypatch.setattr(pipelines.asyncio, "sleep", _forbidden)
    async with pl_factory() as db:
        out_review = await pipelines._execute_generic_step(db, {"name": "审查"}, "review", None)
        out_deploy = await pipelines._execute_generic_step(db, {"name": "部署"}, "deploy", None)
        out_notify = await pipelines._execute_generic_step(db, {"name": "通知"}, "notify", None)
        out_other = await pipelines._execute_generic_step(db, {"name": "未知"}, "weird", None)
    assert "review" in out_review
    assert "dry-run" in out_deploy
    assert "notify" in out_notify
    assert "noop" in out_other


@pytest.mark.asyncio
async def test_condition_skips_following_steps_when_prev_failed(pl_factory):
    states = [
        {"id": "s1", "name": "编码", "status": "failed"},
        {"id": "s2", "name": "检查", "status": "running"},
    ]
    out = await pipelines._execute_condition_step({"id": "s2", "name": "检查"}, states, 1)
    assert out.startswith("SKIP:")
    assert "编码" in out

    states_ok = [
        {"id": "s1", "name": "编码", "status": "success"},
        {"id": "s2", "name": "检查", "status": "running"},
    ]
    out2 = await pipelines._execute_condition_step({"id": "s2", "name": "检查"}, states_ok, 1)
    assert out2 == "condition passed"


@pytest.mark.asyncio
async def test_agent_step_real_submit_success(pl_factory, monkeypatch):
    """_execute_agent_step 走统一 TaskSubmitter 并返回产物文本（用假 submitter）。"""
    from app.services import task_submitter as ts_mod

    aid = await _mk_agent(pl_factory, role="developer")
    seen = {}

    class _FakeSubmitter:
        async def submit_and_wait(self, task_id, **kw):
            seen["task_id"] = task_id
            seen["kw"] = kw
            async with pl_factory() as db:
                task = await db.get(Task, uuid.UUID(task_id))
                task.status = "completed"
                task.kanban_column = "done"
                task.state_json = {
                    "messages": [{"role": "assistant", "content": "已生成代码"}],
                }
                await db.commit()
            return {"status": "completed", "task_id": task_id}

    monkeypatch.setattr(ts_mod, "get_task_submitter", lambda *a, **k: _FakeSubmitter())

    class _Run:
        id = uuid.uuid4()

    async with pl_factory() as db:
        out = await pipelines._execute_agent_step(
            db,
            {"name": "编码", "type": "agent", "agent_role": "developer", "description": "写代码"},
            _Run(),
        )
    assert out == "已生成代码"
    assert seen["kw"]["source"] == f"pipeline:{_Run.id}"
    assert seen["kw"]["agent_id"] == aid


@pytest.mark.asyncio
async def test_agent_step_real_submit_failure_raises(pl_factory, monkeypatch):
    from app.services import task_submitter as ts_mod

    await _mk_agent(pl_factory, role="developer")

    class _FailSubmitter:
        async def submit_and_wait(self, task_id, **kw):
            return {"status": "failed", "task_id": task_id}

    monkeypatch.setattr(ts_mod, "get_task_submitter", lambda *a, **k: _FailSubmitter())

    class _Run:
        id = uuid.uuid4()

    async with pl_factory() as db:
        with pytest.raises(RuntimeError, match="ended with status=failed"):
            await pipelines._execute_agent_step(
                db, {"name": "编码", "type": "agent", "agent_role": "developer"}, _Run(),
            )


@pytest.mark.asyncio
async def test_resume_skips_successful_steps(pl_factory, monkeypatch):
    """续跑：step_states 里已 success 的步骤直接跳过，只执行剩余步骤（resume 已把状态置回 running）。"""
    monkeypatch.setattr(pipelines, "async_session_factory", pl_factory)
    calls: list[str] = []

    async def _fake_agent(db, step, run):
        calls.append(step["name"])
        return "ok"

    monkeypatch.setattr(pipelines, "_execute_agent_step", _fake_agent)

    tpl_id = await _mk_template(pl_factory, [
        {"id": "s1", "name": "第一步", "type": "agent"},
        {"id": "s2", "name": "第二步", "type": "agent"},
    ])
    rid = uuid.uuid4()
    async with pl_factory() as db:
        db.add(PipelineRun(
            id=rid, template_id=tpl_id, template_name="PL Test",
            status="running", started_at=datetime.now(timezone.utc),
            total_steps=2, completed_steps=1, failed_steps=0,
            step_states=[
                {"id": "s1", "name": "第一步", "type": "agent", "status": "success"},
                {"id": "s2", "name": "第二步", "type": "agent", "status": "pending"},
            ],
        ))
        await db.commit()

    await pipelines._execute_pipeline_run(rid)

    assert calls == ["第二步"]
    async with pl_factory() as db:
        run = await db.get(PipelineRun, rid)
        assert run.status == "completed"
        assert run.completed_steps == 2
        assert [s["status"] for s in run.step_states] == ["success", "success"]


@pytest.mark.asyncio
async def test_paused_run_returns_without_progress(pl_factory, monkeypatch):
    """run 处于 paused 时执行内核不推进任何步骤（保留现场等 resume 调度）。"""
    monkeypatch.setattr(pipelines, "async_session_factory", pl_factory)
    calls: list[str] = []

    async def _fake_agent(db, step, run):
        calls.append(step["name"])
        return "ok"

    monkeypatch.setattr(pipelines, "_execute_agent_step", _fake_agent)

    tpl_id = await _mk_template(pl_factory, [
        {"id": "s1", "name": "第一步", "type": "agent"},
        {"id": "s2", "name": "第二步", "type": "agent"},
    ])
    rid = uuid.uuid4()
    async with pl_factory() as db:
        db.add(PipelineRun(
            id=rid, template_id=tpl_id, template_name="PL Test",
            status="paused", started_at=datetime.now(timezone.utc),
            total_steps=2, completed_steps=0, failed_steps=0,
        ))
        await db.commit()

    await asyncio.wait_for(pipelines._execute_pipeline_run(rid), timeout=5)
    assert calls == []
    async with pl_factory() as db:
        run = await db.get(PipelineRun, rid)
        assert run.status == "paused"
        assert run.completed_steps == 0


@pytest.mark.asyncio
async def test_pause_between_steps_yields_then_resume_continues(pl_factory, monkeypatch):
    """第一步执行中把 run 置为 paused：步骤边界让出；resume 后从第二步续跑到 completed。"""
    monkeypatch.setattr(pipelines, "async_session_factory", pl_factory)
    calls: list[str] = []

    async def _fake_agent(db, step, run):
        calls.append(step["name"])
        if step["name"] == "第一步":
            # 模拟用户在第一步执行期间点了「暂停」
            async with pl_factory() as other:
                r = await other.get(PipelineRun, run.id)
                r.status = "paused"
                await other.commit()
        return "ok"

    monkeypatch.setattr(pipelines, "_execute_agent_step", _fake_agent)

    tpl_id = await _mk_template(pl_factory, [
        {"id": "s1", "name": "第一步", "type": "agent"},
        {"id": "s2", "name": "第二步", "type": "agent"},
    ])
    rid = await _mk_run(pl_factory, tpl_id)

    await asyncio.wait_for(pipelines._execute_pipeline_run(rid), timeout=5)
    assert calls == ["第一步"]
    async with pl_factory() as db:
        run = await db.get(PipelineRun, rid)
        assert run.status == "paused"
        assert run.completed_steps == 1
        assert [s["status"] for s in run.step_states] == ["success", "pending"]

    # resume：状态回 running + 重新调度执行 → 只跑第二步
    async with pl_factory() as db:
        run = await db.get(PipelineRun, rid)
        run.status = "running"
        await db.commit()
    await asyncio.wait_for(pipelines._execute_pipeline_run(rid), timeout=5)

    assert calls == ["第一步", "第二步"]
    async with pl_factory() as db:
        run = await db.get(PipelineRun, rid)
        assert run.status == "completed"
        assert run.completed_steps == 2
        assert [s["status"] for s in run.step_states] == ["success", "success"]
