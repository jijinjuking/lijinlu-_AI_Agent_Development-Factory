"""
Kanban API 测试
"""
from __future__ import annotations

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_create_task(client: AsyncClient, sample_agent: str):
    """创建任务"""
    r = await client.post("/tasks", json={
        "name": "Test Task",
        "goal_description": "Test description",
        "agent_id": sample_agent,
        "priority": "high",
    })
    assert r.status_code == 201
    data = r.json()
    assert data["title"] == "Test Task"
    assert data["kanban_column"] == "todo"
    assert data["priority"] == "high"
    assert "id" in data


@pytest.mark.asyncio
async def test_list_tasks(client: AsyncClient, sample_agent: str):
    """列出任务"""
    # Create 3 tasks
    for i in range(3):
        await client.post("/tasks", json={
            "name": f"Task {i}",
            "agent_id": sample_agent,
        })
    r = await client.get("/tasks")
    assert r.status_code == 200
    tasks = r.json()
    assert len(tasks) == 3


@pytest.mark.asyncio
async def test_kanban_board_empty(client: AsyncClient):
    """看板无数据时返回 5 空列"""
    r = await client.get("/tasks/kanban")
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data, list)
    assert len(data) == 5
    expected_types = {"todo", "in_progress", "review", "done", "failed"}
    actual_types = {col["type"] for col in data}
    assert actual_types == expected_types


@pytest.mark.asyncio
async def test_kanban_board_with_tasks(client: AsyncClient, sample_agent: str):
    """看板有任务时正确分配列"""
    await client.post("/tasks", json={"name": "Todo Task", "agent_id": sample_agent})
    r = await client.get("/tasks/kanban")
    assert r.status_code == 200
    data = r.json()
    todo_col = next(c for c in data if c["type"] == "todo")
    assert len(todo_col["tasks"]) == 1


@pytest.mark.asyncio
async def test_update_task(client: AsyncClient, sample_agent: str):
    """更新任务状态"""
    r = await client.post("/tasks", json={"name": "Update Test", "agent_id": sample_agent})
    tid = r.json()["id"]

    r = await client.put(f"/tasks/{tid}", json={"kanban_column": "in_progress"})
    assert r.status_code == 200
    assert r.json()["kanban_column"] == "in_progress"


@pytest.mark.asyncio
async def test_delete_task(client: AsyncClient, sample_agent: str):
    """删除任务"""
    r = await client.post("/tasks", json={"name": "Delete Me", "agent_id": sample_agent})
    tid = r.json()["id"]

    r = await client.delete(f"/tasks/{tid}")
    assert r.status_code == 200
    assert r.json()["status"] == "deleted"

    r = await client.get(f"/tasks/{tid}")
    assert r.status_code == 404


# ═══════════════════════════════════════════
# 发布任务契约（TasksPage 表单字段 ↔ 后端 schema 对齐回归）
# ═══════════════════════════════════════════


@pytest.mark.asyncio
async def test_create_task_priority_string_and_goal_description(client: AsyncClient, sample_agent: str):
    """优先级字符串合法值全部接受，并同步调度权重；目标描述原样落库；
    非法优先级（如前端曾传的数字 5）被 422 拒绝。"""
    for pri, level in (("critical", 1), ("high", 3), ("medium", 5), ("low", 7)):
        r = await client.post("/tasks", json={
            "name": f"发布-{pri}",
            "goal_description": f"目标描述-{pri}",
            "agent_id": sample_agent,
            "priority": pri,
        })
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["priority"] == pri
        assert body["priorityLevel"] == level
        assert body["goal_description"] == f"目标描述-{pri}"
        assert body["title"] == f"发布-{pri}"
        assert body["agentName"]  # 创建时回填 Agent 名称（列表页直接展示）

    r_bad = await client.post("/tasks", json={
        "name": "非法优先级", "agent_id": sample_agent, "priority": 5,
    })
    assert r_bad.status_code == 422


@pytest.mark.asyncio
async def test_update_task_priority_title_and_agent_name(client: AsyncClient, sample_agent: str):
    """更新：优先级校验 + 调度权重同步；名称变更同步标题；agent_name 可写入（看板改派 Agent）。"""
    r = await client.post("/tasks", json={
        "name": "旧名称", "agent_id": sample_agent, "priority": "medium",
    })
    tid = r.json()["id"]

    r2 = await client.put(f"/tasks/{tid}", json={"priority": "critical"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["priority"] == "critical"
    assert r2.json()["priorityLevel"] == 1

    r3 = await client.put(f"/tasks/{tid}", json={"name": "新名称"})
    assert r3.status_code == 200, r3.text
    assert r3.json()["name"] == "新名称"
    assert r3.json()["title"] == "新名称"

    r4 = await client.put(f"/tasks/{tid}", json={"agent_name": "Dev-01"})
    assert r4.status_code == 200, r4.text
    assert r4.json()["agentName"] == "Dev-01"

    r5 = await client.put(f"/tasks/{tid}", json={"priority": 5})
    assert r5.status_code == 422
    r6 = await client.put(f"/tasks/{tid}", json={"priority": "urgent"})
    assert r6.status_code == 422
