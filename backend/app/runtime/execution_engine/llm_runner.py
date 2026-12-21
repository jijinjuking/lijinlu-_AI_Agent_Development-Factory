"""
LLM Runner — 工作流节点真实 LLM 调用适配器（P2）

职责：
- 把 NodeExecutor 的 `llm_callable(system_prompt, messages, config)` 契约
  适配到现有 `LLMService.chat(...)`（OpenAI / Anthropic / Ollama / Mock）
- 每次调用写一条 `llm_calls` 记录（`task_type=workflow_node`，含 token / latency）
- 支持 tool calling：把 `config["tools"]`（OpenAI function calling schema）
  透传给 LLM，返回 `tool_calls` 给 NodeExecutor 写入 state.messages
- 无真实 LLM 时不做 mock 兜底（由调用方决定是否报错）

用法：
    runner = LLMRunner(session_factory=async_session_factory)
    executor = NodeExecutor(tool_executor=..., llm_callable=runner)
    delta = await executor.execute_node(node_spec, state)
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from app.config import settings

logger = logging.getLogger("ai_runtime_os.llm_runner")


class LLMRunner:
    """
    工作流节点的真实 LLM 调用器。

    `__call__(system_prompt, messages, config)` 的返回值统一为：
        {
            "content": str,
            "usage": {"prompt_tokens": int, "completion_tokens": int, "total_tokens": int},
            "tokens": int,
            "cost": float,
            "tool_calls": list[dict] | None,
            "model": str,
        }
    tool_calls 为扁平格式：[{"id": str, "name": str, "arguments": str|dict}]
    """

    def __init__(
        self,
        llm_service: Any = None,
        session_factory: Optional[Callable[[], Any]] = None,
        default_model: Optional[str] = None,
        agent_name: str = "workflow_node",
    ):
        """
        Args:
            llm_service: LLMService 实例（None 时延迟导入全局单例）
            session_factory: 返回 AsyncSession 上下文管理器的工厂（如 async_sessionmaker）
            default_model: config 未指定 model 时使用的默认模型
            agent_name: 写入 LLMCall.agent_name / produced_by 的标识
        """
        self.llm_service = llm_service
        self.session_factory = session_factory
        self.default_model = default_model or settings.default_llm_model
        self.agent_name = agent_name

    def _get_service(self):
        if self.llm_service is None:
            from app.services.llm_service import llm_service as _global
            self.llm_service = _global
        return self.llm_service

    @staticmethod
    def _build_prompt_messages(
        system_prompt: str,
        history: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """system prompt + 历史消息（过滤掉无关字段，保留 tools 协议字段）"""
        payload: list[dict[str, Any]] = []
        if system_prompt:
            payload.append({"role": "system", "content": system_prompt})
        for m in history or []:
            if not isinstance(m, dict):
                continue
            role = m.get("role", "user")
            item: dict[str, Any] = {"role": role, "content": m.get("content", "")}
            if m.get("tool_calls"):
                item["tool_calls"] = m["tool_calls"]
            if m.get("tool_call_id"):
                item["tool_call_id"] = m["tool_call_id"]
            if m.get("name"):
                item["name"] = m["name"]
            payload.append(item)
        return payload

    async def __call__(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        config: dict[str, Any],
    ) -> dict[str, Any]:
        """调用真实 LLM（带 tool calling 透传），并落 llm_calls 记录。"""
        config = config or {}
        model = config.get("model") or self.default_model
        if not model:
            raise RuntimeError("LLMRunner: no model configured (node config or settings)")

        tools = config.get("tools") or None
        temperature = float(config.get("temperature", 0.7))
        max_tokens = int(config.get("max_tokens", 4096))
        task_id = str(config.get("task_id") or "")
        agent_id = str(config.get("agent_id") or "")

        payload_messages = self._build_prompt_messages(system_prompt, messages)
        service = self._get_service()

        db = None
        if self.session_factory is not None:
            db = self.session_factory()
            if hasattr(db, "__aenter__"):
                async with db as session:
                    return await self._call(service, model, payload_messages,
                                            temperature, max_tokens, tools,
                                            session, task_id, agent_id)
            raise TypeError("session_factory must return an async context manager")

        return await self._call(service, model, payload_messages,
                                temperature, max_tokens, tools,
                                None, task_id, agent_id)

    async def _call(
        self,
        service: Any,
        model: str,
        payload_messages: list[dict[str, Any]],
        temperature: float,
        max_tokens: int,
        tools: Optional[list[dict]],
        db: Any,
        task_id: str,
        agent_id: str,
    ) -> dict[str, Any]:
        content, usage, _stream, tool_calls = await service.chat(
            model=model,
            messages=payload_messages,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=False,
            db=db,
            task_id=task_id,
            agent_id=agent_id,
            agent_name=self.agent_name,
            task_type="workflow_node",
            tools=tools if tools else None,
        )
        if db is not None:
            # _record_call 只 flush，事务由 runner 自行提交
            try:
                await db.commit()
            except Exception:
                logger.warning("LLMRunner: commit llm_calls failed", exc_info=True)

        usage = usage or {}
        tokens = int(usage.get("total_tokens", 0) or 0)
        # 成本由 LLMService 内部计算并写入 LLMCall；这里按 pricing 重算仅用于 state 统计
        from app.services.llm_service import _calc_cost
        prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
        completion_tokens = int(usage.get("completion_tokens", 0) or 0)
        cost = _calc_cost(model, prompt_tokens, completion_tokens)

        # 记录到共享 PolicyEngine（TokenBudget / CostControl / 审计日志）：
        # /runtime/policy/* 运维页读的就是这份实时数据
        self._record_policy_usage(task_id, model, prompt_tokens, completion_tokens, cost)

        return {
            "content": content or "",
            "usage": usage,
            "tokens": tokens,
            "cost": cost,
            "tool_calls": tool_calls,
            "model": model,
        }

    @staticmethod
    def _record_policy_usage(
        task_id: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost: float,
    ) -> None:
        """把一次 LLM 调用的 token / 成本记入共享策略引擎（失败不影响主流程）"""
        try:
            from app.runtime.ops_state import get_shared_policy_engine
            from app.runtime.policy_engine.models import CostRecord, TokenUsage

            engine = get_shared_policy_engine()
            scope_id = task_id or "unknown"
            engine.record_token_usage(TokenUsage(
                task_id=scope_id,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                model=model,
            ))
            engine.record_cost(CostRecord(
                task_id=scope_id,
                model=model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=float(cost or 0.0),
            ))
        except Exception:
            logger.debug("LLMRunner: record policy usage failed", exc_info=True)
