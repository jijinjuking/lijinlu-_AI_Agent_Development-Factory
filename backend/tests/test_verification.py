"""
Verification 节点测试 — 真实执行 + 断言比对（不是 LLM 打分）

覆盖：
1. verify_python：通过 / 断言失败 / 输出比对 / 期望异常 / 空用例冒烟 /
   JSON 字符串用例 / 语法错误 / 代码块提取
2. NodeExecutor._execute_verification：
   通过 → metadata.verification.passed=True
   失败 → 结构化报告回灌为 user 消息、outcome=error、attempts 递增
   超过 max_attempts → 抛 NodeExecutionError（任务失败，不把未验证代码当完成）
   无代码 / 非 Python 语言 → 显式失败
3. LangGraph 全链路：start → gen → verify → verify_ok → (通过 → evaluate → end /
   失败 → fix → verify)，FakeLLM 先给错代码再给对代码，验收通过后任务完成
4. Agent 工作流：带 acceptance_cases 时插入 verify/verify_ok/fix；不带时保持原样
5. 统一入口（TaskSubmitter + Scheduler + FakeLLMService）：
   验收通过 → completed；验收始终失败 → failed（不伪装成功）
6. HTTP 契约：创建任务带 acceptance_cases 落 state_json；execute 透传
"""
from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models.agent  # noqa: F401
import app.models.task  # noqa: F401
import app.models.event  # noqa: F401
import app.models.evaluation  # noqa: F401
import app.models.checkpoint  # noqa: F401
import app.models.artifact  # noqa: F401
from app.database import Base
from app.models.agent import Agent
from app.models.event import Event as EventRow
from app.models.task import Task
from app.runtime.execution_engine.exceptions import NodeExecutionError
from app.runtime.execution_engine.langgraph_adapter import LangGraphAdapter
from app.runtime.execution_engine.node_executor import NodeExecutor
from app.runtime.execution_engine.verification import (
    extract_python_code,
    verify_python,
)
from app.runtime.execution_engine.workflow_schema import (
    EdgeSpec,
    NodeSpec,
    NodeType,
    WorkflowSpec,
    create_default_state,
)

GOOD_CODE = "```python\ndef add(a, b):\n    return a + b\n```"
BAD_CODE = "```python\ndef add(a, b):\n    return a - b\n```"
CASES = [{"name": "basic", "code": "assert add(2, 3) == 5"}]


# ═══════════════════════════════════════════
# 1. verify_python 执行器
# ═══════════════════════════════════════════


class TestVerifyPython:
    @pytest.mark.asyncio
    async def test_all_cases_pass(self):
        code = "def add(a, b):\n    return a + b\n"
        report = await verify_python(code, [
            {"name": "basic", "code": "assert add(2, 3) == 5"},
            {"name": "stdout", "code": "print(add(1, 1))", "expect_output": "2"},
            {"name": "err_path", "code": "add('a', 1)", "expect_error": True},
        ])
        assert report.passed is True
        assert (report.total, report.passed_count, report.failed_count) == (3, 3, 0)
        assert all(c.passed for c in report.cases)

    @pytest.mark.asyncio
    async def test_assertion_failure_reports_structured_feedback(self):
        code = "def add(a, b):\n    return a - b\n"
        report = await verify_python(code, CASES)
        assert report.passed is False
        assert report.failed_count == 1
        failed = report.cases[0]
        assert failed.name == "basic"
        assert failed.passed is False
        assert "exit_code=1" in failed.reason
        assert "AssertionError" in failed.stderr
        fb = report.feedback_text()
        assert "用例: basic" in fb and "AssertionError" in fb

    @pytest.mark.asyncio
    async def test_expect_output_mismatch(self):
        code = "def add(a, b):\n    return a + b\n"
        report = await verify_python(code, [
            {"name": "out", "code": "print(add(1, 1))", "expect_output": "3"},
        ])
        assert report.passed is False
        assert "输出不符" in report.cases[0].reason

    @pytest.mark.asyncio
    async def test_expect_error_but_no_error(self):
        code = "def add(a, b):\n    return a + b\n"
        report = await verify_python(code, [
            {"name": "should_raise", "code": "add(1, 2)", "expect_error": True},
        ])
        assert report.passed is False
        assert "期望用例抛出错误" in report.cases[0].reason

    @pytest.mark.asyncio
    async def test_syntax_error_is_failure_not_crash(self):
        report = await verify_python("def add(a, b)\n    return a + b\n", CASES)
        assert report.passed is False
        assert "SyntaxError" in report.cases[0].stderr

    @pytest.mark.asyncio
    async def test_empty_cases_smoke(self):
        # 无用例 + smoke → 只验证语法/导入期（冒烟）
        report = await verify_python("def add(a, b):\n    return a + b\n", [], smoke=True)
        assert report.passed is True
        assert report.total == 1 and report.cases[0].name == "smoke"
        # 无用例 + 不冒烟 → 显式失败（不能当成通过）
        r2 = await verify_python("def add(a, b):\n    return a + b\n", [], smoke=False)
        assert r2.passed is False and "用例" in r2.error

    @pytest.mark.asyncio
    async def test_no_code_is_explicit_failure(self):
        report = await verify_python("", CASES)
        assert report.passed is False
        assert "未找到待验收的代码" in report.error

    @pytest.mark.asyncio
    async def test_json_string_cases(self):
        code = "def add(a, b):\n    return a + b\n"
        report = await verify_python(code, json.dumps(CASES))
        assert report.passed is True and report.total == 1

    def test_extract_python_code(self):
        assert "return a+b" in extract_python_code("说明\n```python\ndef add(a,b):\n    return a+b\n```")
        assert extract_python_code("x = 1\n") == "x = 1"
        # 多个代码块取最后一个（生成节点常先解释再给完整代码）
        txt = "```python\n# old\n```\n修正后：\n```python\nx = 42\n```"
        assert extract_python_code(txt) == "x = 42"


# ═══════════════════════════════════════════
# 2. NodeExecutor 验收节点
# ═══════════════════════════════════════════


def _verify_node(max_attempts: int = 3, cases: Any = None) -> NodeSpec:
    return NodeSpec(
        id="verify",
        type=NodeType.VERIFICATION,
        label="执行验收",
        config={
            "language": "python",
            "cases": cases if cases is not None else CASES,
            "max_attempts": max_attempts,
            "timeout_sec": 10,
        },
    )


def _state_with_assistant(content: str, **meta: Any) -> dict:
    st = create_default_state(task_id="t-verify")
    st["messages"] = [
        {"role": "user", "content": "写一个 add 函数"},
        {"role": "assistant", "content": content},
    ]
    st["metadata"] = dict(meta)
    return st


class TestVerificationNode:
    @pytest.mark.asyncio
    async def test_passes_when_code_satisfies_cases(self):
        executor = NodeExecutor()
        delta = await executor.execute_node(_verify_node(), _state_with_assistant(GOOD_CODE))
        # execute_node 把 _step_outcome 收进 steps[0]，不留在 delta 顶层
        assert delta["steps"][0]["outcome"] == "success"
        v = delta["metadata"]["verification"]
        assert v["passed"] is True and v["attempts"] == 1
        assert v["total"] == 1 and v["passed_count"] == 1
        assert delta["metadata"]["verification_results"]["verify"]["passed"] is True

    @pytest.mark.asyncio
    async def test_failure_feeds_back_structured_report(self):
        executor = NodeExecutor()
        delta = await executor.execute_node(_verify_node(max_attempts=3), _state_with_assistant(BAD_CODE))
        assert delta["steps"][0]["outcome"] == "error"
        assert "failed 1/1" in delta["steps"][0]["detail"]
        v = delta["metadata"]["verification"]
        assert v["passed"] is False and v["attempts"] == 1
        # 结构化失败报告回灌为 user 消息
        msgs = delta["messages"]
        assert msgs and msgs[0]["role"] == "user"
        assert "验收未通过" in msgs[0]["content"]
        assert "AssertionError" in msgs[0]["content"]
        assert "basic" in msgs[0]["content"]

    @pytest.mark.asyncio
    async def test_exhausted_attempts_raises_node_error(self):
        executor = NodeExecutor()
        st = _state_with_assistant(BAD_CODE)
        st["metadata"] = {"verification": {"attempts": 2}}  # 已试 2 次
        with pytest.raises(NodeExecutionError) as ei:
            await executor.execute_node(_verify_node(max_attempts=3), st)
        assert "验收失败" in str(ei.value)
        assert "已尝试 3 次" in str(ei.value)

    @pytest.mark.asyncio
    async def test_missing_code_is_explicit_failure(self):
        executor = NodeExecutor()
        st = create_default_state(task_id="t-verify")
        st["messages"] = [{"role": "user", "content": "hi"}]
        # 无代码 → 显式失败；max_attempts=1 时第 1 次即达上限 → 抛错，不伪装通过
        with pytest.raises(NodeExecutionError) as ei:
            await executor.execute_node(_verify_node(max_attempts=1), st)
        assert "验收失败" in str(ei.value)
        assert "未找到待验收的代码" in str(ei.value)

    @pytest.mark.asyncio
    async def test_unsupported_language_is_error(self):
        executor = NodeExecutor()
        node = NodeSpec(
            id="verify", type=NodeType.VERIFICATION,
            config={"language": "javascript", "cases": CASES, "max_attempts": 3},
        )
        delta = await executor.execute_node(node, _state_with_assistant(GOOD_CODE))
        assert delta["steps"][0]["outcome"] == "error"
        assert "只支持 Python" in delta["steps"][0]["detail"]


# ═══════════════════════════════════════════
# 3. LangGraph 全链路（verify → fix → verify）
# ═══════════════════════════════════════════


def _verification_workflow() -> WorkflowSpec:
    return WorkflowSpec(
        name="verify_loop",
        nodes=[
            NodeSpec(id="start", type=NodeType.START),
            NodeSpec(id="gen", type=NodeType.LLM, config={"system_prompt": "写代码"}),
            NodeSpec(
                id="verify", type=NodeType.VERIFICATION,
                config={"language": "python", "cases": CASES, "max_attempts": 3, "timeout_sec": 10},
            ),
            NodeSpec(
                id="verify_ok", type=NodeType.CONDITION,
                config={"expression": "state.metadata.verification.passed == True"},
            ),
            NodeSpec(id="fix", type=NodeType.LLM, config={"system_prompt": "修代码"}),
            NodeSpec(id="evaluate", type=NodeType.EVALUATION, config={"scope": "task"}),
            NodeSpec(id="end", type=NodeType.END),
        ],
        edges=[
            EdgeSpec(source="start", target="gen"),
            EdgeSpec(source="gen", target="verify"),
            EdgeSpec(source="verify", target="verify_ok"),
            EdgeSpec(source="verify_ok", target="evaluate", condition="true"),
            EdgeSpec(source="verify_ok", target="fix"),
            EdgeSpec(source="fix", target="verify"),
            EdgeSpec(source="evaluate", target="end"),
        ],
    )


class TestVerificationWorkflow:
    @pytest.mark.asyncio
    async def test_wrong_then_fixed_passes_after_retry(self):
        calls: list[str] = []

        async def fake_llm(system_prompt, messages, config):
            calls.append(system_prompt)
            # 第 1 次生成错代码；看到失败报告后修正
            last = messages[-1]["content"] if messages else ""
            if "验收未通过" in last:
                return {"content": GOOD_CODE}
            return {"content": BAD_CODE}

        executor = NodeExecutor(llm_callable=fake_llm)
        adapter = LangGraphAdapter(node_executor=executor)
        graph = adapter.build(_verification_workflow())

        events = []
        async for evt in adapter.astream(graph, create_default_state(task_id="t-v1"), "t-v1"):
            events.append(evt)

        assert events[-1]["event"] == "completed"
        final = events[-1]["state"]
        v = final["metadata"]["verification"]
        assert v["passed"] is True
        assert v["attempts"] == 2
        node_seq = [s["node"] for s in final["steps"]]
        assert node_seq.count("verify") == 2
        assert "fix" in node_seq
        assert node_seq.index("verify") < node_seq.index("fix") < len(node_seq) - 1
        # fix 调用时带上了结构化失败报告
        assert any("验收未通过" in m.get("content", "") for m in final["messages"] if m["role"] == "user")
        assert len(calls) == 2  # gen + fix

    @pytest.mark.asyncio
    async def test_always_wrong_code_fails_task(self):
        async def fake_llm(system_prompt, messages, config):
            return {"content": BAD_CODE}

        executor = NodeExecutor(llm_callable=fake_llm)
        adapter = LangGraphAdapter(node_executor=executor)
        graph = adapter.build(_verification_workflow())

        events = []
        with pytest.raises(NodeExecutionError):
            async for evt in adapter.astream(graph, create_default_state(task_id="t-v2"), "t-v2"):
                events.append(evt)
        # 错误事件被产出（任务落 failed 而不是伪装 completed）
        assert any(e["event"] == "error" for e in events)
        assert not any(e["event"] == "completed" for e in events)

    @pytest.mark.asyncio
    async def test_first_try_pass_skips_fix(self):
        async def fake_llm(system_prompt, messages, config):
            return {"content": GOOD_CODE}

        executor = NodeExecutor(llm_callable=fake_llm)
        adapter = LangGraphAdapter(node_executor=executor)
        graph = adapter.build(_verification_workflow())

        events = []
        async for evt in adapter.astream(graph, create_default_state(task_id="t-v3"), "t-v3"):
            events.append(evt)
        assert events[-1]["event"] == "completed"
        node_seq = [s["node"] for s in events[-1]["state"]["steps"]]
        assert node_seq.count("verify") == 1
        assert "fix" not in node_seq
        assert events[-1]["state"]["metadata"]["verification"]["attempts"] == 1


# ═══════════════════════════════════════════
# 4. Agent 工作流装配
# ═══════════════════════════════════════════


class TestAgentWorkflowVerification:
    @pytest.mark.asyncio
    async def test_spec_includes_verification_loop_when_cases_given(self):
        from app.services.agent_workflow import build_agent_workflow_spec

        class _Agent:
            name = "A"
            role = "developer"
            model = "mock:demo"
            system_prompt = ""

        class _Task:
            id = uuid.uuid4()
            name = "t"
            goal_description = "写 add"
            state_json = {"metadata": {"acceptance_cases": CASES}}

        spec = await build_agent_workflow_spec(_Agent(), _Task())
        ids = [n.id for n in spec.nodes]
        assert "verify" in ids and "verify_ok" in ids and "fix" in ids
        types = {n.id: n.type for n in spec.nodes}
        assert types["verify"] == NodeType.VERIFICATION
        assert types["verify_ok"] == NodeType.CONDITION
        # 验收通过 → evaluate；失败 → fix → verify
        targets = {(e.source, e.target, e.condition) for e in spec.edges}
        assert ("verify_ok", "evaluate", "true") in targets
        assert ("verify_ok", "fix", None) in targets
        assert ("fix", "verify", None) in targets

    @pytest.mark.asyncio
    async def test_spec_without_cases_has_no_verification_nodes(self):
        from app.services.agent_workflow import build_agent_workflow_spec

        class _Agent:
            name = "A"
            role = "developer"
            model = "mock:demo"
            system_prompt = ""

        class _Task:
            id = uuid.uuid4()
            name = "t"
            goal_description = "hi"
            state_json = {}

        spec = await build_agent_workflow_spec(_Agent(), _Task())
        ids = [n.id for n in spec.nodes]
        assert "verify" not in ids
        assert {"start", "think", "check_tools", "respond", "evaluate", "end"} <= set(ids)


# ═══════════════════════════════════════════
# 5. 统一入口端到端（TaskSubmitter → Scheduler → LangGraph → Finalizer）
# ═══════════════════════════════════════════


@pytest_asyncio.fixture
async def v_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'verification.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


class ScriptedLLMService:
    """按调用顺序返回脚本化内容的 LLM 替身（同时写 llm_calls）。"""

    def __init__(self, contents: list[str]):
        self.contents = list(contents)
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
        idx = min(len(self.calls) - 1, len(self.contents) - 1)
        return self.contents[idx], dict(usage), None, None


async def _no_ctx(self, *args, **kwargs):
    class _R:
        context = ""
    return _R()


async def _build_runtime(factory, monkeypatch, llm):
    from app.bootstrap import bootstrap_runtime
    from app.runtime.scheduler.scheduler import Scheduler
    from app.services.task_submitter import TaskSubmitter
    from app.runtime.context_engine import context_engine

    monkeypatch.setattr(context_engine, "build", _no_ctx.__get__(context_engine, type(context_engine)))
    sched = Scheduler()
    comps = await bootstrap_runtime(session_factory=factory, llm_service=llm, scheduler=sched)
    await sched.register_worker("v-worker", ["agent", "general"])
    await sched.start()
    submitter = TaskSubmitter(
        session_factory=factory, scheduler=sched,
        adapter=sched._adapter, finalizer=sched._finalizer, checkpointer=comps.checkpointer,
    )
    return sched, submitter


async def _make_task(factory, *, cases=None) -> tuple[str, str]:
    aid, tid = uuid.uuid4(), uuid.uuid4()
    st = {"metadata": {"acceptance_cases": cases}} if cases else {}
    async with factory() as db:
        db.add(Agent(id=aid, name=f"V-Agent-{aid.hex[:6]}", role="developer",
                     model="test-model", status="idle", is_active=True))
        db.add(Task(id=tid, name="verify task", title="verify task",
                    goal_description="写一个 add 函数", agent_id=aid,
                    status="pending", kanban_column="todo", priority="medium",
                    state_json=st))
        await db.commit()
    return str(tid), str(aid)


class TestVerificationEndToEnd:
    @pytest.mark.asyncio
    async def test_task_completes_only_after_acceptance_passes(self, v_factory, monkeypatch):
        from app.core.event_bridge import (
            install_event_bridges,
            reset_event_bridges,
            uninstall_event_bridges,
        )

        llm = ScriptedLLMService([BAD_CODE, GOOD_CODE])
        sched, submitter = await _build_runtime(v_factory, monkeypatch, llm)
        reset_event_bridges()
        persister = install_event_bridges(session_factory=v_factory)
        try:
            tid, aid = await _make_task(v_factory, cases=CASES)
            r = await submitter.submit(tid, agent_id=aid, wait_timeout=30.0)
            assert r["status"] == "completed", r

            if persister is not None:
                await persister.flush()
            async with v_factory() as db:
                task = await db.get(Task, uuid.UUID(tid))
                assert task.status == "completed"
                st = task.state_json
                v = st["metadata"]["verification"]
                assert v["passed"] is True and v["attempts"] == 2
                node_seq = [s.get("node") for s in st.get("steps", [])]
                assert node_seq.count("verify") == 2
                assert "fix" in node_seq
                ev_types = (await db.execute(
                    select(EventRow.event_type).where(EventRow.task_id == uuid.UUID(tid))
                )).scalars().all()
                # 验收结果作为非生命周期事件经 EventBus 桥接落库
                assert "VERIFICATION_COMPLETED" in ev_types
        finally:
            await uninstall_event_bridges()
            reset_event_bridges()
            await sched.stop()

    @pytest.mark.asyncio
    async def test_task_fails_when_acceptance_never_passes(self, v_factory, monkeypatch):
        llm = ScriptedLLMService([BAD_CODE])  # 永远错代码
        sched, submitter = await _build_runtime(v_factory, monkeypatch, llm)
        try:
            tid, aid = await _make_task(v_factory, cases=CASES)
            r = await submitter.submit(tid, agent_id=aid, wait_timeout=30.0)
            assert r["status"] == "failed", r

            async with v_factory() as db:
                task = await db.get(Task, uuid.UUID(tid))
                assert task.status == "failed"
                assert task.kanban_column == "failed"
                st = task.state_json
                v = st["metadata"]["verification"]
                assert v["passed"] is False and v["attempts"] == 3
                err = st["metadata"].get("last_error", "")
                assert "验收失败" in err
                ev_types = (await db.execute(
                    select(EventRow.event_type).where(EventRow.task_id == uuid.UUID(tid))
                )).scalars().all()
                assert "TASK_FAILED" in ev_types
        finally:
            await sched.stop()

    @pytest.mark.asyncio
    async def test_task_without_cases_unchanged(self, v_factory, monkeypatch):
        llm = ScriptedLLMService(["P3 answer"])
        sched, submitter = await _build_runtime(v_factory, monkeypatch, llm)
        try:
            tid, aid = await _make_task(v_factory)
            r = await submitter.submit(tid, agent_id=aid, wait_timeout=30.0)
            assert r["status"] == "completed", r
            async with v_factory() as db:
                task = await db.get(Task, uuid.UUID(tid))
                node_seq = [s.get("node") for s in task.state_json.get("steps", [])]
                assert "verify" not in node_seq
        finally:
            await sched.stop()


# ═══════════════════════════════════════════
# 6. HTTP 契约
# ═══════════════════════════════════════════


@pytest.mark.asyncio
async def test_create_task_persists_acceptance_cases(client, sample_agent, db_session):
    r = await client.post("/tasks", json={
        "name": "验收任务",
        "goal_description": "写 add",
        "agent_id": sample_agent,
        "acceptance_cases": CASES,
    })
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    task = await db_session.get(Task, uuid.UUID(tid))
    assert task.state_json["metadata"]["acceptance_cases"] == CASES


@pytest.mark.asyncio
async def test_execute_task_forwards_acceptance_cases(client, sample_agent, monkeypatch):
    import app.api.tasks as tasks_mod

    seen: dict[str, Any] = {}

    class _FakeSubmitter:
        async def submit(self, task_id, **kwargs):
            seen.update(kwargs)
            return {"status": "started", "task_id": task_id, "via": "scheduler"}

    monkeypatch.setattr(tasks_mod, "_submitter", lambda: _FakeSubmitter())
    r = await client.post("/tasks", json={"name": "验收 execute", "agent_id": sample_agent})
    tid = r.json()["id"]
    r2 = await client.post(f"/tasks/{tid}/execute", json={
        "acceptance_cases": CASES, "verification_max_attempts": 4,
    })
    assert r2.status_code == 200
    assert seen["acceptance_cases"] == CASES
    assert seen["verification_max_attempts"] == 4
