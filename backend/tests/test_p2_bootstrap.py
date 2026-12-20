"""P2 组件装配测试：真实 LLM runner / 动态 TOOL / 权限审计 / EVALUATION / bootstrap DI"""
from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select, func

from app.runtime.execution_engine.langgraph_adapter import LangGraphAdapter
from app.runtime.execution_engine.llm_runner import LLMRunner
from app.runtime.execution_engine.node_executor import NodeExecutor
from app.runtime.execution_engine.workflow_schema import (
    EdgeSpec,
    NodeSpec,
    NodeType,
    WorkflowSpec,
    create_default_state,
)
from app.runtime.tool_runtime.executor import ToolExecutor
from app.runtime.tool_runtime.models import (
    ExecutionResult,
    ExecutionStatus,
    PermissionLevel,
    ToolInfo,
)
from app.runtime.tool_runtime.registry import ToolRegistry


# ── 共享 fixture：独立临时 SQLite（含 llm_calls / tool_executions / evaluation_records） ──

@pytest_asyncio.fixture
async def p2_session_factory(tmp_path):
    """独立临时库 + session 工厂（每次 bootstrap 用短会话）"""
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

    db_file = tmp_path / "p2_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


class FakeLLMService:
    """可控的 LLMService 替身：记录调用入参并返回预设响应。

    与真实 LLMService.chat 一致：传入 db 时写一条 llm_calls 记录（_record_call）。
    """

    def __init__(self, content="real answer", tool_calls=None, usage=None):
        self.content = content
        self.tool_calls = tool_calls
        self.usage = usage or {
            "prompt_tokens": 12,
            "completion_tokens": 8,
            "total_tokens": 20,
        }
        self.calls: list[dict] = []

    async def chat(self, **kwargs):
        self.calls.append(kwargs)
        db = kwargs.get("db")
        if db is not None:
            from app.services.llm_service import _record_call
            usage = self.usage
            await _record_call(
                db,
                kwargs.get("model", "test-model"),
                usage["prompt_tokens"], usage["completion_tokens"], usage["total_tokens"],
                cost=0.0,
                latency_ms=1,
                task_id=str(kwargs.get("task_id") or ""),
                agent_id=str(kwargs.get("agent_id") or ""),
                agent_name=kwargs.get("agent_name", ""),
                task_type=kwargs.get("task_type", ""),
            )
        return self.content, dict(self.usage), None, self.tool_calls


def _mock_tool_adapter_factory(status=ExecutionStatus.COMPLETED, output="tool-ok"):
    async def _adapter(args: dict, ctx):
        if status == ExecutionStatus.COMPLETED:
            return ExecutionResult(tool_name="dyn_tool", status=status, output=output)
        return ExecutionResult(tool_name="dyn_tool", status=status, error="permission denied")

    return _adapter


class MockRegistry:
    def __init__(self, tools=None):
        self._tools = tools or {}

    def get(self, name):
        return self._tools.get(name)

    def list_all(self):
        return list(self._tools.values())


def _tool_info(name, level=PermissionLevel.NORMAL):
    return ToolInfo(
        name=name,
        display_name=name,
        description=f"tool {name}",
        parameters_schema={"type": "object", "properties": {}, "required": []},
        permission_level=level,
        adapter=_mock_tool_adapter_factory(),
    )


# ═══════════════════════════════════════════
# 1. LLM Runner：真实调用 + llm_calls 落库
# ═══════════════════════════════════════════

class TestLLMRunner:
    @pytest.mark.asyncio
    async def test_runner_calls_llm_service_and_passes_tools(self):
        svc = FakeLLMService(content="hello world")
        runner = LLMRunner(llm_service=svc, session_factory=None, default_model="test-model")

        result = await runner(
            "You are helpful.",
            [{"role": "user", "content": "hi"}],
            {"model": "test-model", "tools": [{"type": "function"}], "task_id": "t1"},
        )

        assert result["content"] == "hello world"
        assert result["tokens"] == 20
        call = svc.calls[0]
        assert call["model"] == "test-model"
        assert call["task_type"] == "workflow_node"
        assert call["tools"] == [{"type": "function"}]
        assert call["stream"] is False
        msgs = call["messages"]
        assert msgs[0] == {"role": "system", "content": "You are helpful."}
        assert msgs[1]["role"] == "user"

    @pytest.mark.asyncio
    async def test_llm_node_writes_llm_calls_record(self, p2_session_factory):
        from app.models.event import LLMCall

        svc = FakeLLMService(content="real answer")
        runner = LLMRunner(
            llm_service=svc, session_factory=p2_session_factory, default_model="test-model",
        )
        executor = NodeExecutor(llm_callable=runner, session_factory=p2_session_factory)
        node = NodeSpec(id="ask", type=NodeType.LLM,
                        config={"system_prompt": "reply in one word", "model": "test-model"})
        state = create_default_state(task_id=str(uuid.uuid4()))
        state["messages"] = [{"role": "user", "content": "ping"}]

        delta = await executor.execute_node(node, state)

        assert delta["llm_call_count"] == 1
        assert delta["messages"][0]["role"] == "assistant"
        assert delta["messages"][0]["content"] == "real answer"

        async with p2_session_factory() as s:
            rows = (await s.execute(select(LLMCall))).scalars().all()
            assert len(rows) == 1
            row = rows[0]
            assert row.task_type == "workflow_node"
            assert row.model == "test-model"
            assert row.total_tokens == 20
            assert row.prompt_tokens == 12
            assert row.completion_tokens == 8

    @pytest.mark.asyncio
    async def test_llm_node_passes_tool_schema_when_configured(self):
        captured = {}

        async def spy_llm(system_prompt, messages, config):
            captured.update(config)
            return {"content": "done"}

        registry = MockRegistry({"shell_exec": _tool_info("shell_exec")})
        tool_exec = ToolExecutor(registry=registry)
        executor = NodeExecutor(tool_executor=tool_exec, llm_callable=spy_llm)
        node = NodeSpec(id="planner", type=NodeType.LLM, config={
            "system_prompt": "use tools", "tools": ["shell_exec"],
        })
        state = create_default_state(task_id="t1")

        await executor.execute_node(node, state)

        assert "tools" in captured
        assert captured["tools"][0]["function"]["name"] == "shell_exec"
        assert captured["task_id"] == "t1"


# ═══════════════════════════════════════════
# 2. 动态 TOOL 节点：tool_calls → ToolExecutor → tool 消息 + 计数
# ═══════════════════════════════════════════

class TestDynamicToolNode:
    @pytest.mark.asyncio
    async def test_dynamic_tool_executes_tool_calls_and_writes_messages(self):
        registry = MockRegistry({
            "dyn_tool": _tool_info("dyn_tool"),
        })
        tool_exec = ToolExecutor(registry=registry)
        executor = NodeExecutor(tool_executor=tool_exec)

        state = create_default_state(task_id="t1")
        state["messages"] = [
            {"role": "user", "content": "run tool"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "dyn_tool", "arguments": "{\"x\": 1}"},
                }],
            },
        ]
        node = NodeSpec(id="run_tools", type=NodeType.TOOL, config={})  # dynamic

        delta = await executor.execute_node(node, state)

        assert delta["tool_calls_total"] == 1
        assert delta["tool_calls_success"] == 1
        tool_msgs = [m for m in delta["messages"] if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        assert tool_msgs[0]["tool_call_id"] == "call_1"
        assert tool_msgs[0]["status"] == "completed"
        assert "tool-ok" in tool_msgs[0]["content"]

    @pytest.mark.asyncio
    async def test_dynamic_tool_skips_already_answered_calls(self):
        registry = MockRegistry({"dyn_tool": _tool_info("dyn_tool")})
        executor = NodeExecutor(tool_executor=ToolExecutor(registry=registry))

        state = create_default_state(task_id="t1")
        state["messages"] = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "call_1", "type": "function",
                    "function": {"name": "dyn_tool", "arguments": "{}"},
                }],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "done"},
        ]
        node = NodeSpec(id="run_tools", type=NodeType.TOOL, config={})

        delta = await executor.execute_node(node, state)
        assert delta.get("tool_calls_total", 0) == 0
        assert delta["messages"] == []

    @pytest.mark.asyncio
    async def test_dynamic_tool_end_to_end_with_llm_node(self, p2_session_factory):
        """真实链路：LLM 返回 tool_calls → 动态 TOOL 节点执行 → tool_executions 落库"""
        from app.models.tool import ToolExecution
        from app.models.event import LLMCall

        llm_tool_calls = [{
            "id": "call_abc",
            "name": "shell_exec",
            "arguments": {"command": "echo hi"},
        }]
        svc = FakeLLMService(content="", tool_calls=llm_tool_calls)
        runner = LLMRunner(llm_service=svc, session_factory=p2_session_factory,
                           default_model="test-model")

        registry = MockRegistry({
            "shell_exec": ToolInfo(
                name="shell_exec",
                display_name="shell",
                description="run shell",
                parameters_schema={
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                    "required": ["command"],
                },
                permission_level=PermissionLevel.NORMAL,
                adapter=_mock_tool_adapter_factory(output="hi\n"),
            ),
        })
        tool_exec = ToolExecutor(registry=registry)

        # 用真实审计落库（payload 写 tool_executions）
        from app.runtime.tool_runtime.audit import AuditLogger

        class _AuditWithFactory(AuditLogger):
            def __init__(self, factory):
                super().__init__(db=None)
                self._factory = factory

            async def log(self, *args, **kwargs):
                async with self._factory() as session:
                    self.db = session
                    await super().log(*args, **kwargs)

        tool_exec.audit = _AuditWithFactory(p2_session_factory)

        executor = NodeExecutor(
            tool_executor=tool_exec, llm_callable=runner,
            session_factory=p2_session_factory,
        )
        spec = WorkflowSpec(
            name="llm_tool_flow",
            nodes=[
                NodeSpec(id="start", type=NodeType.START),
                NodeSpec(id="think", type=NodeType.LLM,
                         config={"system_prompt": "call shell", "model": "test-model"}),
                NodeSpec(id="act", type=NodeType.TOOL, config={"dynamic": True}),
                NodeSpec(id="end", type=NodeType.END),
            ],
            edges=[
                EdgeSpec(source="start", target="think"),
                EdgeSpec(source="think", target="act"),
                EdgeSpec(source="act", target="end"),
            ],
        )
        adapter = LangGraphAdapter(node_executor=executor)
        graph = adapter.build(spec)
        state = create_default_state(task_id=str(uuid.uuid4()))
        state["messages"] = [{"role": "user", "content": "run echo"}]

        events = [e async for e in adapter.astream(graph, state, state["task_id"])]
        assert events[-1]["event"] == "completed", events[-1]
        final = events[-1]["state"]
        assert final["tool_calls_total"] == 1
        assert final["tool_calls_success"] == 1
        roles = [m.get("role") for m in final["messages"]]
        assert roles.count("assistant") == 1
        assert roles.count("tool") == 1

        async with p2_session_factory() as s:
            execs = (await s.execute(select(ToolExecution))).scalars().all()
            assert len(execs) == 1
            assert execs[0].tool_name == "shell_exec"
            assert execs[0].status in ("completed",)
            llm_rows = (await s.execute(select(func.count()).select_from(LLMCall))).scalar_one()
            assert llm_rows == 1

    @pytest.mark.asyncio
    async def test_permission_denied_writes_audit(self, p2_session_factory):
        """ELEVATED 工具在 NORMAL 权限下 DENIED，并写 tool_executions 审计"""
        from app.models.tool import ToolExecution
        from app.runtime.tool_runtime.audit import AuditLogger

        class _AuditWithFactory(AuditLogger):
            def __init__(self, factory):
                super().__init__(db=None)
                self._factory = factory

            async def log(self, *args, **kwargs):
                async with self._factory() as session:
                    self.db = session
                    await super().log(*args, **kwargs)

        registry = MockRegistry({
            "danger_tool": ToolInfo(
                name="danger_tool", display_name="danger", description="elevated tool",
                parameters_schema={"type": "object", "properties": {}},
                permission_level=PermissionLevel.RESTRICTED,
                adapter=_mock_tool_adapter_factory(),
            ),
        })
        tool_exec = ToolExecutor(registry=registry)
        tool_exec.audit = _AuditWithFactory(p2_session_factory)

        executor = NodeExecutor(tool_executor=tool_exec, session_factory=p2_session_factory)
        node = NodeSpec(id="run_danger", type=NodeType.TOOL,
                        config={"tool_name": "danger_tool", "args_template": {}})
        state = create_default_state(task_id="p2-perm-1")

        delta = await executor.execute_node(node, state)

        assert delta["error_count"] == 1
        msg = delta["messages"][0]
        assert msg["status"] == "denied"

        async with p2_session_factory() as s:
            rows = (await s.execute(select(ToolExecution))).scalars().all()
            assert len(rows) == 1
            assert rows[0].tool_name == "danger_tool"
            assert rows[0].status == "denied"
            assert rows[0].task_id == "p2-perm-1"
            assert "denied" in (rows[0].output_error or "").lower() or "权限" in (rows[0].output_error or "")


# ═══════════════════════════════════════════
# 3. EVALUATION 节点：evaluation_records 落库与 evaluate() 一致
# ═══════════════════════════════════════════

class TestEvaluationNode:
    @pytest.mark.asyncio
    async def test_evaluation_node_persists_record(self, p2_session_factory):
        from app.models.evaluation import EvaluationRecord

        evaluator = None
        from app.runtime.evaluation import SelfEvaluator
        evaluator = SelfEvaluator()

        executor = NodeExecutor(evaluator=evaluator, session_factory=p2_session_factory)
        node = NodeSpec(id="check_quality", type=NodeType.EVALUATION, config={"scope": "node"})
        state = create_default_state(task_id="p2-eval-1", goal="写一个 Hello World")
        state["messages"] = [{"role": "assistant", "content": "Hello World 示例代码"}]

        delta = await executor.execute_node(node, state)

        summary = delta["metadata"]["evaluation"]
        assert summary["node_id"] == "check_quality"
        assert 0.0 <= summary["overall_score"] <= 1.0
        assert summary["persisted"] is True

        async with p2_session_factory() as s:
            rows = (await s.execute(select(EvaluationRecord))).scalars().all()
            assert len(rows) == 1
            rec = rows[0]
            assert rec.task_id == "p2-eval-1"
            assert rec.node_id == "check_quality"
            assert abs(rec.overall_score - summary["overall_score"]) < 1e-6
            assert rec.passed == summary["passed"]
            assert rec.dimension_scores == summary["dimension_scores"]

    @pytest.mark.asyncio
    async def test_evaluation_node_matches_direct_evaluate(self, p2_session_factory):
        """节点内 evaluate 结果与直接调用 evaluate() 一致（同输入）"""
        from app.runtime.evaluation import SelfEvaluator
        from app.runtime.evaluation.models import EvaluationContext

        evaluator = SelfEvaluator()
        ctx = EvaluationContext(
            task_id="p2-eval-2", node_id="q", output_text="答案文本",
            goal_description="问题",
        )
        direct = await evaluator.evaluate(task_id="p2-eval-2", ctx=ctx, node_id="q")

        executor = NodeExecutor(evaluator=evaluator, session_factory=p2_session_factory)
        node = NodeSpec(id="q", type=NodeType.EVALUATION, config={})
        state = create_default_state(task_id="p2-eval-2", goal="问题")
        state["messages"] = [{"role": "assistant", "content": "答案文本"}]

        delta = await executor.execute_node(node, state)
        summary = delta["metadata"]["evaluation"]
        assert abs(summary["overall_score"] - direct.overall_score) < 1e-9
        assert summary["passed"] == direct.passed


# ═══════════════════════════════════════════
# 4. Bootstrap 装配
# ═══════════════════════════════════════════

class TestBootstrap:
    @pytest.mark.asyncio
    async def test_bootstrap_wires_all_components(self, p2_session_factory):
        from app.bootstrap import bootstrap_runtime
        from app.runtime.execution_engine.checkpointer_adapter import CheckpointerAdapter

        comps = await bootstrap_runtime(
            session_factory=p2_session_factory,
            llm_service=FakeLLMService(),
            scheduler=None,
            configure_scheduler=False,
        )
        assert comps.node_executor is not None
        assert comps.adapter is not None
        assert comps.llm_runner is not None
        assert comps.checkpointer is not None
        assert isinstance(comps.checkpointer, CheckpointerAdapter)
        assert comps.adapter.checkpointer_adapter is comps.checkpointer
        assert comps.node_executor.tool_executor is not None
        assert comps.tool_registry.count() >= 3  # 内置 3 工具

    @pytest.mark.asyncio
    async def test_bootstrap_configures_scheduler(self, p2_session_factory):
        from app.bootstrap import bootstrap_runtime
        from app.runtime.scheduler.scheduler import Scheduler

        sched = Scheduler()
        comps = await bootstrap_runtime(
            session_factory=p2_session_factory,
            llm_service=FakeLLMService(),
            scheduler=sched,
        )
        assert sched._node_executor is comps.node_executor
        assert sched._adapter is comps.adapter

    @pytest.mark.asyncio
    async def test_bootstrap_adapter_runs_llm_workflow_end_to_end(self, p2_session_factory):
        """bootstrap 装配的 adapter 能跑通 start → llm → end（真实节点 + 真实落库）"""
        from app.bootstrap import bootstrap_runtime
        from app.models.event import LLMCall

        svc = FakeLLMService(content="ok from bootstrap")
        comps = await bootstrap_runtime(
            session_factory=p2_session_factory,
            llm_service=svc,
            configure_scheduler=False,
        )
        spec = WorkflowSpec(
            name="boot_llm_flow",
            nodes=[
                NodeSpec(id="start", type=NodeType.START),
                NodeSpec(id="think", type=NodeType.LLM,
                         config={"system_prompt": "answer", "model": "test-model"}),
                NodeSpec(id="end", type=NodeType.END),
            ],
            edges=[
                EdgeSpec(source="start", target="think"),
                EdgeSpec(source="think", target="end"),
            ],
        )
        graph = comps.adapter.build(spec)
        state = create_default_state(task_id=str(uuid.uuid4()))
        state["messages"] = [{"role": "user", "content": "hi"}]

        events = [e async for e in comps.adapter.astream(graph, state, state["task_id"])]
        assert events[-1]["event"] == "completed", events[-1]
        assert events[-1]["state"]["workflow_status"] == "completed"
        steps = [s["node"] for s in events[-1]["state"]["steps"]]
        assert steps == ["start", "think", "end"]

        async with p2_session_factory() as s:
            rows = (await s.execute(select(LLMCall))).scalars().all()
            assert len(rows) == 1
            assert rows[0].task_type == "workflow_node"
