"""
Node Executor — 统一节点执行器

LangGraph 图中每个节点的执行逻辑。支持四种节点类型：
- llm: 调用 LLM 服务，将结果写入 state
- tool: 委托给 ToolRuntime 执行工具
- condition: 执行条件表达式，决定路由
- human_approval: 设置中断标记

关键语义（P1）：
- 节点只返回 **delta（增量更新）**，不修改传入的 state，也不返回完整 state。
  LangGraph 按 WorkflowState 的逐字段 reducer 合并，避免 messages 重复叠加 / 并行覆盖。
- 真实异常（LLM 调用异常、工具执行器抛异常）不再被吞掉，统一包装为
  NodeExecutionError 向上抛出，由 Adapter 落 failed 状态、发事件并继续传播。
- 工具执行结果 FAILED（ToolExecutor 正常返回的业务失败）记为 error_count +1，
  并在 step 中标记 outcome=error，但不抛异常（保留既有可观测语义）。
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from langgraph.types import StreamWriter

from app.core.event_bus import Event, event_bus
from app.core.event_types import EventType
from app.runtime.execution_engine.exceptions import NodeExecutionError
from app.runtime.execution_engine.workflow_schema import (
    NodeSpec,
    NodeType,
    WorkflowState,
)
from app.runtime.tool_runtime.executor import ToolExecutor, get_executor
from app.runtime.tool_runtime.models import (
    ExecutionContext,
    ExecutionStatus,
    PermissionLevel,
)

logger = logging.getLogger("ai_runtime_os.node_executor")


class NodeExecutor:
    """
    统一节点执行器。

    用法：
        executor = NodeExecutor(tool_executor, llm_callable)
        delta = await executor.execute_node(node_spec, state)
        # delta 仅包含本节点产生的字段增量，需由 LangGraph reducer 合并
    """

    def __init__(
        self,
        tool_executor: Optional[ToolExecutor] = None,
        llm_callable: Optional[
            Callable[[str, list[dict], dict[str, Any]], Any]
        ] = None,
    ):
        """
        Args:
            tool_executor: ToolRuntime 执行器实例
            llm_callable: LLM 调用函数签名 (system_prompt, messages, config) -> response
        """
        self.tool_executor = tool_executor or get_executor()
        self.llm_callable = llm_callable

    # ── 主分发 ──

    async def execute_node(
        self,
        node: NodeSpec,
        state: WorkflowState,
        writer: Optional[StreamWriter] = None,
    ):
        """
        根据节点类型分发到具体执行器。

        Args:
            node: 节点定义
            state: 当前 WorkflowState（只读，不会修改）
            writer: 可选的 StreamWriter，用于推送自定义流式数据
                   当 LangGraph 以 stream_mode="custom" 执行时注入

        返回值:
        - dict: 本节点的状态增量（delta），由 LangGraph reducer 合并
        - Command: 动态路由/更新（当节点 config 中 dynamic_routing=true 时）

        Command 的用法:
        - Command(goto="node_id"): 动态跳转到指定节点
        - Command(goto="node_id", update={"key": "val"}): 跳转同时更新状态
        - Command(update={"key": "val"}): 只更新状态
        """
        task_id = state.get("task_id", "")
        logger.debug("Executing node: type=%s id=%s task=%s", node.type, node.id, task_id)

        # 发布 NODE_ENTERED 事件
        await event_bus.publish(Event(
            type=EventType.WORKFLOW_NODE_ENTERED,
            task_id=task_id,
            payload={"node_id": node.id, "node_type": node.type.value, "node_label": node.label},
            produced_by="node_executor",
        ))

        handler_map = {
            NodeType.LLM: self._execute_llm,
            NodeType.TOOL: self._execute_tool,
            NodeType.CONDITION: self._execute_condition,
            NodeType.HUMAN_APPROVAL: self._execute_human_approval,
            NodeType.START: self._execute_noop,
            NodeType.END: self._execute_noop,
        }
        handler = handler_map.get(node.type)

        delta: dict[str, Any] = {"current_node": node.id}
        outcome = "success"
        detail = ""

        if handler is None:
            logger.warning("Unknown node type: %s, skipping", node.type)
            delta["steps"] = [{
                "node": node.id,
                "type": str(node.type),
                "outcome": "skipped",
                "detail": "unknown node type",
            }]
        else:
            try:
                result = await handler(node, state, writer=writer)
                if isinstance(result, dict):
                    # 内部标记，不进入 state
                    outcome = result.pop("_step_outcome", "success")
                    detail = result.pop("_step_detail", "")
                    delta.update(result)
            except NodeExecutionError:
                raise
            except Exception as e:
                logger.exception("Node execution failed: id=%s type=%s", node.id, node.type)
                await event_bus.publish(Event(
                    type=EventType.WORKFLOW_NODE_EXITED,
                    task_id=task_id,
                    payload={
                        "node_id": node.id,
                        "node_type": node.type.value,
                        "error_count": state.get("error_count", 0) + 1,
                        "error": str(e),
                    },
                    produced_by="node_executor",
                ))
                raise NodeExecutionError(node.id, node.type.value, e) from e

            delta["steps"] = [{
                "node": node.id,
                "type": node.type.value,
                "outcome": outcome,
                "detail": detail,
            }]

        # 步骤历史写入 delta（reducer 追加）
        delta["steps"] = list(delta.get("steps", []))

        # 发布 NODE_EXITED 事件
        error_count = state.get("error_count", 0) + int(delta.get("error_count", 0) or 0)
        await event_bus.publish(Event(
            type=EventType.WORKFLOW_NODE_EXITED,
            task_id=task_id,
            payload={
                "node_id": node.id,
                "node_type": node.type.value,
                "error_count": error_count,
                "outcome": outcome,
            },
            produced_by="node_executor",
        ))

        # 动态路由支持：检查节点 config 是否需要返回 Command
        dynamic_goto = node.config.get("goto")
        dynamic_update = node.config.get("update")
        if dynamic_goto or dynamic_update:
            from langgraph.types import Command
            cmd_kwargs: dict[str, Any] = {}
            if dynamic_goto:
                cmd_kwargs["goto"] = dynamic_goto
            if dynamic_update:
                cmd_kwargs["update"] = dynamic_update
            logger.info("Node '%s' returning Command: %s", node.id, cmd_kwargs)
            return Command(**cmd_kwargs)

        return delta

    # ── LLM 节点 ──

    async def _execute_llm(
        self,
        node: NodeSpec,
        state: WorkflowState,
        writer: Optional[StreamWriter] = None,
    ) -> dict[str, Any]:
        """执行 LLM 调用节点，返回 delta"""
        config = node.config
        system_prompt = config.get("system_prompt", "")

        if writer:
            writer({"type": "progress", "step": "calling_llm", "node_id": node.id, "node_label": node.label})

        if self.llm_callable is None:
            # 无 LLM callable 时的 fallback：写入模拟响应
            logger.info("LLM node '%s' executed (mock mode)", node.id)
            return {
                "messages": [{
                    "role": "assistant",
                    "content": f"[LLM node '{node.id}' executed with prompt: {system_prompt[:100]}]",
                }],
            }

        try:
            response = await self.llm_callable(
                system_prompt,
                list(state.get("messages", [])),
                config,
            )
        except Exception as e:
            # 真实异常向上传播（由 Adapter 统一失败处理），不再吞入 state
            logger.exception("LLM call failed in node '%s'", node.id)
            raise NodeExecutionError(node.id, NodeType.LLM.value, e) from e

        content = response.get("content", "") if isinstance(response, dict) else str(response)
        delta: dict[str, Any] = {
            "messages": [{
                "role": "assistant",
                "content": content,
            }],
            "llm_call_count": 1,
        }
        if isinstance(response, dict):
            delta["total_tokens"] = int(response.get("tokens", 0) or 0)
            delta["total_cost"] = float(response.get("cost", 0.0) or 0.0)

        if writer:
            writer({
                "type": "progress",
                "step": "llm_done",
                "node_id": node.id,
                "llm_call_count": state.get("llm_call_count", 0) + 1,
            })
        logger.info("LLM node '%s' completed (total calls: %d)",
                    node.id, state.get("llm_call_count", 0) + 1)
        return delta

    # ── Tool 节点 ──

    async def _execute_tool(
        self,
        node: NodeSpec,
        state: WorkflowState,
        writer: Optional[StreamWriter] = None,
    ) -> dict[str, Any]:
        """执行工具调用节点，返回 delta（工具统一经 ToolExecutor 安全链路）"""
        config = node.config
        tool_name = config.get("tool_name", "")
        args_template = config.get("args_template", {})

        if writer:
            writer({
                "type": "progress",
                "step": "calling_tool",
                "node_id": node.id,
                "tool_name": tool_name,
            })

        resolved_args = self._resolve_args_template(args_template, state)

        context = ExecutionContext(
            task_id=state.get("task_id"),
            permission_level=PermissionLevel.NORMAL,
            metadata={"node_id": node.id, "node_label": node.label},
        )

        # 工具执行器抛出的真实异常（非业务 FAILED 结果）向上传播
        result = await self.tool_executor.execute(tool_name, resolved_args, context)

        delta: dict[str, Any] = {}
        outcome = "success"
        detail = ""
        if result.status == ExecutionStatus.COMPLETED:
            output_msg = result.output
        else:
            output_msg = f"Error: {result.error}"
            delta["error_count"] = 1
            outcome = "error"
            detail = result.error or ""

        delta["messages"] = [{
            "role": "tool",
            "content": output_msg or "",
            "tool_call_id": f"tc_{state.get('task_id', 'unknown')}_{node.id}",
            "name": tool_name,
            "tool_name": tool_name,
            "status": result.status.value,
            "duration_ms": result.duration_ms,
        }]

        if result.metadata and "artifact_id" in result.metadata:
            delta["artifact_refs"] = [result.metadata["artifact_id"]]

        delta["_step_outcome"] = outcome
        delta["_step_detail"] = detail

        if writer:
            writer({
                "type": "progress",
                "step": "tool_done",
                "node_id": node.id,
                "tool_name": tool_name,
                "status": result.status.value,
                "duration_ms": result.duration_ms,
            })

        logger.info(
            "Tool node '%s' executed: tool=%s status=%s",
            node.id, tool_name, result.status.value,
        )
        return delta

    # ── Condition 节点 ──

    async def _execute_condition(
        self,
        node: NodeSpec,
        state: WorkflowState,
        writer: Optional[StreamWriter] = None,
    ) -> dict[str, Any]:
        """
        执行条件节点。
        条件节点的路由逻辑在 graph 构建时通过 conditional_edges 实现，
        这里只记录条件评估日志，不修改路由。
        """
        expression = node.config.get("expression", "True")
        try:
            result = self._evaluate_expression(expression, state)
            logger.debug("Condition node '%s' evaluated: %s → %s", node.id, expression, result)
        except Exception as e:
            logger.warning("Condition evaluation failed: node=%s expr=%s error=%s", node.id, expression, e)
            result = False

        # metadata 为深合并 reducer，仅返回新增子键
        return {"metadata": {"condition_results": {node.id: result}}}

    # ── Human Approval 节点 ──

    async def _execute_human_approval(
        self,
        node: NodeSpec,
        state: WorkflowState,
        writer: Optional[StreamWriter] = None,
    ) -> dict[str, Any]:
        """
        设置人工审批中断标记。
        实际中断由 LangGraph interrupt() 在 graph 层面处理，
        这里只输出审批标记 delta。
        """
        logger.info("Human approval requested at node '%s'", node.id)
        return {
            "approval_needed": True,
            "workflow_status": "waiting_approval",
            "metadata": {
                "approval_node": node.id,
                "approval_message": node.config.get("message", "请确认是否继续执行"),
            },
        }

    # ── No-op 节点 ──

    async def _execute_noop(
        self,
        node: NodeSpec,
        state: WorkflowState,
        writer: Optional[StreamWriter] = None,
    ) -> dict[str, Any]:
        """Start/End 节点：只更新 current_node，其余由 execute_node 记录 step"""
        logger.debug("Noop node '%s' type=%s", node.id, node.type)
        return {}

    # ── 辅助方法 ──

    def _resolve_args_template(
        self,
        template: dict[str, Any],
        state: WorkflowState,
    ) -> dict[str, Any]:
        """
        解析参数模板中的占位符。
        支持简单模式：{{ state.field }} → 替换为 state 中的值
        """
        resolved = {}
        for key, value in template.items():
            if isinstance(value, str) and value.startswith("{{") and value.endswith("}}"):
                state_path = value[2:-2].strip()
                if state_path.startswith("state."):
                    field = state_path[6:]
                    resolved[key] = state.get(field, value)
                else:
                    resolved[key] = value
            elif isinstance(value, dict):
                resolved[key] = self._resolve_args_template(value, state)
            else:
                resolved[key] = value
        return resolved

    def _evaluate_expression(
        self,
        expression: str,
        state: WorkflowState,
    ) -> bool:
        """
        安全评估条件表达式。

        支持的表达式语法：
        - state.workflow_status == 'completed'
        - state.error_count > 0
        - state.metadata.condition_results.some_node == True
        - len(state.messages) > 3
        """
        safe_builtins = {"True": True, "False": False, "len": len, "int": int, "str": str, "float": float}

        class StateProxy:
            def __init__(self, data: dict):
                self._data = data

            def __getattr__(self, name: str) -> Any:
                if name == "_data":
                    return object.__getattribute__(self, "_data")
                val = self._data.get(name)
                if val is None:
                    return val
                if isinstance(val, dict):
                    return StateProxy(val)
                return val

            def get(self, key: str, default: Any = None) -> Any:
                return self._data.get(key, default)

        namespace = {"state": StateProxy(dict(state)), **safe_builtins}

        try:
            result = eval(expression, {"__builtins__": {}}, namespace)
            return bool(result)
        except Exception:
            return False


# ═══════════════════════════════════════════
# 全局默认实例
# ═══════════════════════════════════════════

default_node_executor = NodeExecutor()
