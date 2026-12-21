"""
Node Executor — 统一节点执行器

LangGraph 图中每个节点的执行逻辑。支持节点类型：
- llm: 调用 LLM 服务（真实 llm_callable 或 LLMRunner），结果写入 state
- tool: 委托给 ToolRuntime 执行工具（静态 tool_name 或动态 tool_calls 模式）
- condition: 执行条件表达式，决定路由
- human_approval: 设置中断标记（实际 interrupt 由 adapter 完成）
- evaluation: 自评估节点（SelfEvaluator → evaluation_records）
- start / end: no-op

关键语义（P1）：
- 节点只返回 **delta（增量更新）**，不修改传入的 state，也不返回完整 state。
  LangGraph 按 WorkflowState 的逐字段 reducer 合并，避免 messages 重复叠加 / 并行覆盖。
- 真实异常（LLM 调用异常、工具执行器抛异常）不再被吞掉，统一包装为
  NodeExecutionError 向上抛出，由 Adapter 落 failed 状态、发事件并继续传播。
- 工具执行结果 FAILED（ToolExecutor 正常返回的业务失败）记为 error_count +1，
  并在 step 中标记 outcome=error，但不抛异常（保留既有可观测语义）。

P2 新增：
- 真实 LLM 节点：config 可带 `tools`（工具名列表）/`auto_tools`（自动注入已注册工具 schema），
  llm_callable 返回 `{content, usage, tokens, cost, tool_calls}`；tool_calls 写入
  assistant 消息（OpenAI function calling 格式），供下游动态 TOOL 节点执行
- 动态 TOOL 节点：config 无 `tool_name` 或 `dynamic=True` 时，读取最近一条 assistant
  消息的 tool_calls 逐个执行 → 写 tool 角色消息，累计 tool_calls_total / tool_calls_success
- 权限透传：config.permission_level 或 state.metadata.permission_level 决定 ExecutionContext
- EVALUATION 节点：构造 EvaluationContext → SelfEvaluator.evaluate → 可选落库
  evaluation_records（需要 session_factory）
- VERIFICATION 节点：取上游生成的代码 → Python 沙箱真实执行验收用例 → 断言比对
  → 失败把结构化报告（用例名/期望/实际/stderr）回灌进 messages 供修正节点使用。
  这不是 LLM 打分：判定完全由退出码与断言决定；超过 max_attempts 仍失败则抛
  NodeExecutionError（任务 failed，不把未通过验收的结果当完成）。
"""
from __future__ import annotations

import json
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
    ExecutionResult,
    ExecutionStatus,
    PermissionLevel,
)

logger = logging.getLogger("ai_runtime_os.node_executor")

# 权限级别字符串 → 枚举（容错大小写 / None）
_PERMISSION_LEVEL_MAP = {
    "readonly": PermissionLevel.READONLY,
    "normal": PermissionLevel.NORMAL,
    "elevated": PermissionLevel.ELEVATED,
    "restricted": PermissionLevel.RESTRICTED,
}


class NodeExecutor:
    """
    统一节点执行器。

    用法：
        executor = NodeExecutor(tool_executor, llm_callable, evaluator, session_factory)
        delta = await executor.execute_node(node_spec, state)
        # delta 仅包含本节点产生的字段增量，需由 LangGraph reducer 合并
    """

    def __init__(
        self,
        tool_executor: Optional[ToolExecutor] = None,
        llm_callable: Optional[
            Callable[[str, list[dict], dict[str, Any]], Any]
        ] = None,
        evaluator: Any = None,
        agent_resolver: Optional[Callable[[str], Any]] = None,
        session_factory: Optional[Callable[[], Any]] = None,
    ):
        """
        Args:
            tool_executor: ToolRuntime 执行器实例
            llm_callable: LLM 调用函数签名 (system_prompt, messages, config) -> response
            evaluator: SelfEvaluator 实例（EVALUATION 节点使用；None 时延迟创建）
            agent_resolver: agent_id → agent 对象/属性字典 的解析函数（可选）
            session_factory: 返回 AsyncSession 上下文管理器的工厂（评估落库 / 审计用）
        """
        self.tool_executor = tool_executor or get_executor()
        self.llm_callable = llm_callable
        self.evaluator = evaluator
        self.agent_resolver = agent_resolver
        self.session_factory = session_factory

    # ── 循环检测（W14：检测到循环 → 发事件 + 终止当前节点） ──

    async def _check_loop_detector(self, task_id: str, node: NodeSpec) -> None:
        """在每个节点执行前登记访问并检测无限循环。

        使用进程级共享 InfiniteLoopDetector（/runtime/loop-detector/* 运维接口读同一份数据）；
        检测到循环时发布 LOOP_DETECTED 事件并抛 NodeExecutionError 让任务落 failed。
        检测器自身异常不影响节点执行。
        """
        try:
            from app.runtime.ops_state import get_shared_loop_detector
            bounded_retry = bool((node.config or {}).get("bounded_retry"))
            decision = await get_shared_loop_detector().check(
                task_id, node.id, sequence_check=not bounded_retry,
            )
        except Exception:
            logger.debug("loop detector check failed for task=%s node=%s", task_id, node.id, exc_info=True)
            return
        if not decision.is_loop:
            return
        logger.warning("Loop detected: task=%s node=%s reason=%s", task_id, node.id, decision.reason)
        await event_bus.publish(Event(
            type=EventType.LOOP_DETECTED,
            task_id=task_id,
            payload={
                "node_id": node.id,
                "reason": decision.reason,
                "action": decision.action.value,
                "suggestion": decision.suggestion,
            },
            produced_by="node_executor",
        ))
        raise NodeExecutionError(
            node.id, node.type.value,
            RuntimeError(f"loop detected: {decision.reason}"),
        )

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
        """
        task_id = state.get("task_id", "")
        logger.debug("Executing node: type=%s id=%s task=%s", node.type, node.id, task_id)

        # 循环检测（共享检测器，运维页 /runtime/loop-detector/* 读同一份统计）
        if task_id:
            await self._check_loop_detector(str(task_id), node)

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
            NodeType.EVALUATION: self._execute_evaluation,
            NodeType.VERIFICATION: self._execute_verification,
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
            # 无 LLM callable 时的 fallback：写入模拟响应（测试 / 离线模式）
            logger.info("LLM node '%s' executed (mock mode)", node.id)
            return {
                "messages": [{
                    "role": "assistant",
                    "content": f"[LLM node '{node.id}' executed with prompt: {system_prompt[:100]}]",
                }],
            }

        call_config = self._llm_call_config(node, config, state, writer)
        try:
            response = await self.llm_callable(
                system_prompt,
                list(state.get("messages", [])),
                call_config,
            )
        except Exception as e:
            # 真实异常向上传播（由 Adapter 统一失败处理），不再吞入 state
            logger.exception("LLM call failed in node '%s'", node.id)
            raise NodeExecutionError(node.id, NodeType.LLM.value, e) from e

        content = response.get("content", "") if isinstance(response, dict) else str(response)
        tool_calls = response.get("tool_calls") if isinstance(response, dict) else None

        assistant_msg: dict[str, Any] = {
            "role": "assistant",
            "content": content or "",
        }
        if tool_calls:
            assistant_msg["tool_calls"] = self._normalize_tool_calls(tool_calls)

        delta: dict[str, Any] = {
            "messages": [assistant_msg],
            "llm_call_count": 1,
        }
        if isinstance(response, dict):
            usage = response.get("usage") or {}
            tokens = int(response.get("tokens", usage.get("total_tokens", 0)) or 0)
            delta["total_tokens"] = tokens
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

    def _llm_call_config(
        self,
        node: NodeSpec,
        config: dict[str, Any],
        state: WorkflowState,
        writer: Optional[StreamWriter],
    ) -> dict[str, Any]:
        """给 llm_callable 的 config：补齐 task_id / agent_id / tools schema。"""
        call_config = dict(config)
        call_config["task_id"] = state.get("task_id", "")
        meta = state.get("metadata") or {}
        agent_id = meta.get("agent_id") or config.get("agent_id") or ""
        if agent_id:
            call_config["agent_id"] = agent_id

        # 工具 schema 注入：config.tools（工具名列表）或 config.auto_tools
        tool_names = config.get("tools")
        auto_tools = config.get("auto_tools", False)
        if tool_names or auto_tools:
            try:
                context = self._make_context(config, state, node_id=node.id)
                schemas = self.tool_executor.get_tool_schema_for_llm(context)
                if tool_names:
                    wanted = set(tool_names) if isinstance(tool_names, (list, tuple, set)) else {str(tool_names)}
                    schemas = [
                        s for s in schemas
                        if s.get("function", {}).get("name") in wanted
                    ]
                if schemas:
                    call_config["tools"] = schemas
            except Exception as e:  # schema 组装失败不影响主流程
                logger.warning("Failed to build tool schema for node %s: %s", node.id, e)
        return call_config

    @staticmethod
    def _normalize_tool_calls(tool_calls: list[dict]) -> list[dict]:
        """统一成 OpenAI function calling 消息格式（扁平/嵌套均可输入）"""
        normalized: list[dict] = []
        for idx, tc in enumerate(tool_calls):
            if not isinstance(tc, dict):
                continue
            if "function" in tc:  # 已是 OpenAI 格式
                fn = tc.get("function") or {}
                normalized.append({
                    "id": tc.get("id") or f"call_{idx}",
                    "type": "function",
                    "function": {
                        "name": fn.get("name", ""),
                        "arguments": fn.get("arguments", "{}"),
                    },
                })
                continue
            args = tc.get("arguments", "{}")
            if not isinstance(args, str):
                args = json.dumps(args, ensure_ascii=False)
            normalized.append({
                "id": tc.get("id") or f"call_{idx}",
                "type": "function",
                "function": {
                    "name": tc.get("name", ""),
                    "arguments": args,
                },
            })
        return normalized

    # ── Tool 节点 ──

    async def _execute_tool(
        self,
        node: NodeSpec,
        state: WorkflowState,
        writer: Optional[StreamWriter] = None,
    ) -> dict[str, Any]:
        """
        执行工具节点，返回 delta。

        两种模式：
        - 静态：config.tool_name 指定工具，args_template 解析参数
        - 动态（config.dynamic=True 或未配置 tool_name）：
          读取最近一条 assistant 消息中的 tool_calls，逐个经 ToolExecutor 执行并回写 tool 消息
        """
        config = node.config
        tool_name = config.get("tool_name", "")
        is_dynamic = bool(config.get("dynamic")) or not tool_name

        if is_dynamic:
            return await self._execute_dynamic_tool_calls(node, state, writer)

        args_template = config.get("args_template", {})
        if writer:
            writer({
                "type": "progress",
                "step": "calling_tool",
                "node_id": node.id,
                "tool_name": tool_name,
            })

        resolved_args = self._resolve_args_template(args_template, state)
        context = self._make_context(config, state, node_id=node.id)

        # 工具执行器抛出的真实异常（非业务 FAILED 结果）向上传播
        result = await self.tool_executor.execute(tool_name, resolved_args, context)

        delta, outcome, detail = self._tool_result_delta(
            result, tool_name,
            tool_call_id=f"tc_{state.get('task_id', 'unknown')}_{node.id}",
        )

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

    async def _execute_dynamic_tool_calls(
        self,
        node: NodeSpec,
        state: WorkflowState,
        writer: Optional[StreamWriter] = None,
    ) -> dict[str, Any]:
        """动态 TOOL 节点：执行最近一条 assistant 消息里尚未回填结果的 tool_calls。"""
        calls = self._pending_tool_calls(state.get("messages", []) or [])
        if not calls:
            logger.info("Dynamic tool node '%s': no pending tool_calls", node.id)
            return {
                "messages": [],
                "_step_outcome": "success",
                "_step_detail": "no pending tool_calls",
            }

        config = node.config
        context = self._make_context(config, state, node_id=node.id)
        messages: list[dict[str, Any]] = []
        total = 0
        success = 0
        errors = 0
        artifacts: list[str] = []

        for call in calls:
            name = call["name"]
            raw_args = call.get("arguments", "{}")
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError:
                    args = {"raw": raw_args}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = {"raw": str(raw_args)}

            total += 1
            if writer:
                writer({
                    "type": "progress",
                    "step": "calling_tool",
                    "node_id": node.id,
                    "tool_name": name,
                    "tool_call_id": call.get("id", ""),
                })

            result = await self.tool_executor.execute(name, args, context)
            if result.status == ExecutionStatus.COMPLETED:
                success += 1
            else:
                errors += 1

            msg = self._tool_message(
                result, name, tool_call_id=call.get("id") or f"call_{total}",
            )
            messages.append(msg)
            if result.metadata and result.metadata.get("artifact_id"):
                artifacts.append(result.metadata["artifact_id"])

            if writer:
                writer({
                    "type": "progress",
                    "step": "tool_done",
                    "node_id": node.id,
                    "tool_name": name,
                    "status": result.status.value,
                    "duration_ms": result.duration_ms,
                })

        delta: dict[str, Any] = {
            "messages": messages,
            "tool_calls_total": total,
            "tool_calls_success": success,
        }
        if errors:
            delta["error_count"] = errors
        if artifacts:
            delta["artifact_refs"] = artifacts

        delta["_step_outcome"] = "error" if errors and not success else "success"
        delta["_step_detail"] = (
            f"dynamic tool_calls: {total} executed, {success} ok, {errors} failed"
        )
        logger.info(
            "Dynamic tool node '%s': %d tool_calls (%d ok / %d failed)",
            node.id, total, success, errors,
        )
        return delta

    @staticmethod
    def _pending_tool_calls(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """找出最近一条 assistant 消息中、尚未有 tool 消息回填的 tool_calls。"""
        last_assistant_idx = -1
        for i in range(len(messages) - 1, -1, -1):
            m = messages[i]
            if isinstance(m, dict) and m.get("role") == "assistant" and m.get("tool_calls"):
                last_assistant_idx = i
                break
        if last_assistant_idx < 0:
            return []

        answered: set[str] = set()
        for m in messages[last_assistant_idx + 1:]:
            if not isinstance(m, dict):
                continue
            if m.get("role") == "tool" and m.get("tool_call_id"):
                answered.add(str(m["tool_call_id"]))

        pending: list[dict[str, Any]] = []
        for tc in messages[last_assistant_idx].get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            if "function" in tc:
                fn = tc.get("function") or {}
                name = fn.get("name", "")
                arguments = fn.get("arguments", "{}")
            else:
                name = tc.get("name", "")
                arguments = tc.get("arguments", "{}")
            call_id = str(tc.get("id") or f"call_{len(pending)}")
            if call_id in answered:
                continue
            pending.append({"id": call_id, "name": name, "arguments": arguments})
        return pending

    # ── 工具结果 → delta / message ──

    def _tool_result_delta(
        self,
        result: ExecutionResult,
        tool_name: str,
        tool_call_id: str,
    ) -> tuple[dict[str, Any], str, str]:
        """把 ExecutionResult 转成 (delta, outcome, detail)。"""
        delta: dict[str, Any] = {
            "messages": [self._tool_message(result, tool_name, tool_call_id)],
        }
        outcome = "success"
        detail = ""
        if result.status != ExecutionStatus.COMPLETED:
            delta["error_count"] = 1
            outcome = "error"
            detail = result.error or ""
        if result.metadata and "artifact_id" in result.metadata:
            delta["artifact_refs"] = [result.metadata["artifact_id"]]
        delta["_step_outcome"] = outcome
        delta["_step_detail"] = detail
        return delta, outcome, detail

    @staticmethod
    def _tool_message(
        result: ExecutionResult,
        tool_name: str,
        tool_call_id: str,
    ) -> dict[str, Any]:
        if result.status == ExecutionStatus.COMPLETED:
            content = result.output or ""
        else:
            content = f"Error: {result.error}"
        return {
            "role": "tool",
            "content": content,
            "tool_call_id": tool_call_id,
            "name": tool_name,
            "tool_name": tool_name,
            "status": result.status.value,
            "duration_ms": result.duration_ms,
        }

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

    # ── Evaluation 节点（P2） ──

    async def _execute_evaluation(
        self,
        node: NodeSpec,
        state: WorkflowState,
        writer: Optional[StreamWriter] = None,
    ) -> dict[str, Any]:
        """自评估节点：SelfEvaluator.evaluate → 可选持久化到 evaluation_records。"""
        from app.runtime.evaluation import SelfEvaluator
        from app.runtime.evaluation.models import EvaluationContext, EvaluationScope

        evaluator = self.evaluator or SelfEvaluator()
        task_id = state.get("task_id", "")
        node_id = node.id

        if writer:
            writer({"type": "progress", "step": "evaluating", "node_id": node_id})

        # 用最近一条 assistant 输出作为评估文本
        output_text = ""
        for m in reversed(state.get("messages", []) or []):
            if isinstance(m, dict) and m.get("role") == "assistant" and m.get("content"):
                output_text = str(m["content"])
                break

        meta = state.get("metadata") or {}
        ctx = EvaluationContext(
            task_id=task_id,
            node_id=node_id,
            agent_name=meta.get("agent_name", "") or "",
            goal_description=state.get("current_goal", "") or "",
            output_text=output_text,
            tokens_used=int(state.get("total_tokens", 0) or 0),
            tool_calls_total=int(state.get("tool_calls_total", 0) or 0),
            tool_calls_success=int(state.get("tool_calls_success", 0) or 0),
            error_count=int(state.get("error_count", 0) or 0),
        )

        scope_name = node.config.get("scope", "node")
        scope = EvaluationScope.STEP if scope_name == "step" else (
            EvaluationScope.TASK if scope_name == "task" else EvaluationScope.NODE
        )

        result = await evaluator.evaluate(
            task_id=task_id,
            ctx=ctx,
            scope=scope,
            node_id=node_id,
            agent_name=meta.get("agent_name", "") or "",
        )

        # 持久化（有 session_factory 才写库；失败不阻断主流程）
        persisted = await self._persist_evaluation_result(result, task_id, meta, node_id)

        evaluation_summary = {
            "node_id": node_id,
            "overall_score": result.overall_score,
            "passed": result.passed,
            "threshold": getattr(result, "threshold", 0.7),
            "dimension_scores": [
                (ds.to_dict() if hasattr(ds, "to_dict") else ds)
                for ds in (result.dimension_scores or [])
            ],
            "persisted": persisted,
        }

        if writer:
            writer({
                "type": "progress",
                "step": "evaluated",
                "node_id": node_id,
                "overall_score": result.overall_score,
                "passed": result.passed,
            })

        delta: dict[str, Any] = {
            "metadata": {
                "evaluation": evaluation_summary,
                "evaluation_results": {node_id: evaluation_summary},
            },
            "_step_outcome": "success",
            "_step_detail": f"overall={result.overall_score:.2f} passed={result.passed}",
        }
        return delta

    async def _persist_evaluation_result(
        self,
        result: Any,
        task_id: str,
        meta: dict[str, Any],
        node_id: str,
    ) -> bool:
        """把 EvaluationResult 写入 evaluation_records（需要 session_factory）。"""
        if self.session_factory is None:
            return False
        try:
            from app.models.evaluation import EvaluationRecord

            record = EvaluationRecord.from_evaluation_result(
                result,
                task_id=task_id,
                agent_name=meta.get("agent_name", "") or "",
            )
            record.node_id = node_id
            if meta.get("agent_id"):
                record.agent_id = str(meta["agent_id"])

            session_ctx = self.session_factory()
            async with session_ctx as session:
                session.add(record)
                await session.commit()
            return True
        except Exception:
            logger.warning("Failed to persist evaluation result for task=%s", task_id, exc_info=True)
            return False

    # ── Verification 节点（真实执行 + 断言） ──

    async def _execute_verification(
        self,
        node: NodeSpec,
        state: WorkflowState,
        writer: Optional[StreamWriter] = None,
    ) -> dict[str, Any]:
        """验收节点：取上游生成的代码 → 沙箱真实执行验收用例 → 断言比对。

        判定完全由退出码与断言决定（不经过 LLM）。失败时：
        - 把结构化失败报告追加为 user 消息（供后续修正节点针对性改代码）
        - 记录 attempts；达到 max_attempts 仍未通过则抛 NodeExecutionError
          （任务落 failed，不把未通过验收的结果当完成）
        """
        from app.runtime.execution_engine.verification import (
            extract_python_code,
            verify_python,
        )

        config = node.config or {}
        task_id = state.get("task_id", "")
        node_id = node.id
        meta = state.get("metadata") or {}

        language = str(config.get("language", "python") or "python").lower()
        if language not in ("python", "py"):
            err = f"验收节点暂只支持 Python，当前 language={language!r}"
            if writer:
                writer({"type": "progress", "step": "verification_skipped", "node_id": node_id, "reason": err})
            return {
                "metadata": {"verification": {"passed": False, "error": err}},
                "_step_outcome": "error",
                "_step_detail": err,
            }

        # 取上游代码：优先最近一条 assistant 消息（生成节点输出）
        code = ""
        for m in reversed(state.get("messages", []) or []):
            if isinstance(m, dict) and m.get("role") == "assistant" and (m.get("content") or "").strip():
                code = extract_python_code(str(m["content"]))
                break
        # 允许配置显式指定代码来源字段（如 state.metadata.generated_code）
        explicit = config.get("code")
        if explicit and isinstance(explicit, str) and explicit.strip():
            code = extract_python_code(explicit)

        prev_attempts = int((meta.get("verification") or {}).get("attempts", 0) or 0) \
            if isinstance(meta.get("verification"), dict) else 0
        attempts = prev_attempts + 1
        max_attempts = int(config.get("max_attempts", 3) or 3)
        timeout_sec = int(config.get("timeout_sec", 10) or 10)
        smoke = bool(config.get("smoke", True))

        if writer:
            writer({
                "type": "progress", "step": "verifying", "node_id": node_id,
                "attempt": attempts, "max_attempts": max_attempts,
            })

        report = await verify_python(
            code,
            config.get("cases") or [],
            timeout_sec=timeout_sec,
            smoke=smoke,
            task_id=str(task_id or ""),
        )

        summary = {
            "passed": report.passed,
            "total": report.total,
            "passed_count": report.passed_count,
            "failed_count": report.failed_count,
            "attempts": attempts,
            "max_attempts": max_attempts,
            "error": report.error,
            "cases": [c.to_dict() for c in report.cases][:20],
        }

        await event_bus.publish(Event(
            type=EventType.VERIFICATION_COMPLETED,
            task_id=task_id,
            payload={
                "node_id": node_id,
                "passed": report.passed,
                "total": report.total,
                "passed_count": report.passed_count,
                "failed_count": report.failed_count,
                "attempts": attempts,
                "failed_cases": [c.name for c in report.failed_cases()],
            },
            produced_by="node_executor",
        ))

        if report.passed:
            if writer:
                writer({
                    "type": "progress", "step": "verified", "node_id": node_id,
                    "passed": True, "passed_count": report.passed_count,
                    "total": report.total, "attempts": attempts,
                })
            logger.info(
                "Verification node '%s' passed: %d/%d attempts=%d",
                node_id, report.passed_count, report.total, attempts,
            )
            return {
                "metadata": {
                    "verification": summary,
                    "verification_results": {node_id: summary},
                },
                "_step_outcome": "success",
                "_step_detail": f"passed {report.passed_count}/{report.total} (attempt {attempts})",
            }

        # ── 失败：结构化报告回灌 ──
        feedback = report.feedback_text()
        delta: dict[str, Any] = {
            "messages": [{
                "role": "user",
                "content": (
                    f"验收未通过（第 {attempts}/{max_attempts} 次尝试）。"
                    f"请根据下面的失败报告修改代码，只输出修正后的完整代码：\n\n{feedback}"
                ),
            }],
            "metadata": {
                "verification": summary,
                "verification_results": {node_id: summary},
            },
        }

        if writer:
            writer({
                "type": "progress", "step": "verified", "node_id": node_id,
                "passed": False, "failed_count": report.failed_count,
                "total": report.total, "attempts": attempts,
            })

        if attempts >= max_attempts:
            # 超过重试上限仍未通过：任务失败，不把未验证通过的代码当完成
            reason = (
                f"验收失败：{report.failed_count}/{report.total} 条用例未通过，"
                f"已尝试 {attempts} 次仍未通过。{report.error or ''}"
            )
            logger.warning("Verification node '%s' failed after %d attempts", node_id, attempts)
            # 抛错前把最后一次尝试的摘要带出去，避免落库状态停留在 attempts-1
            final_step = {
                "node": node.id,
                "type": NodeType.VERIFICATION.value,
                "outcome": "error",
                "detail": (
                    f"failed {report.failed_count}/{report.total} "
                    f"(attempt {attempts}/{max_attempts}, exhausted)"
                ),
            }
            raise NodeExecutionError(
                node.id, NodeType.VERIFICATION.value, RuntimeError(reason),
                state_delta={
                    "metadata": delta["metadata"],
                    "steps": [final_step],
                },
            )

        logger.info(
            "Verification node '%s' failed: %d/%d passed, attempt %d/%d, feedback fed back",
            node_id, report.passed_count, report.total, attempts, max_attempts,
        )
        delta["_step_outcome"] = "error"
        delta["_step_detail"] = (
            f"failed {report.failed_count}/{report.total} (attempt {attempts}/{max_attempts})"
        )
        return delta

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

    def _resolve_permission(self, config: dict[str, Any], state: WorkflowState) -> PermissionLevel:
        raw = config.get("permission_level")
        if raw is None:
            raw = (state.get("metadata") or {}).get("permission_level")
        if isinstance(raw, PermissionLevel):
            return raw
        if isinstance(raw, str):
            return _PERMISSION_LEVEL_MAP.get(raw.lower(), PermissionLevel.NORMAL)
        return PermissionLevel.NORMAL

    def _make_context(
        self,
        config: dict[str, Any],
        state: WorkflowState,
        node_id: str = "",
    ) -> ExecutionContext:
        meta = state.get("metadata") or {}
        agent_id = config.get("agent_id") or meta.get("agent_id")
        agent_name = config.get("agent_name") or meta.get("agent_name") or ""
        return ExecutionContext(
            task_id=state.get("task_id"),
            agent_id=str(agent_id) if agent_id else None,
            agent_name=str(agent_name) if agent_name else None,
            permission_level=self._resolve_permission(config, state),
            metadata={"node_id": node_id},
        )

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
