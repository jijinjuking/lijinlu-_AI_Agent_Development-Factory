"""
验证 AI（verifier）模型配置测试

覆盖：
1. 模型配置 ↔ API Key 绑定：
   - POST /settings/api-keys → POST /settings/models（带 api_key_id）201，api_key_label 回填
   - GET /settings/models 列表带 api_key_label；PUT 更新 api_key_id 后 label 同步
   - 修复回归：SQLAlchemy Uuid 列与字符串比较（'str' object has no attribute 'hex'）
2. 凭证 / 定价解析（llm_service）：
   - model_configs.api_key_id（带连字符 UUID）→ api_keys.id（SQLite 32 位 hex）能命中
   - _calc_cost 优先使用 model_configs 的单价（新模型如 gpt-6 无需改代码）
3. 验证 AI 接入执行链：
   - build_agent_workflow_spec(verifier_model="gpt-6") → fix 节点 model=gpt-6，
     think/respond 仍是任务 Agent 的模型；fix 提示词为 verifier 角色默认提示词
   - 不传 verifier_model → fix 回退到任务 Agent 模型
   - TaskSubmitter 端到端：存在 role=verifier 的 Agent 时，fix 调用使用它绑定的模型
   - 显式 verifier_model 参数优先级最高
4. verifier 角色提示词存在，且 get_role_prompt('verifier') 不回退到 developer
"""
from __future__ import annotations

import sqlite3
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
from app.models.settings import ApiKey, ModelConfig
from app.models.task import Task
from app.runtime.execution_engine.workflow_schema import NodeType

CASES = [{"name": "basic", "code": "assert add(2, 3) == 5"}]
GOOD_CODE = "```python\ndef add(a, b):\n    return a + b\n```"
BAD_CODE = "```python\ndef add(a, b):\n    return a - b\n```"


# ═══════════════════════════════════════════
# 1. HTTP：模型配置绑定 API Key
# ═══════════════════════════════════════════


@pytest.mark.asyncio
async def test_model_binds_api_key_and_returns_label(client, db_session):
    r = await client.post("/settings/api-keys", json={
        "provider": "openai", "label": "GPT-6 Key", "key": "sk-gpt6-12345678",
    })
    assert r.status_code == 201, r.text
    key_id = r.json()["id"]

    r2 = await client.post("/settings/models", json={
        "name": "GPT-6", "model_id": "gpt-6", "provider": "openai",
        "api_base": "https://api.openai.com/v1", "api_key_id": key_id,
    })
    assert r2.status_code == 201, r2.text
    body = r2.json()
    assert body["api_key_id"] == key_id
    assert body["api_key_label"] == "GPT-6 Key"
    assert body["api_key_configured"] is True
    assert body["model_id"] == "gpt-6"

    # 列表也带 label（list_models 的 UUID 比较修复回归）
    r3 = await client.get("/settings/models")
    assert r3.status_code == 200, r3.text
    listed = {m["model_id"]: m for m in r3.json()}
    assert listed["gpt-6"]["api_key_label"] == "GPT-6 Key"

    # 更新：换 Key → label 同步；清空 → 未配置
    r4 = await client.post("/settings/api-keys", json={
        "provider": "openai", "label": "备用 Key", "key": "sk-backup-98765432",
    })
    backup_id = r4.json()["id"]
    r5 = await client.put(f"/settings/models/{body['id']}", json={"api_key_id": backup_id})
    assert r5.status_code == 200, r5.text
    assert r5.json()["api_key_label"] == "备用 Key"
    r6 = await client.put(f"/settings/models/{body['id']}", json={"api_key_id": None})
    assert r6.status_code == 200, r6.text
    assert r6.json()["api_key_id"] is None
    assert r6.json()["api_key_label"] == ""


# ═══════════════════════════════════════════
# 2. 凭证 / 定价解析（同步 sqlite 连接）
# ═══════════════════════════════════════════


@pytest.fixture
def cred_db(tmp_path, monkeypatch):
    """独立临时 SQLite：model_configs / api_keys 的最小表 + 预置数据。"""
    from app.config import settings

    db_file = tmp_path / "cred.db"
    conn = sqlite3.connect(db_file)
    conn.execute(
        "CREATE TABLE model_configs (id TEXT, name TEXT, model_id TEXT, provider TEXT, "
        "api_base TEXT, api_key_id TEXT, enabled INT, "
        "cost_input_per_1k REAL, cost_output_per_1k REAL)"
    )
    conn.execute("CREATE TABLE api_keys (id TEXT, encrypted_key TEXT, enabled INT, label TEXT)")
    # api_keys.id 用 SQLite 32 位 hex（与 SQLAlchemy Uuid 落库形态一致）
    conn.execute(
        "INSERT INTO api_keys VALUES ('f6b263b5ca0d449bbdd98c4379e5a0de', 'sk-real-gpt6', 1, 'GPT-6 Key')"
    )
    # model_configs.api_key_id 用带连字符的规范 UUID 字符串（设置页写入的形态）
    conn.execute(
        "INSERT INTO model_configs VALUES ('m1', 'GPT-6', 'gpt-6', 'openai', "
        "'https://api.openai.com/v1', 'f6b263b5-ca0d-449b-bdd9-8c4379e5a0de', 1, 0.01, 0.03)"
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{db_file}")
    return db_file


def test_resolve_credentials_hits_hex_uuid_key(cred_db):
    from app.services.llm_service import _resolve_model_credentials

    api_key, api_base, provider = _resolve_model_credentials("gpt-6")
    assert api_key == "sk-real-gpt6"
    assert api_base == "https://api.openai.com/v1"
    assert provider == "openai"


def test_calc_cost_prefers_model_config_pricing(cred_db):
    from app.services.llm_service import _calc_cost

    # 1000 输入 + 500 输出 × (0.01 / 0.03) = 0.01 + 0.015 = 0.025
    assert _calc_cost("gpt-6", 1000, 500) == pytest.approx(0.025)


def test_resolve_credentials_falls_back_to_env_for_unknown_model(cred_db):
    from app.services.llm_service import _resolve_model_credentials

    _key, _base, provider = _resolve_model_credentials("definitely-not-configured")
    assert provider in ("openai", "anthropic", "ollama")


# ═══════════════════════════════════════════
# 3. 验证 AI 接入工作流
# ═══════════════════════════════════════════


class _Agent:
    def __init__(self, model: str = "deepseek-chat", system_prompt: str | None = None):
        self.name = "Dev"
        self.role = "developer"
        self.model = model
        self.system_prompt = system_prompt
        self.id = uuid.uuid4()


class _Task:
    def __init__(self):
        self.id = uuid.uuid4()
        self.name = "写 add"
        self.goal_description = "写一个 add 函数"
        self.state_json = {"metadata": {"acceptance_cases": CASES}}


class TestVerifierInWorkflow:
    @pytest.mark.asyncio
    async def test_fix_node_uses_verifier_model_and_prompt(self):
        from app.prompts import get_effective_prompt
        from app.services.agent_workflow import build_agent_workflow_spec

        spec = await build_agent_workflow_spec(
            _Agent(model="deepseek-chat"), _Task(),
            acceptance_cases=CASES, verifier_model="gpt-6",
        )
        nodes = {n.id: n for n in spec.nodes}
        assert nodes["fix"].config["model"] == "gpt-6"
        assert nodes["fix"].config["system_prompt"] == get_effective_prompt("verifier", None)
        # 主流程节点仍用任务 Agent 自己的模型
        assert nodes["think"].config["model"] == "deepseek-chat"
        assert nodes["respond"].config["model"] == "deepseek-chat"
        assert nodes["verify"].type == NodeType.VERIFICATION

    @pytest.mark.asyncio
    async def test_verifier_custom_prompt_overrides_role_default(self):
        from app.services.agent_workflow import build_agent_workflow_spec

        spec = await build_agent_workflow_spec(
            _Agent(), _Task(), acceptance_cases=CASES,
            verifier_model="gpt-6", verifier_prompt="只输出代码，不要解释。",
        )
        nodes = {n.id: n for n in spec.nodes}
        assert nodes["fix"].config["system_prompt"] == "只输出代码，不要解释。"

    @pytest.mark.asyncio
    async def test_fix_falls_back_to_agent_model_without_verifier(self):
        from app.services.agent_workflow import build_agent_workflow_spec

        spec = await build_agent_workflow_spec(
            _Agent(model="deepseek-chat"), _Task(), acceptance_cases=CASES,
        )
        nodes = {n.id: n for n in spec.nodes}
        assert nodes["fix"].config["model"] == "deepseek-chat"

    def test_verifier_role_prompt_is_registered(self):
        from app.prompts import ROLE_PROMPTS, get_effective_prompt, get_role_prompt

        assert "verifier" in ROLE_PROMPTS
        assert get_role_prompt("verifier")["system"] == ROLE_PROMPTS["verifier"]["system"]
        assert "验证工程师" in get_effective_prompt("verifier", None)
        # 自定义 system_prompt 覆盖角色默认
        assert get_effective_prompt("verifier", "自定义") == "自定义"


# ═══════════════════════════════════════════
# 4. 统一入口端到端：验证员 Agent 的模型真的被 fix 节点使用
# ═══════════════════════════════════════════


@pytest_asyncio.fixture
async def vf_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'verifier_model.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


class _ScriptedLLM:
    """按调用顺序返回脚本化内容，并记录每次调用的 model。"""

    def __init__(self, contents: list[str]):
        self.contents = list(contents)
        self.calls: list[dict] = []

    async def chat(self, **kwargs):
        self.calls.append(kwargs)
        idx = min(len(self.calls) - 1, len(self.contents) - 1)
        usage = {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16}
        return self.contents[idx], dict(usage), None, None


async def _no_ctx(self, *args, **kwargs):
    class _R:
        context = ""
    return _R()


async def _build_runtime(factory, monkeypatch, llm):
    from app.bootstrap import bootstrap_runtime
    from app.runtime.context_engine import context_engine
    from app.runtime.scheduler.scheduler import Scheduler
    from app.services.task_submitter import TaskSubmitter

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


async def _seed_task(factory, *, verifier_model: str | None = "gpt-6") -> tuple[str, str]:
    aid, tid = uuid.uuid4(), uuid.uuid4()
    async with factory() as db:
        db.add(Agent(id=aid, name=f"V-Dev-{aid.hex[:6]}", role="developer",
                     model="deepseek-chat", status="idle", is_active=True))
        if verifier_model:
            db.add(Agent(id=uuid.uuid4(), name=f"V-Verifier-{aid.hex[:6]}", role="verifier",
                         model=verifier_model, status="idle", is_active=True))
        db.add(Task(id=tid, name="verify task", title="verify task",
                    goal_description="写一个 add 函数", agent_id=aid,
                    status="pending", kanban_column="todo", priority="medium",
                    state_json={"metadata": {"acceptance_cases": CASES}}))
        await db.commit()
    return str(tid), str(aid)


class TestVerifierModelEndToEnd:
    @pytest.mark.asyncio
    async def test_fix_call_uses_verifier_agent_model(self, vf_factory, monkeypatch):
        llm = _ScriptedLLM([BAD_CODE, GOOD_CODE])
        sched, submitter = await _build_runtime(vf_factory, monkeypatch, llm)
        try:
            tid, aid = await _seed_task(vf_factory, verifier_model="gpt-6")
            r = await submitter.submit(tid, agent_id=aid, wait_timeout=30.0)
            assert r["status"] == "completed", r

            # 第 1 次生成（think/respond）用任务 Agent 模型；验收失败后 fix 用验证员模型
            models = [c.get("model") for c in llm.calls]
            assert "deepseek-chat" in models
            assert "gpt-6" in models
            # fix 是最后一次调用（BAD → fix 修成 GOOD → 验收通过）
            assert models[-1] == "gpt-6"

            async with vf_factory() as db:
                task = await db.get(Task, uuid.UUID(tid))
                meta = task.state_json["metadata"]
                assert meta["verification"]["passed"] is True
                assert meta["verifier_model"] == "gpt-6"
                assert meta.get("verifier_agent_name")
        finally:
            await sched.stop()

    @pytest.mark.asyncio
    async def test_explicit_verifier_model_overrides_agent(self, vf_factory, monkeypatch):
        llm = _ScriptedLLM([BAD_CODE, GOOD_CODE])
        sched, submitter = await _build_runtime(vf_factory, monkeypatch, llm)
        try:
            tid, aid = await _seed_task(vf_factory, verifier_model="gpt-6")
            r = await submitter.submit(
                tid, agent_id=aid, verifier_model="gpt-6-pro", wait_timeout=30.0,
            )
            assert r["status"] == "completed", r
            models = [c.get("model") for c in llm.calls]
            assert models[-1] == "gpt-6-pro"
            assert "gpt-6" not in models  # 验证员 Agent 的模型被显式参数覆盖
        finally:
            await sched.stop()

    @pytest.mark.asyncio
    async def test_without_verifier_agent_falls_back_to_task_agent_model(self, vf_factory, monkeypatch):
        llm = _ScriptedLLM([BAD_CODE, GOOD_CODE])
        sched, submitter = await _build_runtime(vf_factory, monkeypatch, llm)
        try:
            tid, aid = await _seed_task(vf_factory, verifier_model=None)
            r = await submitter.submit(tid, agent_id=aid, wait_timeout=30.0)
            assert r["status"] == "completed", r
            models = [c.get("model") for c in llm.calls]
            assert models[-1] == "deepseek-chat"
        finally:
            await sched.stop()


# ═══════════════════════════════════════════
# 5. HTTP：execute 透传 verifier_model
# ═══════════════════════════════════════════


@pytest.mark.asyncio
async def test_execute_task_forwards_verifier_model(client, sample_agent, monkeypatch):
    import app.api.tasks as tasks_mod

    seen: dict[str, Any] = {}

    class _FakeSubmitter:
        async def submit(self, task_id, **kwargs):
            seen.update(kwargs)
            return {"status": "started", "task_id": task_id, "via": "scheduler"}

    monkeypatch.setattr(tasks_mod, "_submitter", lambda: _FakeSubmitter())
    r = await client.post("/tasks", json={"name": "verifier 透传", "agent_id": sample_agent})
    tid = r.json()["id"]
    r2 = await client.post(f"/tasks/{tid}/execute", json={
        "acceptance_cases": CASES, "verifier_model": "gpt-6",
    })
    assert r2.status_code == 200
    assert seen["verifier_model"] == "gpt-6"
    assert seen["acceptance_cases"] == CASES
