"""
运行时运维 API 测试（/runtime/sandbox/*、/runtime/loop-detector/*、/runtime/policy/*）

覆盖：
1. Sandbox：创建/列表/统计/销毁/全部销毁 → 都走共享 SandboxManager，数据真实存在
2. Loop Detector：
   - 共享检测器 check 后 /loop-detector/status、/{task_id} 返回真实迭代计数
   - 超过单任务 max_iterations → is_looping=True 且 loop_type=total
   - PUT max-iterations 生效；POST reset 清零
   - NodeExecutor 在每个节点执行前调用共享检测器；检测到循环抛 NodeExecutionError
3. Policy Engine：
   - LLMRunner 调用后 budget.daily_used / cost.daily_spent / audit 日志 / stats 均为真实数据
   - /policy/audit 返回字段对齐前端（log_id/timestamp/task_id/action/resource/decision/reason）
   - /policy/config GET/PUT 写回共享引擎并立即生效
   - /policy/rules CRUD 真实生效（创建→列表→更新→删除）
"""
from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.runtime.ops_state import (
    get_shared_loop_detector,
    get_shared_policy_engine,
    get_shared_sandbox_manager,
    reset_ops_state,
)


@pytest.fixture(autouse=True)
def _clean_ops_state():
    reset_ops_state()
    yield
    reset_ops_state()


# ═══════════════════════════════════════════
# 1. Sandbox
# ═══════════════════════════════════════════


@pytest.mark.asyncio
async def test_sandbox_create_list_stats_destroy(client: AsyncClient):
    r = await client.post("/runtime/sandbox/create", json={"sandbox_type": "python"})
    assert r.status_code == 200, r.text
    created = r.json()
    sid = created["sandbox_id"]
    assert created["sandbox_type"] == "python"

    # 列表/统计读共享管理器：能看到刚创建的沙箱
    r2 = await client.get("/runtime/sandbox/list")
    assert r2.status_code == 200
    body = r2.json()
    assert [s["sandbox_id"] for s in body["sandboxes"]] == [sid]
    assert body["stats"]["active"] == 1

    r3 = await client.get("/runtime/sandbox/stats")
    assert r3.json()["active"] == 1
    assert r3.json()["total_created"] == 1

    # 另一处拿到的共享管理器是同一个实例
    assert get_shared_sandbox_manager().active_count() == 1

    # 销毁
    r4 = await client.delete(f"/runtime/sandbox/{sid}")
    assert r4.status_code == 200
    assert (await client.get("/runtime/sandbox/list")).json()["count"] == 0
    assert r4.json()["status"] == "destroyed"

    # 重复销毁 → 404
    r5 = await client.delete(f"/runtime/sandbox/{sid}")
    assert r5.status_code == 404

    # 全部销毁
    await client.post("/runtime/sandbox/create", json={"sandbox_type": "python"})
    await client.post("/runtime/sandbox/create", json={"sandbox_type": "python"})
    assert get_shared_sandbox_manager().active_count() == 2
    r6 = await client.post("/runtime/sandbox/destroy-all")
    assert r6.status_code == 200
    assert get_shared_sandbox_manager().active_count() == 0


@pytest.mark.asyncio
async def test_sandbox_invalid_type_rejected(client: AsyncClient):
    r = await client.post("/runtime/sandbox/create", json={"sandbox_type": "no-such"})
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_verify_python_uses_shared_sandbox_manager():
    """验收节点默认走共享 SandboxManager：执行后运维页能看到 verify:<task_id> 沙箱。"""
    from app.runtime.execution_engine.verification import verify_python

    report = await verify_python(
        "def add(a, b):\n    return a + b\n",
        [{"name": "basic", "code": "assert add(2, 3) == 5"}],
        task_id="task-verify-ops",
    )
    assert report.passed is True
    infos = get_shared_sandbox_manager().list_sandboxes()
    assert any(info.task_id == "verify:task-verify-ops" for info in infos)


# ═══════════════════════════════════════════
# 2. Loop Detector
# ═══════════════════════════════════════════


@pytest.mark.asyncio
async def test_loop_detector_status_and_reset(client: AsyncClient):
    det = get_shared_loop_detector()
    await det.check("task-loop-a", "think")
    await det.check("task-loop-a", "respond")
    await det.check("task-loop-b", "think")

    r = await client.get("/runtime/loop-detector/status")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2
    by_id = {s["task_id"]: s for s in body["statuses"]}
    assert by_id["task-loop-a"]["iteration_count"] == 2
    assert by_id["task-loop-a"]["is_looping"] is False

    r2 = await client.get("/runtime/loop-detector/task-loop-a")
    assert r2.json()["iteration_count"] == 2
    assert r2.json()["max_iterations"] == det.config.max_total_iterations

    # 重置单个任务
    r3 = await client.post("/runtime/loop-detector/task-loop-a/reset")
    assert r3.status_code == 200
    r4 = await client.get("/runtime/loop-detector/status")
    assert r4.json()["count"] == 1
    assert r4.json()["statuses"][0]["task_id"] == "task-loop-b"


@pytest.mark.asyncio
async def test_loop_detector_max_iterations_and_loop_detected(client: AsyncClient):
    r = await client.put("/runtime/loop-detector/task-loop-c/max-iterations", json={"max_iterations": 2})
    assert r.status_code == 200
    assert r.json()["max_iterations"] == 2

    det = get_shared_loop_detector()
    d1 = await det.check("task-loop-c", "think")
    d2 = await det.check("task-loop-c", "think")
    d3 = await det.check("task-loop-c", "think")
    assert (d1.is_loop, d2.is_loop, d3.is_loop) == (False, False, True)

    r2 = await client.get("/runtime/loop-detector/task-loop-c")
    status = r2.json()
    assert status["is_looping"] is True
    assert status["iteration_count"] == 3
    assert status["max_iterations"] == 2
    assert status["loop_type"] == "total"

    # 非法参数
    r3 = await client.put("/runtime/loop-detector/x/max-iterations", json={"max_iterations": 0})
    assert r3.status_code == 400


@pytest.mark.asyncio
async def test_node_executor_raises_on_loop_detected():
    """NodeExecutor 每节点前检查共享检测器，超过上限抛 NodeExecutionError。"""
    from app.runtime.execution_engine.exceptions import NodeExecutionError
    from app.runtime.execution_engine.node_executor import NodeExecutor
    from app.runtime.execution_engine.workflow_schema import NodeSpec, NodeType

    det = get_shared_loop_detector()
    det.set_task_max_iterations("task-node-loop", 1)
    executor = NodeExecutor()
    node = NodeSpec(id="noop", type=NodeType.START, config={})
    state = {"task_id": "task-node-loop"}

    await executor.execute_node(node, state)  # 第 1 次：记录访问，未超限
    with pytest.raises(NodeExecutionError) as exc:
        await executor.execute_node(node, state)  # 第 2 次：超过 max_iterations=1
    assert "loop detected" in str(exc.value)

    assert det.get_task_stats("task-node-loop").loop_detected is True


# ═══════════════════════════════════════════
# 3. Policy Engine
# ═══════════════════════════════════════════


class _FakeLLMService:
    def __init__(self):
        self.calls = []

    async def chat(self, **kwargs):
        self.calls.append(kwargs)
        usage = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
        return "hello", usage, None, None


@pytest.mark.asyncio
async def test_llm_runner_records_real_policy_usage(client: AsyncClient):
    from app.runtime.execution_engine.llm_runner import LLMRunner

    svc = _FakeLLMService()
    runner = LLMRunner(llm_service=svc, default_model="deepseek-chat")
    out = await runner("system", [{"role": "user", "content": "hi"}], {"task_id": "task-policy-1", "model": "deepseek-chat"})
    assert out["tokens"] == 150
    assert out["model"] == "deepseek-chat"

    # 共享 PolicyEngine 记录了 TokenUsage / CostRecord / AuditEntry
    engine = get_shared_policy_engine()
    assert engine.token_budget.daily_used() == 150
    assert engine.token_budget.task_used("task-policy-1") == 150
    assert engine.cost_control.daily_cost() > 0
    assert engine.audit.count >= 1

    # HTTP 运维接口看到同一份数据
    budget = (await client.get("/runtime/policy/budget")).json()
    assert budget["daily_used"] == 150
    assert budget["daily_limit"] == engine.token_budget.config.daily_limit

    cost = (await client.get("/runtime/policy/cost")).json()
    assert cost["daily_spent"] == pytest.approx(engine.cost_control.daily_cost())

    stats = (await client.get("/runtime/policy/stats")).json()
    assert stats["token"]["daily_used"] == 150
    assert stats["audit"]["total_entries"] >= 1

    audit = (await client.get("/runtime/policy/audit?task_id=task-policy-1")).json()
    assert audit["count"] >= 1
    log = audit["logs"][0]
    # 前端 AuditLogEntry 字段对齐
    for key in ("log_id", "timestamp", "task_id", "action", "resource", "decision", "reason"):
        assert key in log
    assert log["task_id"] == "task-policy-1"
    assert log["action"] == "tool_executed"
    assert log["decision"] == "allow"
    assert log["resource"] == "deepseek-chat"


@pytest.mark.asyncio
async def test_policy_config_update_takes_effect(client: AsyncClient):
    r = await client.put("/runtime/policy/config", json={
        "token_daily_limit": 5000,
        "cost_daily_budget_usd": 3.5,
        "auto_pause_on_budget_exceeded": False,
    })
    assert r.status_code == 200, r.text
    cfg = r.json()["config"]
    assert cfg["token_daily_limit"] == 5000
    assert cfg["cost_daily_budget_usd"] == 3.5
    assert cfg["auto_pause_on_budget_exceeded"] is False

    engine = get_shared_policy_engine()
    assert engine.token_budget.config.daily_limit == 5000
    assert engine.cost_control.config.daily_budget_usd == 3.5
    assert engine.token_budget.config.auto_pause is False
    assert engine.cost_control.config.auto_pause is False

    got = (await client.get("/runtime/policy/config")).json()
    assert got["token_daily_limit"] == 5000

    bad = await client.put("/runtime/policy/config", json={"token_daily_limit": "abc"})
    assert bad.status_code == 400


@pytest.mark.asyncio
async def test_policy_rules_crud(client: AsyncClient):
    r = await client.post("/runtime/policy/rules", json={
        "name": "deny-sandbox-delete", "description": "禁止删除沙箱",
        "resource": "sandbox", "action": "delete", "effect": "DENY", "priority": 90, "enabled": True,
    })
    assert r.status_code == 200, r.text
    rule = r.json()
    rule_id = rule["rule_id"]
    assert rule["effect"] == "deny"
    assert rule["priority"] == 90

    listed = (await client.get("/runtime/policy/rules")).json()
    assert listed["count"] == 1
    assert listed["rules"][0]["rule_id"] == rule_id

    upd = await client.put(f"/runtime/policy/rules/{rule_id}", json={"enabled": False, "priority": 10})
    assert upd.status_code == 200
    assert upd.json()["enabled"] is False
    assert upd.json()["priority"] == 10

    deleted = await client.delete(f"/runtime/policy/rules/{rule_id}")
    assert deleted.status_code == 200
    assert (await client.get("/runtime/policy/rules")).json()["count"] == 0
    assert (await client.delete(f"/runtime/policy/rules/{rule_id}")).status_code == 404
    assert (await client.put("/runtime/policy/rules/nope", json={"enabled": True})).status_code == 404
