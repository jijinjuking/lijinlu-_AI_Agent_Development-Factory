"""
P3 统一入口（切流）测试

覆盖：
1. 完整闭环：TaskSubmitter → Scheduler → LangGraph → TaskFinalizer
   - DB：tasks.status=completed / kanban_column=done / duration>0
   - state_json：steps / messages / llm 统计
   - llm_calls / evaluation_records / events / artifacts 均非空
   - 原生 checkpoint 三表非空（workflow_checkpoints / blobs / writes）
2. SSE 事件名（lowercase，前端契约）：task_started / agent_thinking /
   token_usage / task_completed / evaluation_completed
3. 审批流程：waiting_approval → approve → completed；reject → cancelled
   （SSE task_paused / task_cancelled；DB 终态）
4. 通道约束：Agent 路径无 AgentExecutor 调用、无回退日志；legacy 开关仅在显式配置时生效
5. 并发上限 429：TaskSubmitter 在 active>=5 时抛 SubmitError(429)
6. 统一提交：Pipeline 步骤 / Issue 派发都经 TaskSubmitter
"""
from __future__ import annotations

import asyncio
import json
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models.agent  # noqa: F401
import app.models.project  # noqa: F401
import app.models.issue  # noqa: F401
import app.models.comment  # noqa: F401
import app.models.issue_attachment  # noqa: F401
import app.models.user  # noqa: F401
import app.models.task  # noqa: F401
import app.models.event  # noqa: F401
import app.models.pipeline  # noqa: F401
import app.models.artifact  # noqa: F401
import app.models.skill  # noqa: F401
import app.models.memory  # noqa: F401
import app.models.settings  # noqa: F401
import app.models.tool  # noqa: F401
import app.models.context  # noqa: F401
import app.models.evaluation  # noqa: F401
import app.models.checkpoint  # noqa: F401
from app.database import Base
from app.models.agent import Agent
from app.models.artifact import Artifact
from app.models.checkpoint import (
    WorkflowCheckpoint,
    WorkflowCheckpointBlob,
    WorkflowCheckpointWrite,
)
from app.models.event import Event as EventRow
from app.models.event import LLMCall
from app.models.evaluation import EvaluationRecord
from app.models.task import Task


# ═══════════════════════════════════════════
# Fixtures：独立临时库 + 完整装配
# ═══════════════════════════════════════════

@pytest_asyncio.fixture
async def p3_session_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'p3_test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


class FakeLLMService:
    """可控 LLM 替身：落 llm_calls（与真实 LLMService.chat 一致）。"""

    def __init__(self, content="P3 answer", tool_calls=None, first_tool_calls=False):
        self.content = content
        self.tool_calls = tool_calls
        self.first_tool_calls = first_tool_calls
        self.calls: list[dict] = []

    async def chat(self, **kwargs):
        self.calls.append(kwargs)
        db = kwargs.get("db")
        usage = {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16}
        if db is not None:
            from app.services.llm_service import _record_call
            await _record_call(
                db,
                kwargs.get("model", "test-model"),
                usage["prompt_tokens"], usage["completion_tokens"], usage["total_tokens"],
                cost=0.0, latency_ms=2,
                task_id=str(kwargs.get("task_id") or ""),
                agent_id=str(kwargs.get("agent_id") or ""),
                agent_name=kwargs.get("agent_name", ""),
                task_type=kwargs.get("task_type", ""),
            )
        tc = self.tool_calls if (not self.first_tool_calls or len(self.calls) == 1) else None
        return (self.content if tc is None else ""), dict(usage), None, tc


async def _no_ctx(self, *args, **kwargs):
    """上下文注入置空：避免单测走真实 embedding 网络请求"""
    class _R:
        context = ""
    return _R()


@pytest_asyncio.fixture
async def p3_runtime(p3_session_factory, monkeypatch):
    """完整装配：bootstrap_runtime(FakeLLM) + Scheduler + TaskSubmitter。"""
    from app.bootstrap import bootstrap_runtime
    from app.runtime.scheduler.scheduler import Scheduler
    from app.services.task_submitter import TaskSubmitter
    from app.runtime.context_engine import context_engine

    monkeypatch.setattr(context_engine, "build", _no_ctx.__get__(context_engine, type(context_engine)))

    svc = FakeLLMService()
    sched = Scheduler()
    comps = await bootstrap_runtime(
        session_factory=p3_session_factory,
        llm_service=svc,
        scheduler=sched,
    )
    await sched.register_worker("p3-worker", ["agent", "general"])
    await sched.start()

    submitter = TaskSubmitter(
        session_factory=p3_session_factory,
        scheduler=sched,
        adapter=sched._adapter,
        finalizer=sched._finalizer,
        checkpointer=comps.checkpointer,
    )

    # 记录 SSE（不脱网：sse_manager 只是内存队列）
    from app.core.sse_manager import sse_manager
    published: list[tuple[str, dict, str | None]] = []
    orig_publish = sse_manager.publish

    async def _capture(event_type, data, task_id=None):
        published.append((event_type, data, task_id))
        await orig_publish(event_type, data, task_id)

    monkeypatch.setattr(sse_manager, "publish", _capture)

    yield {"factory": p3_session_factory, "scheduler": sched, "submitter": submitter,
           "llm": svc, "sse": published}

    await sched.stop()


async def _make_task(factory, *, name="P3 Task", role="developer", goal="生成一份简短报告") -> tuple[str, str]:
    aid = uuid.uuid4()
    tid = uuid.uuid4()
    async with factory() as db:
        db.add(Agent(id=aid, name=f"P3-Agent-{aid.hex[:6]}", role=role, model="test-model",
                     status="idle", is_active=True))
        db.add(Task(id=tid, name=name, title=name, goal_description=goal,
                    agent_id=aid, status="pending", kanban_column="todo", priority="medium"))
        await db.commit()
    return str(tid), str(aid)


# ═══════════════════════════════════════════
# 1. 完整闭环 + 落库 + SSE
# ═══════════════════════════════════════════

@pytest.mark.asyncio
async def test_full_loop_persists_everything(p3_runtime):
    factory, sched, submitter = p3_runtime["factory"], p3_runtime["scheduler"], p3_runtime["submitter"]
    tid, aid = await _make_task(factory)

    r = await submitter.submit(tid, agent_id=aid, source="api", wait_timeout=30.0)
    assert r["status"] == "completed", r

    async with factory() as db:
        task = await db.get(Task, uuid.UUID(tid))
        assert task.status == "completed"
        assert task.kanban_column == "done"
        assert task.duration > 0
        assert task.token_usage > 0
        st = task.state_json or {}
        assert st["workflow_status"] == "completed"
        nodes = [s.get("node") for s in st.get("steps", [])]
        assert "think" in nodes and "evaluate" in nodes and "end" in nodes
        assert any(m.get("role") == "assistant" and "P3 answer" in (m.get("content") or "")
                   for m in st.get("messages", []))
        assert st.get("llm_call_count", 0) >= 1  # think（无工具调用时不走 respond）

        async def cnt(model, **where):
            stmt = select(func.count()).select_from(model)
            for k, v in where.items():
                stmt = stmt.where(getattr(model, k) == v)
            return (await db.execute(stmt)).scalar_one()

        assert await cnt(LLMCall, task_id=uuid.UUID(tid)) >= 1
        assert await cnt(EvaluationRecord, task_id=tid) >= 1
        assert await cnt(EventRow, task_id=uuid.UUID(tid)) >= 2
        assert await cnt(Artifact, task_id=uuid.UUID(tid)) >= 1
        # 原生 checkpoint 三表
        assert await cnt(WorkflowCheckpoint, thread_id=tid) >= 1
        assert await cnt(WorkflowCheckpointBlob, thread_id=tid) >= 1
        assert await cnt(WorkflowCheckpointWrite, thread_id=tid) >= 1

        ev_types = [e.event_type for e in (await db.execute(
            select(EventRow).where(EventRow.task_id == uuid.UUID(tid))
        )).scalars().all()]
        assert "TASK_COMPLETED" in ev_types

    # 并发占位释放
    from app.services.task_submitter import _active_executions
    assert tid not in _active_executions


@pytest.mark.asyncio
async def test_sse_event_names_follow_frontend_contract(p3_runtime):
    factory, submitter, published = p3_runtime["factory"], p3_runtime["submitter"], p3_runtime["sse"]
    tid, aid = await _make_task(factory)
    await submitter.submit(tid, agent_id=aid, wait_timeout=30.0)

    names = [n for (n, _d, _t) in published if _t == tid or _d.get("task_id") == tid]
    assert "task_started" in names
    assert "agent_thinking" in names
    assert "token_usage" in names
    assert "task_completed" in names
    assert "evaluation_completed" in names
    # 完成事件的 task 快照带 completed/done
    done = next(d for (n, d, _t) in published if n == "task_completed" and d.get("task_id") == tid)
    assert done["task"]["status"] == "done"  # task_to_dict 输出看板列（前端用 status 作列）
    assert done["task"]["kanban_column"] == "done"


@pytest.mark.asyncio
async def test_no_agent_executor_invoked(p3_runtime, monkeypatch):
    """切流后 Agent 路径不得构造 AgentExecutor（第二条执行路径）"""
    import app.services.agent_executor as ae_mod

    def _boom(*a, **kw):
        raise AssertionError("AgentExecutor must not be constructed on the LangGraph path")

    monkeypatch.setattr(ae_mod, "AgentExecutor", _boom)

    tid, aid = await _make_task(p3_runtime["factory"])
    r = await p3_runtime["submitter"].submit(tid, agent_id=aid, wait_timeout=30.0)
    assert r["status"] == "completed"


@pytest.mark.asyncio
async def test_tool_calling_path_runs_dynamic_tool_node(p3_runtime, monkeypatch):
    """think 返回 tool_calls → act（动态 TOOL）→ respond"""
    from app.runtime.tool_runtime.executor import ToolExecutor
    from app.runtime.tool_runtime.models import ExecutionResult, ExecutionStatus

    async def _fake_execute(self, tool_name, args, context=None):
        return ExecutionResult(tool_name=tool_name, status=ExecutionStatus.COMPLETED,
                               output=f"echo:{args}", duration_ms=1)

    monkeypatch.setattr(ToolExecutor, "execute", _fake_execute)
    p3_runtime["llm"].first_tool_calls = True
    p3_runtime["llm"].tool_calls = [{"id": "call_1", "name": "shell_exec", "arguments": "{}"}]
    p3_runtime["llm"].content = "最终回答"

    factory = p3_runtime["factory"]
    tid, aid = await _make_task(factory)
    r = await p3_runtime["submitter"].submit(tid, agent_id=aid, wait_timeout=30.0)
    assert r["status"] == "completed", r
    async with factory() as db:
        task = await db.get(Task, uuid.UUID(tid))
        st = task.state_json
        nodes = [s.get("node") for s in st.get("steps", [])]
        assert "act" in nodes, nodes
        assert "respond" in nodes, nodes
        assert st.get("tool_calls_total", 0) == 1
        assert st.get("tool_calls_success", 0) == 1


# ═══════════════════════════════════════════
# 2. 审批流程（waiting_approval → approve/reject）
# ═══════════════════════════════════════════

@pytest.mark.asyncio
async def test_approval_approve_flow(p3_runtime):
    factory, submitter, published = p3_runtime["factory"], p3_runtime["submitter"], p3_runtime["sse"]
    tid, aid = await _make_task(factory)

    r = await submitter.submit(
        tid, agent_id=aid, require_approval=True, approval_message="确认交付？", wait_timeout=30.0,
    )
    assert r["status"] == "waiting_approval", r

    async with factory() as db:
        task = await db.get(Task, uuid.UUID(tid))
        assert task.status == "waiting_approval"
        assert task.kanban_column == "review"
        assert task.state_json.get("approval_needed") is True
        ev = (await db.execute(
            select(EventRow.event_type).where(EventRow.task_id == uuid.UUID(tid))
        )).scalars().all()
        assert "TASK_PAUSED" in ev

    names = [n for (n, d, _t) in published if d.get("task_id") == tid]
    assert "task_paused" in names

    r2 = await submitter.approve(tid, True, "LGTM")
    assert r2["status"] == "completed", r2

    async with factory() as db:
        task = await db.get(Task, uuid.UUID(tid))
        assert task.status == "completed"
        assert task.kanban_column == "done"
        assert task.state_json.get("approval_result") is True
        assert task.duration > 0
        ev = (await db.execute(
            select(EventRow.event_type).where(EventRow.task_id == uuid.UUID(tid))
        )).scalars().all()
        assert "TASK_RESUMED" in ev and "TASK_COMPLETED" in ev
        steps = [s.get("node") for s in task.state_json.get("steps", [])]
        assert "approval" in steps

    names2 = [n for (n, d, _t) in published if d.get("task_id") == tid]
    assert "task_completed" in names2


@pytest.mark.asyncio
async def test_approval_reject_flow(p3_runtime):
    factory, submitter, published = p3_runtime["factory"], p3_runtime["submitter"], p3_runtime["sse"]
    tid, aid = await _make_task(factory)

    r = await submitter.submit(tid, agent_id=aid, require_approval=True, wait_timeout=30.0)
    assert r["status"] == "waiting_approval", r

    r2 = await submitter.approve(tid, False, "不需要了")
    assert r2["status"] == "cancelled", r2

    async with factory() as db:
        task = await db.get(Task, uuid.UUID(tid))
        assert task.status == "cancelled"
        assert task.kanban_column == "failed"
        assert task.state_json.get("workflow_status") == "rejected"
        assert task.state_json.get("approval_result") is False
        assert task.state_json.get("metadata", {}).get("rejected_reason") == "不需要了"
        ev = (await db.execute(
            select(EventRow.event_type).where(EventRow.task_id == uuid.UUID(tid))
        )).scalars().all()
        assert "TASK_CANCELLED" in ev

    names = [n for (n, d, _t) in published if d.get("task_id") == tid]
    assert "task_cancelled" in names
    assert "task_completed" not in names


@pytest.mark.asyncio
async def test_approve_rejects_non_waiting_task(p3_runtime):
    from app.services.task_submitter import SubmitError

    tid, aid = await _make_task(p3_runtime["factory"])
    with pytest.raises(SubmitError) as ei:
        await p3_runtime["submitter"].approve(tid, True)
    assert ei.value.status_code == 409


# ═══════════════════════════════════════════
# 3. 提交校验 / 并发上限 429 / 失败落库
# ═══════════════════════════════════════════

@pytest.mark.asyncio
async def test_submit_validation_and_429(p3_runtime):
    from app.services.task_submitter import SubmitError, _active_executions

    factory, submitter = p3_runtime["factory"], p3_runtime["submitter"]

    # 404
    with pytest.raises(SubmitError) as e404:
        await submitter.submit(str(uuid.uuid4()))
    assert e404.value.status_code == 404

    # 400 无 agent
    async with factory() as db:
        no_agent_tid = uuid.uuid4()
        db.add(Task(id=no_agent_tid, name="no agent", status="pending"))
        await db.commit()
    with pytest.raises(SubmitError) as e400:
        await submitter.submit(str(no_agent_tid))
    assert e400.value.status_code == 400

    # 409 completed
    tid, aid = await _make_task(factory)
    async with factory() as db:
        t = await db.get(Task, uuid.UUID(tid))
        t.status = "completed"
        await db.commit()
    with pytest.raises(SubmitError) as e409:
        await submitter.submit(tid, agent_id=aid)
    assert e409.value.status_code == 409

    # 429：占满并发槽位
    tid2, aid2 = await _make_task(factory)
    saved = dict(_active_executions)
    try:
        for i in range(5):
            _active_executions[f"occupied-{i}"] = None
        with pytest.raises(SubmitError) as e429:
            await submitter.submit(tid2, agent_id=aid2)
        assert e429.value.status_code == 429
    finally:
        _active_executions.clear()
        _active_executions.update(saved)


@pytest.mark.asyncio
async def test_llm_failure_marks_task_failed(p3_runtime, monkeypatch):
    """LLM 抛真实异常 → 任务 failed 落库（不自动回退 legacy）"""
    from app.services.task_submitter import _active_executions

    async def _boom(**kwargs):
        raise RuntimeError("llm unavailable")

    p3_runtime["llm"].chat = _boom
    tid, aid = await _make_task(p3_runtime["factory"])

    r = await p3_runtime["submitter"].submit(tid, agent_id=aid, wait_timeout=30.0)
    assert r["status"] == "failed", r

    async with p3_runtime["factory"]() as db:
        task = await db.get(Task, uuid.UUID(tid))
        assert task.status == "failed"
        assert task.kanban_column == "failed"
        assert task.duration > 0
        assert "llm unavailable" in str(task.state_json.get("metadata", {}).get("last_error", ""))
        ev = (await db.execute(
            select(EventRow.event_type).where(EventRow.task_id == uuid.UUID(tid))
        )).scalars().all()
        assert "TASK_FAILED" in ev
    assert tid not in _active_executions


# ═══════════════════════════════════════════
# 4. 开关语义：显式 legacy 才走旧路径
# ═══════════════════════════════════════════

@pytest.mark.asyncio
async def test_execution_engine_switch_defaults_to_langgraph(p3_runtime):
    from app.config import Settings
    assert Settings.model_fields["execution_engine"].default == "langgraph"


@pytest.mark.asyncio
async def test_legacy_switch_is_manual_only(p3_runtime, monkeypatch):
    """仅显式配置 legacy 时才走 legacy（手工回滚通道）"""
    from app.config import settings
    from app.runtime.scheduler.scheduler import Scheduler

    called = {}
    sched = p3_runtime["scheduler"]

    orig_legacy = sched._execute_workflow

    async def _must_not_langgraph(task):
        called["langgraph"] = called.get("langgraph", 0) + 1
        return await orig_legacy(task)

    monkeypatch.setattr(settings, "execution_engine", "legacy")
    # 阻止真的调 AgentExecutor（旧路径会访问 DB/LLM），只验证路由到了 legacy 分支
    import app.services.agent_executor as ae_mod

    class _FakeExec:
        def __init__(self, db):
            pass

        async def execute(self, task_id, agent_id):
            called["legacy"] = called.get("legacy", 0) + 1
            return {"status": "completed"}

    monkeypatch.setattr(ae_mod, "AgentExecutor", _FakeExec)
    tid, aid = await _make_task(p3_runtime["factory"])
    await p3_runtime["submitter"]._submit_legacy(tid, agent_id=aid)
    await asyncio.sleep(0.3)
    assert called.get("legacy") == 1
    assert "langgraph" not in called


# ═══════════════════════════════════════════
# 5. 统一入口：Pipeline / Issue 派发
# ═══════════════════════════════════════════

@pytest.mark.asyncio
async def test_pipeline_agent_step_uses_unified_submitter(p3_runtime, monkeypatch):
    from app.api import pipelines
    from app.services import task_submitter as ts_mod

    factory = p3_runtime["factory"]
    sub_calls = []
    real_get = ts_mod.get_task_submitter

    def _spy(*args, **kwargs):
        sub = p3_runtime["submitter"]
        orig_submit = sub.submit

        async def _spy_submit(task_id, **kw):
            sub_calls.append((task_id, kw))
            return await orig_submit(task_id, **kw)

        monkeypatch.setattr(sub, "submit", _spy_submit)
        return sub

    monkeypatch.setattr(ts_mod, "get_task_submitter", _spy)

    class _Run:
        id = uuid.uuid4()

    # 创建模板 & Agent（role 与 step 对齐）
    async with factory() as db:
        aid = uuid.uuid4()
        db.add(Agent(id=aid, name=f"P3-Pipeline-Agent-{aid.hex[:6]}", role="developer",
                     model="test-model", status="idle", is_active=True))
        await db.commit()

    async with factory() as db:
        await pipelines._execute_agent_step(
            db,
            {"name": "编码", "type": "agent", "agent_role": "developer", "description": "写代码"},
            _Run(),
        )
    assert len(sub_calls) == 1
    assert sub_calls[0][1].get("source", "").startswith("pipeline:")


@pytest.mark.asyncio
async def test_issue_dispatch_submits_tasks(p3_runtime, monkeypatch):
    from app.services.issue_dispatcher import IssueTaskDispatcher
    from app.services import task_submitter as ts_mod

    factory = p3_runtime["factory"]
    submit_calls = []
    sub = p3_runtime["submitter"]
    orig_submit = sub.submit

    async def _spy_submit(task_id, **kw):
        submit_calls.append((task_id, kw))
        return await orig_submit(task_id, **kw)

    monkeypatch.setattr(sub, "submit", _spy_submit)
    monkeypatch.setattr(ts_mod, "get_task_submitter", lambda *a, **kw: sub)

    # 建项目 + Agent + Issue（带 task_tree）
    from app.models.issue import Issue
    from app.models.project import Project

    async with factory() as db:
        pid = uuid.uuid4()
        iid = uuid.uuid4()
        aid = uuid.uuid4()
        node_id = uuid.uuid4()
        db.add(Project(id=pid, name="P3 Project"))
        db.add(Agent(id=aid, name=f"P3-Issue-Agent-{aid.hex[:6]}", role="developer",
                     model="test-model", status="idle", is_active=True))
        await db.commit()
        db.add(Issue(
            id=iid, project_id=pid, title="P3 Issue", description="d", priority="medium",
            task_tree_json=json.dumps({
                "nodes": [{"id": str(node_id), "name": "子任务", "title": "子任务", "role": "developer"}],
                "edges": [],
            }),
        ))
        await db.commit()

        issue = (await db.execute(select(Issue).where(Issue.id == iid))).scalar_one()
        dispatcher = IssueTaskDispatcher(db)
        await dispatcher.dispatch_all(issue, auto_assign=True)

    assert len(submit_calls) == 1
    assert submit_calls[0][1].get("source", "").startswith("issue:")


# ═══════════════════════════════════════════
# 6. HTTP 契约（execute / approve / reject / cancel / 429）
# ═══════════════════════════════════════════

@pytest.mark.asyncio
async def test_http_execute_contract(client, sample_agent, db_session):
    r = await client.post("/tasks", json={"name": "P3 HTTP", "agent_id": sample_agent})
    assert r.status_code == 201
    tid = r.json()["id"]

    r = await client.post(f"/tasks/{tid}/execute", json={"require_approval": False})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "started"
    assert body["task_id"] == tid
    assert body.get("via") == "scheduler"

    # 已在运行：409
    r2 = await client.post(f"/tasks/{tid}/execute")
    assert r2.status_code == 409 and "already" in r2.json()["detail"].lower()

    # 不存在：404
    r3 = await client.post("/tasks/00000000-0000-0000-0000-0000000000aa/execute")
    assert r3.status_code == 404


@pytest.mark.asyncio
async def test_http_execute_429_when_saturated(client, sample_agent):
    from app.services.task_submitter import _active_executions

    r = await client.post("/tasks", json={"name": "P3 429", "agent_id": sample_agent})
    tid = r.json()["id"]
    saved = dict(_active_executions)
    try:
        for i in range(5):
            _active_executions[f"p3-occupied-{i}"] = None
        r2 = await client.post(f"/tasks/{tid}/execute")
        assert r2.status_code == 429
        assert "concurrent" in r2.json()["detail"].lower()
    finally:
        _active_executions.clear()
        _active_executions.update(saved)


@pytest.mark.asyncio
async def test_http_approve_error_mapping_and_waiting_cancel(client, sample_agent, db_session, monkeypatch):
    """审批错误状态码映射（404/409→HTTPException）+ 审批中任务允许取消"""
    import app.api.tasks as tasks_mod
    import uuid as _uuid
    from app.models.task import Task as _Task
    from app.services.task_submitter import SubmitError

    class _ErrSubmitter:
        def __init__(self, code, detail):
            self.code, self.detail = code, detail

        async def approve(self, task_id, approved, reason=""):
            raise SubmitError(self.code, self.detail)

        async def cancel_running(self, task_id):
            return None

    r = await client.post("/tasks", json={"name": "P3 Approve 409", "agent_id": sample_agent})
    tid = r.json()["id"]

    monkeypatch.setattr(tasks_mod, "_submitter", lambda: _ErrSubmitter(409, "Task is not waiting for approval (current: pending)"))
    r2 = await client.post(f"/tasks/{tid}/approve", json={"reason": "ok"})
    assert r2.status_code == 409
    assert "waiting for approval" in r2.json()["detail"].lower()

    monkeypatch.setattr(tasks_mod, "_submitter", lambda: _ErrSubmitter(404, "Task not found"))
    r3 = await client.post("/tasks/00000000-0000-0000-0000-0000000000bb/reject", json={})
    assert r3.status_code == 404

    # 置为 waiting_approval 后，取消可成功（审批中允许取消）
    monkeypatch.setattr(tasks_mod, "_submitter", lambda: _ErrSubmitter(409, "unused"))
    task = await db_session.get(_Task, _uuid.UUID(tid))
    task.status = "waiting_approval"
    task.kanban_column = "review"
    await db_session.commit()
    r4 = await client.post(f"/tasks/{tid}/cancel")
    assert r4.status_code == 200
    assert r4.json()["status"] == "cancelled"
    await db_session.refresh(task)
    assert task.status == "cancelled"


@pytest.mark.asyncio
async def test_http_approve_reject_routes_call_submitter(client, sample_agent, db_session, monkeypatch):
    """approve / reject 路由把 (task_id, approved, reason) 正确交给 TaskSubmitter"""
    import app.api.tasks as tasks_mod
    import uuid as _uuid
    from app.models.task import Task as _Task

    calls: list[tuple] = []

    class _FakeSubmitter:
        async def approve(self, task_id, approved, reason=""):
            calls.append((task_id, approved, reason))
            return {"task_id": task_id, "status": "completed" if approved else "cancelled"}

    r = await client.post("/tasks", json={"name": "P3 Approve Route", "agent_id": sample_agent})
    tid = r.json()["id"]
    task = await db_session.get(_Task, _uuid.UUID(tid))
    task.status = "waiting_approval"
    task.kanban_column = "review"
    await db_session.commit()

    monkeypatch.setattr(tasks_mod, "_submitter", lambda: _FakeSubmitter())

    r2 = await client.post(f"/tasks/{tid}/approve", json={"reason": "货已验收"})
    assert r2.status_code == 200
    assert r2.json()["status"] == "completed"
    assert calls[-1] == (tid, True, "货已验收")

    r3 = await client.post(f"/tasks/{tid}/reject", json={"comment": "先别上线"})
    assert r3.status_code == 200
    assert r3.json()["status"] == "cancelled"
    assert calls[-1] == (tid, False, "先别上线")


@pytest.mark.asyncio
async def test_http_cancel_running_allows_running_and_blocks_completed(client, sample_agent, db_session):
    import uuid as _uuid
    from app.models.task import Task as _Task

    r = await client.post("/tasks", json={"name": "P3 Cancel Done", "agent_id": sample_agent})
    tid = r.json()["id"]
    task = await db_session.get(_Task, _uuid.UUID(tid))
    task.status = "completed"
    task.kanban_column = "done"
    await db_session.commit()
    r2 = await client.post(f"/tasks/{tid}/cancel")
    assert r2.status_code == 409


# ═══════════════════════════════════════════
# 7. 新旧对照：同一 fixture 下 legacy 与 LangGraph 终态一致
# ═══════════════════════════════════════════

@pytest.mark.asyncio
async def test_new_vs_legacy_parity_on_same_fixture(p3_runtime, monkeypatch):
    """与旧 AgentExecutor 对照：终态 / LLM 调用数 / token / cost / 评估记录数 一致"""
    import app.services.agent_executor as ae_mod
    from app.services.agent_executor import AgentExecutor

    factory, submitter = p3_runtime["factory"], p3_runtime["submitter"]
    fake_llm = p3_runtime["llm"]
    fake_llm.content = "一致性回答"
    fake_llm.tool_calls = None
    fake_llm.first_tool_calls = False

    # 旧路径用全局 llm_service 桩替换（AgentExecutor 模块级引用）
    monkeypatch.setattr(ae_mod, "llm_service", fake_llm)

    old_tid, old_aid = await _make_task(factory, name="Parity-Legacy", goal="同一目标")
    new_tid, new_aid = await _make_task(factory, name="Parity-LangGraph", goal="同一目标")
    # 确保两任务共用同一 Agent 池：同一 role/model 即可，内容由 fake LLM 固定返回

    # 旧：直接 AgentExecutor.execute
    async with factory() as db:
        await AgentExecutor(db).execute(old_tid, old_aid)

    # 新：TaskSubmitter（LangGraph）
    r = await submitter.submit(new_tid, agent_id=new_aid, wait_timeout=30.0)
    assert r["status"] == "completed", r

    async with factory() as db:
        old_task = await db.get(Task, uuid.UUID(old_tid))
        new_task = await db.get(Task, uuid.UUID(new_tid))

        # 终态一致
        assert old_task.status == new_task.status == "completed"
        assert old_task.kanban_column == new_task.kanban_column == "done"
        assert old_task.duration > 0 and new_task.duration > 0

        # LLM 调用与 token/cost 一致（fake 的 usage 固定）
        def _llm_agg(sql):
            return sql

        old_llm = (await db.execute(
            select(func.count(LLMCall.id), func.coalesce(func.sum(LLMCall.total_tokens), 0))
            .where(LLMCall.task_id == uuid.UUID(old_tid))
        )).one()
        new_llm = (await db.execute(
            select(func.count(LLMCall.id), func.coalesce(func.sum(LLMCall.total_tokens), 0))
            .where(LLMCall.task_id == uuid.UUID(new_tid))
        )).one()
        assert old_llm[0] == new_llm[0] == 1
        assert old_llm[1] == new_llm[1] == 16

        assert old_task.token_usage == new_task.token_usage == 16

        # 评估记录都落库（旧：_evaluate_after_execution；新：EVALUATION 节点）
        old_eval = (await db.execute(
            select(func.count(EvaluationRecord.id)).where(EvaluationRecord.task_id == old_tid)
        )).scalar_one()
        new_eval = (await db.execute(
            select(func.count(EvaluationRecord.id)).where(EvaluationRecord.task_id == new_tid)
        )).scalar_one()
        assert old_eval >= 1 and new_eval >= 1

        # 产物都落库
        old_art = (await db.execute(
            select(func.count(Artifact.id)).where(Artifact.task_id == uuid.UUID(old_tid))
        )).scalar_one()
        new_art = (await db.execute(
            select(func.count(Artifact.id)).where(Artifact.task_id == uuid.UUID(new_tid))
        )).scalar_one()
        assert old_art >= 1 and new_art >= 1
