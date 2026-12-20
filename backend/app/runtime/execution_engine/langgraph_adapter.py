"""
LangGraph Adapter — WorkflowSpec → CompiledGraph → 执行 / 恢复 / 状态查询

核心职责：
1. JSON WorkflowSpec → LangGraph StateGraph → CompiledGraph
2. astream() 执行 graph，按 WorkflowState 的逐字段 reducer 合并本地状态镜像，
   发布 Event Bus 事件，产出统一事件流
3. resume() 用 LangGraph 原生 `Command(resume=...)` 从 interrupt() 恢复执行
4. aget_state() / aupdate_state() / aget_state_history() 查询与回写状态

关键语义（P1 重写，对齐 LangGraph 1.2.4 真实协议）：
- thread_id 统一 = task_id（`_thread_config`），checkpointer 按 thread 隔离
- 节点只返回 **delta**（增量），由 LangGraph 按 WorkflowState 声明的 reducer 合并；
  适配器在本地 state 镜像上使用 apply_state_delta() 做同样语义的合并，保证
  事件流里的 state 快照与图内状态一致（messages / steps 追加、计数累加、metadata 深合并）
- human_approval 使用 LangGraph 原生 interrupt() 暂停；恢复必须传 Command(resume=...)
- 节点抛出的真实异常（NodeExecutionError 等）落 failed 状态、发 TASK_FAILED、产出
  error 事件后继续向上传播，不再被吞掉
- 审批被拒绝后 workflow_status = "rejected"；后续节点入口检测到终态抛出
  WorkflowHalted 立即终止图执行，适配器产出 rejected 事件

与各组件的关系：
- NodeExecutor        → 实际执行每个节点的逻辑（返回 delta / Command）
- EventBus            → WORKFLOW_NODE_ENTERED / WORKFLOW_NODE_EXITED（NodeExecutor 发）
                       TASK_STARTED / TASK_PAUSED / TASK_RESUMED / TASK_COMPLETED /
                       TASK_FAILED / TASK_CANCELLED（Adapter 发）
- CheckpointerAdapter → 原生 BaseCheckpointSaver（build 时注入 compile）
- CheckpointManager   → 既有轻量快照（兼容保留，astream v1 逐节点写入）
- InterruptHandler    → 审批请求登记 / 历史审计（内存）
"""
from __future__ import annotations

import logging
from typing import Any, AsyncIterator, Callable, Optional, Sequence, TYPE_CHECKING

from langgraph.graph import StateGraph, END
from langgraph.graph.state import CompiledStateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import Command, Interrupt, Send, StreamMode, StreamWriter, interrupt

if TYPE_CHECKING:
    from langgraph.runtime import Runtime as LangGraphRuntime

from app.core.event_bus import Event, event_bus
from app.core.event_types import EventType
from app.runtime.checkpoint_manager.checkpoint_manager import CheckpointManager
from app.runtime.execution_engine.checkpointer_adapter import CheckpointerAdapter
from app.runtime.execution_engine.exceptions import NodeExecutionError, WorkflowHalted
from app.runtime.execution_engine.interrupt_handler import (
    InterruptHandler,
    interrupt_handler as _default_ih,
)
from app.runtime.execution_engine.node_executor import NodeExecutor
from app.runtime.execution_engine.runtime_context import RuntimeContext, create_runtime_context
from app.runtime.execution_engine.workflow_schema import (
    EdgeSpec,
    EdgeType,
    NodeDefaults,
    NodeSpec,
    NodeType,
    WorkflowSpec,
    WorkflowState,
    apply_state_delta,
    create_default_state,
    lightweight_to_workflow_state,
    workflow_state_to_lightweight,
)
from app.runtime.state_manager.lightweight_state import LightweightState

logger = logging.getLogger("ai_runtime_os.langgraph_adapter")

# 特殊的节点名（LangGraph 入口/出口）
START_NODE = "__start__"
END_NODE = "__end__"

# 终态：带这些状态进入节点时不再执行任何副作用
TERMINAL_STATUSES = ("rejected", "failed")


class LangGraphAdapter:
    """
    LangGraph 适配器 — 将 WorkflowSpec 编译为可执行的 CompiledGraph。

    用法：
        adapter = LangGraphAdapter(node_executor, checkpoint_manager, checkpointer_adapter=...)
        graph = adapter.build(workflow_spec)
        async for event in adapter.astream(graph, initial_state, task_id):
            ...
    """

    def __init__(
        self,
        node_executor: Optional[NodeExecutor] = None,
        checkpoint_manager: Optional[CheckpointManager] = None,
        interrupt_handler: Optional[InterruptHandler] = None,
        context_schema: Optional[type] = None,
        checkpointer_adapter: Optional[CheckpointerAdapter] = None,
        tool_classes: Optional[dict[str, Any]] = None,
    ):
        """
        Args:
            node_executor: 节点执行器
            checkpoint_manager: 既有轻量快照管理器（兼容保留）
            interrupt_handler: 中断处理器
            context_schema: LangGraph context_schema 类型（如 RuntimeContext），
                           设置后节点可通过 runtime: Runtime[Context] 参数获取运行时上下文
            checkpointer_adapter: LangGraph 原生 CheckpointerAdapter（BaseCheckpointSaver），
                                  设置后 build() 自动注入 checkpointer，支持原生
                                  interrupt()/Command(resume=...) 与 aget_state()
            tool_classes: 工具名 → LangChain BaseTool/Callable 映射，
                         用于 ToolNode 自动创建 langgraph.prebuilt.ToolNode
        """
        self.executor = node_executor or NodeExecutor()
        self.checkpoint_mgr = checkpoint_manager
        self.interrupts = interrupt_handler or _default_ih
        self.context_schema = context_schema
        self.checkpointer_adapter = checkpointer_adapter
        self.tool_classes = tool_classes or {}

    # ═══════════════════════════════════════
    # Build: WorkflowSpec → CompiledGraph
    # ═══════════════════════════════════════

    def build(self, spec: WorkflowSpec) -> CompiledStateGraph:
        """
        将 WorkflowSpec 编译为 LangGraph CompiledStateGraph。

        步骤：
        1. 创建 StateGraph(WorkflowState)
        2. 为每个节点注册 node function
        3. 添加边（直接边 / 条件边 / Send）
        4. 设置入口和出口
        5. compile()（注入 checkpointer / interrupt 配置）

        Args:
            spec: 工作流 JSON 定义

        Returns:
            编译后的 LangGraph CompiledStateGraph
        """
        logger.info("Building graph: name=%s nodes=%d edges=%d context_schema=%s",
                    spec.name, len(spec.nodes), len(spec.edges),
                    self.context_schema.__name__ if self.context_schema else None)

        # 1. 创建 StateGraph（可选 context_schema）
        sg_kwargs: dict[str, Any] = {}
        if self.context_schema is not None:
            sg_kwargs["context_schema"] = self.context_schema
        builder = StateGraph(WorkflowState, **sg_kwargs)

        # 2. 注册节点
        for node_spec in spec.nodes:
            handler = self._make_node_handler(node_spec, spec)
            builder.add_node(node_spec.id, handler)

        # 2.5 全局节点默认策略（P0: set_node_defaults）
        if spec.node_defaults:
            kwargs = {}
            rp = spec.node_defaults.to_retry_policy()
            if rp:
                kwargs["retry_policy"] = rp
            cp = spec.node_defaults.to_cache_policy()
            if cp:
                kwargs["cache_policy"] = cp
            if spec.node_defaults.timeout_seconds is not None:
                kwargs["timeout"] = spec.node_defaults.timeout_seconds
            if kwargs:
                builder.set_node_defaults(**kwargs)
                logger.info("Node defaults set: retry=%s cache=%s timeout=%s",
                            rp is not None, cp is not None, spec.node_defaults.timeout_seconds)

        # 3. 添加边（按类型分组处理）
        cond_edges = [e for e in spec.edges if e.effective_type == EdgeType.CONDITIONAL]
        cond_sources: set[str] = {e.source for e in cond_edges}
        direct_edges = [e for e in spec.edges if e.effective_type == EdgeType.DIRECT]
        for edge_spec in direct_edges:
            # P3: 有条件边的 source 上的普通直连边 = 默认分支（条件不命中时走它），
            # 不能再叠加 builder.add_edge，否则与条件边形成并行扇出
            if edge_spec.source in cond_sources:
                continue
            self._add_direct_edge(builder, edge_spec)

        # conditional 边: 按 source 聚合，每个 source 只调用一次 add_conditional_edges
        sources_with_cond: set[str] = {e.source for e in cond_edges}
        for source_id in sources_with_cond:
            source_cond_edges = [e for e in cond_edges if e.source == source_id]
            source_direct_edges = [e for e in direct_edges if e.source == source_id]
            self._add_conditional_edges_for_source(builder, source_id, source_cond_edges, source_direct_edges)

        # send 边: 动态并行分发
        send_edges = [e for e in spec.edges if e.effective_type == EdgeType.SEND]
        for se in send_edges:
            self._add_send_edge(builder, se, spec)

        # 4. 设置入口
        entry_id = spec.get_entry_node_id()
        builder.set_entry_point(entry_id)
        logger.debug("Entry point: %s", entry_id)

        # 5. 处理孤立节点 — END 类型或没有出边的节点 → 连到 END
        for node_spec in spec.nodes:
            out_edges = spec.get_outgoing_edges(node_spec.id)
            if not out_edges and node_spec.type == NodeType.END:
                builder.add_edge(node_spec.id, END)

        # 6. Compile（传入中断配置 + checkpointer）
        compile_kwargs = {}
        if self.checkpointer_adapter is not None:
            compile_kwargs["checkpointer"] = self.checkpointer_adapter
        if spec.interrupt_before:
            compile_kwargs["interrupt_before"] = spec.interrupt_before
        if spec.interrupt_after:
            compile_kwargs["interrupt_after"] = spec.interrupt_after
        compiled = builder.compile(**compile_kwargs) if compile_kwargs else builder.compile()
        logger.info("Graph compiled: name=%s checkpointer=%s interrupt_before=%s interrupt_after=%s",
                    spec.name, compiled.checkpointer is not None,
                    spec.interrupt_before, spec.interrupt_after)
        return compiled

    # ═══════════════════════════════════════
    # Config: 统一 thread_id
    # ═══════════════════════════════════════

    @staticmethod
    def _thread_config(task_id: str, config: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """构造 RunnableConfig：统一 thread_id = task_id（checkpointer 的隔离维度）。

        外部传入的 config（callbacks / tags / metadata / configurable 其它键）全部保留，
        但 thread_id 缺失时用 task_id 补齐，保证 astream / resume / aget_state 打在同一线程。
        """
        run_config: dict[str, Any] = dict(config or {})
        configurable = dict(run_config.get("configurable") or {})
        if not configurable.get("thread_id"):
            configurable["thread_id"] = task_id
        run_config["configurable"] = configurable
        return run_config

    @staticmethod
    def _to_workflow_dict(initial_state: WorkflowState | LightweightState | dict[str, Any]) -> dict[str, Any]:
        """把各种初始状态形态规整为 WorkflowState dict 副本"""
        if isinstance(initial_state, LightweightState):
            return dict(lightweight_to_workflow_state(initial_state))
        if isinstance(initial_state, dict):
            return dict(initial_state)
        return dict(initial_state)  # pydantic / mapping 兜底

    # ═══════════════════════════════════════
    # Event helper
    # ═══════════════════════════════════════

    @staticmethod
    async def _publish(event_type: EventType, task_id: str, payload: dict[str, Any]) -> None:
        await event_bus.publish(Event(
            type=event_type,
            task_id=task_id,
            payload=payload,
            produced_by="langgraph_adapter",
        ))

    # ═══════════════════════════════════════
    # Execute: CompiledGraph → AsyncIterator of events
    # ═══════════════════════════════════════

    async def astream(
        self,
        graph: CompiledStateGraph,
        initial_state: WorkflowState | LightweightState,
        task_id: str,
        config: dict[str, Any] | None = None,
        *,
        stream_mode: StreamMode | Sequence[StreamMode] | None = None,
        context: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """
        异步流式执行 graph，逐节点 yield 事件。

        Args:
            graph: 编译后的 LangGraph graph
            initial_state: 初始状态（WorkflowState 或 LightweightState）
            task_id: 任务 ID（同时作为 checkpointer 的 thread_id）
            config: LangGraph RunnableConfig（含 callbacks 等）
            stream_mode: LangGraph stream_mode（一个或多个）。
                         - None (默认): v1 向后兼容模式，yield 节点事件
                         - "values": 每次状态更新后的完整 state
                         - "updates": 每次节点返回的增量更新
                         - "messages": LLM 消息 token 级别流式
                         - "custom": StreamWriter 写入的自定义数据
                         - "checkpoints": checkpoint 创建事件
                         - "tasks": PregelTask 生命周期事件
                         - "debug": checkpoint + tasks 组合调试事件
            context: LangGraph runtime context（对应 context_schema 定义的数据）

        Yields:
            stream_mode=None 时（v1）:
            {
                "event": "node_exited" | "interrupted" | "rejected" | "error" | "completed",
                "node_id": str | None,
                "state": WorkflowState,
                ...
            }

            stream_mode 指定时（v2）:
            {
                "event": "state_updated" | "node_completed" | "token_stream"
                       | "custom_stream" | "checkpoint_created" | "task_lifecycle"
                       | "debug_info" | "interrupted" | "rejected" | "error" | "completed",
                "task_id": str,
                ...
            }
        """
        state = self._to_workflow_dict(initial_state)
        state["task_id"] = task_id
        state["workflow_status"] = "running"

        run_config = self._thread_config(task_id, config)

        # 发布 TASK_STARTED
        await self._publish(EventType.TASK_STARTED, task_id, {
            "state_summary": f"nodes={state.get('current_node', '')}",
            "stream_mode": stream_mode,
        })

        async for event in self._drive(
            graph, dict(state), state, task_id, run_config,
            stream_mode=stream_mode, context=context,
        ):
            yield event

    async def _drive(
        self,
        graph: CompiledStateGraph,
        graph_input: Any,
        state: dict[str, Any],
        task_id: str,
        run_config: dict[str, Any],
        *,
        stream_mode: StreamMode | Sequence[StreamMode] | None = None,
        context: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """
        执行驱动核心：astream / resume 共用。

        Args:
            graph_input: 传给 graph.astream 的输入（初始 state dict 或 Command(resume=...)）
            state: 本地状态镜像（按 reducer 语义随流更新，用于事件与终态输出）
        """
        try:
            if stream_mode is None:
                async for event in self._consume_v1(graph, graph_input, state, task_id, run_config):
                    yield event
            else:
                async for event in self._consume_v2(
                    graph, graph_input, state, task_id, run_config,
                    stream_mode=stream_mode, context=context,
                ):
                    yield event
        except WorkflowHalted as halted:
            # 终态终止（审批拒绝等），不是错误，不发 TASK_FAILED
            state["workflow_status"] = halted.status
            # 审批拒绝时 reason 可能只记在节点 delta 的 approval_reason 里（Halted 没带）
            reason = halted.reason or (
                (state.get("metadata") or {}).get("approval_reason", "")
                if halted.status == "rejected" else ""
            )
            if halted.status == "rejected":
                state.setdefault("metadata", {})["rejected_reason"] = reason
                await self._publish(EventType.TASK_CANCELLED, task_id, {
                    "reason": reason or "rejected",
                    "status": "rejected",
                })
            elif halted.status == "failed":
                state.setdefault("metadata", {})["error"] = halted.reason
                await self._publish(EventType.TASK_FAILED, task_id, {"error": halted.reason})
            yield {
                "event": halted.status,
                "reason": reason,
                "task_id": task_id,
                "state": dict(state),
            }
        except NodeExecutionError as e:
            logger.exception("Workflow node failed for task %s: %s", task_id, e)
            state["workflow_status"] = "failed"
            state.setdefault("metadata", {})["error"] = str(e)
            await self._publish(EventType.TASK_FAILED, task_id, {"error": str(e)})
            yield {
                "event": "error",
                "error": str(e),
                "node_id": e.node_id,
                "node_type": e.node_type,
                "task_id": task_id,
                "state": dict(state),
            }
            raise
        except Exception as e:
            logger.exception("Graph execution failed for task %s", task_id)
            state["workflow_status"] = "failed"
            state.setdefault("metadata", {})["error"] = str(e)
            await self._publish(EventType.TASK_FAILED, task_id, {"error": str(e)})
            yield {
                "event": "error",
                "error": str(e),
                "task_id": task_id,
                "state": dict(state),
            }
            raise

    async def _consume_v1(
        self,
        graph: CompiledStateGraph,
        graph_input: Any,
        state: dict[str, Any],
        task_id: str,
        run_config: dict[str, Any],
    ) -> AsyncIterator[dict[str, Any]]:
        """v1 模式：chunk = {node_id: delta} | {"__interrupt__": (Interrupt, ...)}"""
        async for chunk in graph.astream(graph_input, run_config):
            if not isinstance(chunk, dict):
                continue

            # 中断：human_approval 节点调用 interrupt() 暂停
            if "__interrupt__" in chunk:
                info = self._interrupt_info(chunk["__interrupt__"])
                self._apply_interrupt_state(state, info)
                await self._publish(EventType.TASK_PAUSED, task_id, {
                    "reason": "human_approval",
                    "node_id": info.get("node_id", ""),
                })
                yield self._interrupted_event(info, state, task_id)
                return

            for node_id, node_delta in chunk.items():
                if isinstance(node_delta, dict):
                    # 本地镜像按 reducer 语义合并（messages / steps 追加、计数累加、metadata 深合并）
                    apply_state_delta(state, node_delta)

                yield {
                    "event": "node_exited",
                    "node_id": node_id,
                    "state": dict(state),
                    "workflow_status": state.get("workflow_status", "running"),
                }

                # 兼容：配置了 CheckpointManager 时逐节点写轻量快照
                if self.checkpoint_mgr:
                    await self._save_checkpoint(task_id, state)

        # 正常完成
        state["workflow_status"] = "completed"
        await self._publish(EventType.TASK_COMPLETED, task_id, {
            "final_node": state.get("current_node", ""),
        })
        yield {
            "event": "completed",
            "state": dict(state),
            "total_tokens": state.get("total_tokens", 0),
            "total_cost": state.get("total_cost", 0.0),
            "llm_call_count": state.get("llm_call_count", 0),
        }

    async def _consume_v2(
        self,
        graph: CompiledStateGraph,
        graph_input: Any,
        state: dict[str, Any],
        task_id: str,
        run_config: dict[str, Any],
        *,
        stream_mode: StreamMode | Sequence[StreamMode],
        context: dict[str, Any] | None,
    ) -> AsyncIterator[dict[str, Any]]:
        """v2 模式：chunk = StreamPart dict（多 mode 也返回 dict，tuple 兼容保留）"""
        async for chunk in graph.astream(
            graph_input, run_config, stream_mode=stream_mode, context=context, version="v2",
        ):
            part_type, data, ns, part = self._unpack_chunk(chunk)

            if part_type:
                for event in self._dispatch_single_part(part_type, data, task_id, state, ns=ns):
                    yield event

            # 中断检测（updates 的 __interrupt__ 或 values 的 interrupts 字段）
            info = self._chunk_interrupt_info(part_type, part, data)
            if info is not None:
                self._apply_interrupt_state(state, info)
                await self._publish(EventType.TASK_PAUSED, task_id, {
                    "reason": "human_approval",
                    "node_id": info.get("node_id", ""),
                })
                yield self._interrupted_event(info, state, task_id)
                return

        # 正常完成
        state["workflow_status"] = "completed"
        await self._publish(EventType.TASK_COMPLETED, task_id, {
            "final_node": state.get("current_node", ""),
        })
        yield {
            "event": "completed",
            "state": dict(state),
            "total_tokens": state.get("total_tokens", 0),
            "total_cost": state.get("total_cost", 0.0),
            "llm_call_count": state.get("llm_call_count", 0),
        }

    # ═══════════════════════════════════════
    # Interrupt helpers
    # ═══════════════════════════════════════

    @staticmethod
    def _interrupt_info(interrupts: Any) -> dict[str, Any]:
        """把 LangGraph Interrupt 对象（单个或序列）规整为可读 dict"""
        if interrupts is None:
            return {"type": "human_approval", "node_id": "", "message": ""}
        if isinstance(interrupts, (list, tuple)):
            if not interrupts:
                return {"type": "human_approval", "node_id": "", "message": ""}
            first = interrupts[0]
        else:
            first = interrupts

        if isinstance(first, Interrupt):
            value = getattr(first, "value", None)
            interrupt_id = getattr(first, "id", "") or ""
        elif isinstance(first, dict):
            value = first.get("value", first)
            interrupt_id = first.get("id", "") or ""
        else:
            value = first
            interrupt_id = getattr(first, "id", "") or ""

        if isinstance(value, dict):
            info = dict(value)
        else:
            info = {"type": "human_approval", "node_id": "", "message": str(value)}
        info.setdefault("type", "human_approval")
        info.setdefault("node_id", "")
        info.setdefault("message", "")
        info["id"] = interrupt_id
        return info

    @staticmethod
    def _chunk_interrupt_info(part_type: str, part: Any, data: Any) -> Optional[dict[str, Any]]:
        """从 v2 chunk 中提取中断信息（无中断返回 None）"""
        if part_type == "updates" and isinstance(data, dict) and "__interrupt__" in data:
            return LangGraphAdapter._interrupt_info(data["__interrupt__"])
        if part_type == "values" and isinstance(part, dict):
            ints = part.get("interrupts")
            if ints:
                return LangGraphAdapter._interrupt_info(ints)
        return None

    @staticmethod
    def _apply_interrupt_state(state: dict[str, Any], info: dict[str, Any]) -> None:
        """把中断节点的审批增量合并进本地镜像（让 interrupted 事件里的 state 可见等待审批）"""
        delta = info.get("approval_delta")
        if isinstance(delta, dict) and delta:
            apply_state_delta(state, delta)
        else:
            state["workflow_status"] = "waiting_approval"
            state["approval_needed"] = True

    @staticmethod
    def _interrupted_event(info: dict[str, Any], state: dict[str, Any], task_id: str) -> dict[str, Any]:
        public = {k: v for k, v in info.items() if k not in ("id", "approval_delta")}
        return {
            "event": "interrupted",
            "task_id": task_id,
            "node_id": info.get("node_id", ""),
            "message": info.get("message", ""),
            "interrupt_id": info.get("id", ""),
            "interrupt": public,
            "state": dict(state),
        }

    # ═══════════════════════════════════════
    # Resume: 从中断恢复执行
    # ═══════════════════════════════════════

    async def resume(
        self,
        graph: CompiledStateGraph,
        task_id: str,
        approved: bool,
        reason: str = "",
        config: dict[str, Any] | None = None,
        *,
        stream_mode: StreamMode | Sequence[StreamMode] | None = None,
        context: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """
        从 human_approval 中断恢复执行（LangGraph 原生 Command(resume=...)）。

        要求 graph 编译时注入了 checkpointer（否则无法恢复），thread_id = task_id。

        Args:
            graph: 编译后的 graph（必须带 checkpointer）
            task_id: 任务 ID（= thread_id）
            approved: True = 批准继续, False = 拒绝
            reason: 审批理由
            config: LangGraph 配置
            stream_mode: 可选 v2 流式模式（None 走 v1 兼容事件流）
            context: optional LangGraph runtime context
        """
        # 更新内存中断登记（审计历史）
        self.interrupts.resume_with_approval(task_id, approved, reason)

        if getattr(graph, "checkpointer", None) is None:
            raise RuntimeError(
                "resume() 需要编译时注入 checkpointer（CheckpointerAdapter）才能通过 Command(resume=...) 恢复中断"
            )

        run_config = self._thread_config(task_id, config)

        # 从 LangGraph 原生 checkpointer 读取最新状态作为本地镜像
        state = await self._load_native_state(graph, run_config)
        if state is None:
            state = dict(create_default_state(task_id=task_id))
        state["task_id"] = task_id
        state["approval_result"] = bool(approved)
        state["approval_needed"] = False

        await self._publish(EventType.TASK_RESUMED, task_id, {
            "approved": bool(approved),
            "reason": reason,
        })

        resume_value = {"approved": bool(approved), "reason": reason}
        async for event in self._drive(
            graph, Command(resume=resume_value), state, task_id, run_config,
            stream_mode=stream_mode, context=context,
        ):
            yield event

    async def _load_native_state(
        self, graph: CompiledStateGraph, run_config: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        """从 graph 的原生 checkpointer 读取最新状态（失败返回 None）"""
        try:
            snapshot = await graph.aget_state(run_config)
            values = getattr(snapshot, "values", None)
            if isinstance(values, dict) and values:
                return dict(values)
        except Exception as e:
            logger.warning("Failed to load native state: %s", e)
        return None

    # ═══════════════════════════════════════
    # 内部: 节点处理器工厂
    # ═══════════════════════════════════════

    def _make_node_handler(self, node_spec: NodeSpec, spec: WorkflowSpec):
        """
        为节点创建 LangGraph node function。

        节点函数签名:
            (state: WorkflowState, *, writer: StreamWriter, runtime: Runtime[ContextT])
                -> dict (delta) | Command

        - writer: LangGraph 自动注入，stream_mode="custom" 时可用
        - runtime: 当 StateGraph 设置了 context_schema 时自动注入

        支持 ToolNode（Phase 3.6）：
        - 如果 node_spec 是 TOOL 类型且 config.use_tool_node=true，
          自动从 tool_classes 查找工具并创建 langgraph.prebuilt.ToolNode
        """
        # ── ToolNode 模式（Phase 3.6） ──
        if node_spec.type == NodeType.TOOL and node_spec.config.get("use_tool_node"):
            return self._make_tool_node_handler(node_spec)

        executor = self.executor
        interrupts = self.interrupts

        async def _all_node(
            state: WorkflowState,
            *,
            writer: Optional[StreamWriter] = None,
            runtime: Any = None,
        ):
            """统一入口：所有普通节点都经过 NodeExecutor.execute_node()

            返回：
            - dict: 本节点产生的状态增量 delta（由 LangGraph reducer 合并）
            - Command: LangGraph 原生 Command（goto/update）
            """
            status = state.get("workflow_status", "")
            if status in TERMINAL_STATUSES:
                meta = state.get("metadata", {}) or {}
                raise WorkflowHalted(status, meta.get("rejected_reason") or meta.get("error", ""))
            return await executor.execute_node(node_spec, state, writer=writer)

        async def _human_approval_node(
            state: WorkflowState,
            *,
            writer: Optional[StreamWriter] = None,
            runtime: Any = None,
        ):
            """人工审批节点：先执行节点逻辑，再以 interrupt() 暂停等待外部恢复。"""
            status = state.get("workflow_status", "")
            if status in TERMINAL_STATUSES:
                meta = state.get("metadata", {}) or {}
                raise WorkflowHalted(status, meta.get("rejected_reason") or meta.get("error", ""))

            # 1. 执行节点逻辑（设置 approval_needed / waiting_approval / 审批元数据）
            result = await executor.execute_node(node_spec, state, writer=writer)

            # 动态路由 Command 直接透传（不进入审批）
            if isinstance(result, Command):
                return result

            delta: dict[str, Any] = dict(result or {})
            task_id = state.get("task_id", "")
            message = node_spec.config.get("message", "请确认是否继续执行")
            timeout = node_spec.config.get("timeout_seconds", 300)

            # 2. 内存登记审批请求（待处理列表 / 审计）
            interrupts.request_approval(
                task_id=task_id,
                node_id=node_spec.id,
                message=message,
                timeout_seconds=timeout,
            )

            # 3. LangGraph 原生中断：首次执行抛 GraphInterrupt 暂停；
            #    恢复后 interrupt() 返回 Command(resume=...) 传入的 resume 值
            decision = interrupt({
                "type": "human_approval",
                "node_id": node_spec.id,
                "message": message,
                "task_id": task_id,
                "approval_delta": delta,   # 供流事件还原 waiting_approval 视图（不落 checkpoint 业务字段）
            })

            approved, reason = self._parse_approval_decision(decision)

            # 4. 恢复重放时 request_approval 会被再次执行：立即结算，避免 pending 泄漏
            if interrupts.has_pending(task_id):
                interrupts.resume_with_approval(task_id, approved, reason)

            # 5. 合并审批结果增量
            delta["approval_needed"] = False
            delta["approval_result"] = approved
            delta["workflow_status"] = "running" if approved else "rejected"
            delta["metadata"] = {
                "approval_node": node_spec.id,
                "approval_message": message,
                "approval_result": approved,
                "approval_reason": reason,
            }
            if not approved:
                logger.info("Human approval rejected at node '%s' task=%s reason=%s",
                            node_spec.id, task_id, reason or "(none)")
            return delta

        handler_map = {
            NodeType.TOOL: _all_node,
            NodeType.LLM: _all_node,
            NodeType.CONDITION: _all_node,
            NodeType.HUMAN_APPROVAL: _human_approval_node,
            NodeType.START: _all_node,
            NodeType.END: _all_node,
        }

        return handler_map.get(node_spec.type, _all_node)

    @staticmethod
    def _parse_approval_decision(decision: Any) -> tuple[bool, str]:
        """解析 Command(resume=...) 传入的审批决定 → (approved, reason)"""
        if isinstance(decision, bool):
            return decision, ""
        if isinstance(decision, dict):
            if "approved" in decision:
                approved = bool(decision.get("approved"))
            elif "approval_result" in decision:
                approved = bool(decision.get("approval_result"))
            else:
                # 带其它字段的 dict 默认视为批准，保留说明
                approved = True
            reason = decision.get("reason") or decision.get("comment") or decision.get("message") or ""
            return approved, str(reason)
        if decision is None:
            return False, ""
        return bool(decision), ""

    def _make_tool_node_handler(self, node_spec: NodeSpec):
        """
        创建 langgraph.prebuilt.ToolNode 包装的节点处理器。

        ToolNode 工作方式：
        - 从 state["messages"] 中提取最后一条 AIMessage 的 tool_calls
        - 对每个 tool_call 查找对应工具并执行
        - 返回 {"messages": [ToolMessage, ...]}（仅增量 delta）

        config 支持的字段：
        - tools: list[str] — 工具名列表（从 tool_classes 查找）
        - handle_tool_errors: bool|str — 错误处理策略
        - messages_key: str — state 中消息字段名，默认 "messages"
        """
        tool_names: list[str] = node_spec.config.get("tools", [])
        executor = self.executor

        async def _fallback(state: WorkflowState, *, writer=None, runtime=None):
            """未配置/找不到工具时的回退：走标准 NodeExecutor 路径"""
            status = state.get("workflow_status", "")
            if status in TERMINAL_STATUSES:
                raise WorkflowHalted(status, (state.get("metadata", {}) or {}).get("error", ""))
            return await executor.execute_node(node_spec, state, writer=writer)

        if not tool_names or not self.tool_classes:
            logger.warning(
                "ToolNode requested for '%s' but no tool_classes configured, falling back",
                node_spec.id,
            )
            return _fallback

        tools = []
        for name in tool_names:
            if name in self.tool_classes:
                tools.append(self.tool_classes[name])
            else:
                logger.warning("ToolNode: tool '%s' not found in tool_classes, skipping", name)

        if not tools:
            logger.warning("ToolNode for '%s': no valid tools found", node_spec.id)
            return _fallback

        handle_errors = node_spec.config.get("handle_tool_errors", True)
        messages_key = node_spec.config.get("messages_key", "messages")
        tool_node = ToolNode(
            tools,
            name=node_spec.id,
            handle_tool_errors=handle_errors,
            messages_key=messages_key,
        )

        logger.info(
            "ToolNode created for '%s': tools=%s messages_key=%s",
            node_spec.id, tool_names, messages_key,
        )

        async def _tool_node_handler(
            state: WorkflowState,
            *,
            writer: Optional[StreamWriter] = None,
            runtime: Any = None,
        ):
            """ToolNode 包装器：只返回 messages 增量，真实异常向上传播。"""
            status = state.get("workflow_status", "")
            if status in TERMINAL_STATUSES:
                raise WorkflowHalted(status, (state.get("metadata", {}) or {}).get("error", ""))
            try:
                result = await tool_node.ainvoke(dict(state))
            except NodeExecutionError:
                raise
            except Exception as e:
                logger.exception("ToolNode execution failed for '%s': %s", node_spec.id, e)
                raise NodeExecutionError(node_spec.id, NodeType.TOOL.value, e) from e
            if isinstance(result, dict):
                return {"messages": list(result.get(messages_key, []) or [])}
            return {}

        return _tool_node_handler

    # ═══════════════════════════════════════
    # 内部: 边处理器
    # ═══════════════════════════════════════

    def _add_direct_edge(self, builder: StateGraph, edge: EdgeSpec) -> None:
        """添加直接边"""
        target = edge.target if edge.target else END
        builder.add_edge(edge.source, target)

    def _add_conditional_edges_for_source(
        self,
        builder: StateGraph,
        source_id: str,
        cond_edges: list[EdgeSpec],
        direct_edges: list[EdgeSpec],
    ) -> None:
        """
        为一个 source 节点的所有条件边构建路由。

        LangGraph 限制：每个 source 只能调用一次 add_conditional_edges。
        因此需要把同一个 source 的所有条件逻辑合并到一个路由函数中。

        路由逻辑：
        - 评估第一个条件边的表达式（通过 state.metadata.condition_results[node_id]）
        - 为真 → 走对应 target（如果设置了 then，先走 then 再走 target）
        - 为假 → 走默认（第一条直接边或 END）
        - 多条件边：按顺序评估，命中即返回

        支持 EdgeSpec.then：
        - then="X" 且 target="Y" → 条件满足时 router 返回 X，并添加 X→Y 直连边
        """
        default_target = direct_edges[0].target if direct_edges else END

        # 为所有设置了 then 的边添加 then→target 直连边
        for ce in cond_edges:
            if ce.then and ce.target:
                builder.add_edge(ce.then, ce.target)
                logger.debug("then= edge: %s → %s → %s", ce.source, ce.then, ce.target)

        if len(cond_edges) == 1:
            target = cond_edges[0].target
            then_node = cond_edges[0].then

            def _single_router(state: WorkflowState) -> str:
                cond_results = state.get("metadata", {}).get("condition_results", {})
                result = cond_results.get(source_id, False)
                if result:
                    return then_node if then_node else target
                return default_target

            _single_router.__name__ = f"_router_{source_id}"
            builder.add_conditional_edges(source_id, _single_router)
        else:
            def _multi_router(state: WorkflowState) -> str:
                cond_results = state.get("metadata", {}).get("condition_results", {})
                for ce in cond_edges:
                    val = cond_results.get(source_id, False)
                    result = val if ce.condition == "true" else not val
                    if result:
                        return ce.then if ce.then else ce.target
                return default_target

            _multi_router.__name__ = f"_router_{source_id}"
            builder.add_conditional_edges(source_id, _multi_router)

    def _add_send_edge(
        self,
        builder: StateGraph,
        edge: EdgeSpec,
        spec: WorkflowSpec,
    ) -> None:
        """
        添加动态并行分发边（Send）。

        Send 边的工作原理：
        - 从 state 中按 items_expr 提取列表
        - 为列表每一项创建 Send(send_node, {item_key: item})
        - LangGraph 自动并行执行所有分支
        """
        send_node = edge.send_node
        if not send_node:
            logger.warning("Send edge from '%s' has no send_node, skipping", edge.source)
            return

        items_expr = edge.items_expr or "state.items"

        def _send_router(state: WorkflowState):
            """根据 items_expr 从 state 提取列表，返回 Send 列表"""
            items = _eval_items_expr(items_expr, state)
            if not isinstance(items, list):
                logger.warning("Send edge: items_expr '%s' did not return a list, got %s", items_expr, type(items))
                return [send_node]  # 兜底：作为普通边

            sends = [Send(send_node, {"item": item}) for item in items]
            logger.debug("Send edge: fanning out %d items to node '%s'", len(sends), send_node)
            return sends

        _send_router.__name__ = f"_send_{edge.source}"
        builder.add_conditional_edges(edge.source, _send_router)

    # ═══════════════════════════════════════
    # 内部: Stream chunk 分发
    # ═══════════════════════════════════════

    @staticmethod
    def _unpack_chunk(chunk: Any) -> tuple[str, Any, tuple, Any]:
        """规整 chunk 形态 → (part_type, data, ns, raw_part)

        支持：
        1. 单 mode (stream_mode 是字符串): chunk 是 StreamPart dict
           {"type": "values"|"updates"|..., "ns": [...], "data": ...}
        2. 多 mode (stream_mode 是序列): LangGraph v2 同样返回 dict（带 type）；
           tuple (mode_name, data) 形态兼容保留
        """
        if isinstance(chunk, tuple) and len(chunk) == 2:
            mode, data = chunk
            return str(mode), data, (), None
        if isinstance(chunk, dict):
            return str(chunk.get("type", "")), chunk.get("data"), chunk.get("ns", ()) or (), chunk
        return "", None, (), None

    def _dispatch_stream_chunk(
        self,
        chunk: Any,
        task_id: str,
        state: dict[str, Any],
        stream_mode: Any = None,
    ):
        """将 LangGraph v2 流式 chunk 分发为统一事件格式"""
        part_type, data, ns, _part = self._unpack_chunk(chunk)
        if not part_type:
            logger.debug("Unknown stream chunk format: %s", type(chunk))
            return
        yield from self._dispatch_single_part(part_type, data, task_id, state, ns=ns)

    def _dispatch_single_part(
        self,
        part_type: str,
        data: Any,
        task_id: str,
        state: dict[str, Any],
        ns: tuple = (),
    ):
        """
        分发单个 stream part。

        映射关系:
        - values     → state_updated (完整状态快照，本地镜像整体刷新)
        - updates    → node_completed (节点增量更新，本地镜像按 reducer 合并)
        - messages   → token_stream (LLM token 流)
        - custom     → custom_stream (StreamWriter 写入)
        - checkpoints → checkpoint_created
        - tasks      → task_lifecycle
        - debug      → debug_info
        """
        if part_type == "values":
            if isinstance(data, dict):
                state.update(data)
            yield {
                "event": "state_updated",
                "task_id": task_id,
                "state": dict(state) if isinstance(state, dict) else data,
                "ns": ns,
            }

        elif part_type == "updates":
            if isinstance(data, dict):
                for node_id, update in data.items():
                    # 中断写入由 _consume_v2 统一处理为 interrupted 事件
                    if node_id == "__interrupt__":
                        continue
                    if isinstance(update, dict):
                        # 按 reducer 语义合并本地镜像（追加 / 累加 / 深合并）
                        apply_state_delta(state, update)
                    yield {
                        "event": "node_completed",
                        "node_id": node_id,
                        "update": update,
                        "task_id": task_id,
                        "ns": ns,
                    }

        elif part_type == "messages":
            message = data[0] if isinstance(data, tuple) and len(data) > 0 else None
            metadata = data[1] if isinstance(data, tuple) and len(data) > 1 else {}
            yield {
                "event": "token_stream",
                "message": message,
                "metadata": metadata,
                "task_id": task_id,
                "ns": ns,
            }

        elif part_type == "custom":
            yield {
                "event": "custom_stream",
                "data": data,
                "task_id": task_id,
                "ns": ns,
            }

        elif part_type == "checkpoints":
            yield {
                "event": "checkpoint_created",
                "data": data,
                "task_id": task_id,
                "ns": ns,
            }

        elif part_type == "tasks":
            yield {
                "event": "task_lifecycle",
                "data": data,
                "task_id": task_id,
                "ns": ns,
            }

        elif part_type == "debug":
            yield {
                "event": "debug_info",
                "data": data,
                "task_id": task_id,
                "ns": ns,
            }

    async def _save_checkpoint(self, task_id: str, state: WorkflowState) -> None:
        """将当前 state 写入 CheckpointManager（轻量快照兼容路径）"""
        if not self.checkpoint_mgr:
            return
        try:
            lightweight = workflow_state_to_lightweight(state)
            await self.checkpoint_mgr.state_manager.save(task_id, lightweight)
            await self.checkpoint_mgr.save_checkpoint(task_id)
        except Exception as e:
            logger.warning("Checkpoint save failed for task %s: %s", task_id, e)

    # ═══════════════════════════════════════
    # CompiledStateGraph API 暴露（Phase 3.7）
    # ═══════════════════════════════════════

    async def ainvoke(
        self,
        graph: CompiledStateGraph,
        initial_state: WorkflowState | LightweightState | dict[str, Any],
        task_id: str,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        同步式异步执行 graph 到完成，返回最终 state。

        对应 LangGraph CompiledStateGraph.ainvoke()。
        若命中 interrupt()（无 checkpointer 或审批节点），返回带
        workflow_status="waiting_approval" 的 state，不抛异常。
        """
        state = self._to_workflow_dict(initial_state)
        state["task_id"] = task_id
        state["workflow_status"] = "running"

        run_config = self._thread_config(task_id, config)

        await self._publish(EventType.TASK_STARTED, task_id, {"invoke_mode": "ainvoke"})

        try:
            result = await graph.ainvoke(dict(state), run_config)
        except NodeExecutionError as e:
            logger.exception("ainvoke failed for task %s: %s", task_id, e)
            await self._publish(EventType.TASK_FAILED, task_id, {"error": str(e)})
            raise
        except Exception as e:
            logger.exception("ainvoke failed for task %s", task_id)
            await self._publish(EventType.TASK_FAILED, task_id, {"error": str(e)})
            raise

        result = dict(result)

        # 命中中断：ainvoke 返回 {"__interrupt__": [Interrupt, ...]}
        if "__interrupt__" in result:
            ints = result.pop("__interrupt__")
            info = self._interrupt_info(ints)
            state = dict(result)
            self._apply_interrupt_state(state, info)
            state["interrupt"] = {k: v for k, v in info.items() if k != "approval_delta"}
            await self._publish(EventType.TASK_PAUSED, task_id, {
                "reason": "human_approval",
                "node_id": info.get("node_id", ""),
            })
            return state

        result["workflow_status"] = "completed"
        await self._publish(EventType.TASK_COMPLETED, task_id, {
            "final_node": result.get("current_node", ""),
        })
        return result

    async def aget_state(self, task_id: str) -> LightweightState | None:
        """
        获取任务的当前状态快照。

        优先级：
        1. 既有 CheckpointManager 最新快照
        2. 原生 CheckpointerAdapter 最新 checkpoint 的 channel_values
        3. None
        """
        if self.checkpoint_mgr:
            try:
                latest = await self.checkpoint_mgr.load_latest(task_id)
                if latest:
                    return latest
            except Exception as e:
                logger.warning("aget_state failed for task %s: %s", task_id, e)

        if self.checkpointer_adapter is not None:
            try:
                tup = await self.checkpointer_adapter.aget_tuple({
                    "configurable": {"thread_id": task_id},
                })
                if tup is not None:
                    values = (tup.checkpoint or {}).get("channel_values", {}) or {}
                    if values:
                        return LightweightState.from_dict(dict(values))
            except Exception as e:
                logger.warning("aget_state(native) failed for task %s: %s", task_id, e)

        return None

    async def aupdate_state(
        self,
        task_id: str,
        values: dict[str, Any],
    ) -> bool:
        """
        更新任务的状态（轻量快照路径）。

        需要 CheckpointManager；原生 checkpointer 路径请直接调用
        `graph.aupdate_state(run_config, values)`。
        """
        if not self.checkpoint_mgr:
            logger.warning("aupdate_state: no CheckpointManager configured")
            return False

        try:
            current = await self.checkpoint_mgr.load_latest(task_id)
            if current:
                current_dict = current.to_dict()
                current_dict.update(values)
                await self.checkpoint_mgr.state_manager.save(
                    task_id,
                    LightweightState.from_dict(current_dict),
                )
            else:
                ls = LightweightState(task_id=task_id, **values)
                await self.checkpoint_mgr.state_manager.save(task_id, ls)

            await self.checkpoint_mgr.save_checkpoint(task_id)
            logger.info("aupdate_state: task %s updated with %d fields", task_id, len(values))
            return True
        except Exception as e:
            logger.exception("aupdate_state failed for task %s: %s", task_id, e)
            return False

    async def aget_state_history(
        self,
        task_id: str,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """
        获取任务的 checkpoint 历史。

        优先 CheckpointManager；没有时退回原生 CheckpointerAdapter.alist()。
        """
        if self.checkpoint_mgr:
            try:
                cps = await self.checkpoint_mgr.list_checkpoints(task_id, limit=limit)
                result = []
                for cp in cps:
                    result.append({
                        "checkpoint_id": getattr(cp, "checkpoint_id", ""),
                        "created_at": str(getattr(cp, "created_at", "")),
                        "state_snapshot": getattr(cp, "state_snapshot", {}),
                    })
                return result
            except Exception as e:
                logger.warning("aget_state_history failed for task %s: %s", task_id, e)

        if self.checkpointer_adapter is not None:
            try:
                result = []
                async for tup in self.checkpointer_adapter.alist(
                    {"configurable": {"thread_id": task_id}}, limit=limit,
                ):
                    checkpoint = tup.checkpoint or {}
                    result.append({
                        "checkpoint_id": checkpoint.get("id", ""),
                        "created_at": str(checkpoint.get("ts", "")),
                        "state_snapshot": dict(checkpoint.get("channel_values", {}) or {}),
                        "metadata": dict(tup.metadata or {}),
                    })
                return result
            except Exception as e:
                logger.warning("aget_state_history(native) failed for task %s: %s", task_id, e)

        return []

    # ═══════════════════════════════════════
    # Quick API: 一步构建并执行
    # ═══════════════════════════════════════

    async def run_workflow(
        self,
        spec: WorkflowSpec,
        task_id: str,
        initial_state: WorkflowState | LightweightState | None = None,
        goal: str = "",
        project_id: str = "",
        *,
        stream_mode: StreamMode | Sequence[StreamMode] | None = None,
        context: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """
        一步式 API：build + astream。

        Args:
            spec: 工作流定义
            task_id: 任务 ID
            initial_state: 可选初始状态
            goal: 任务目标
            project_id: 项目 ID
            stream_mode: LangGraph stream_mode（可选）
            context: LangGraph runtime context（可选）

        Yields:
            执行事件流
        """
        state = initial_state or create_default_state(
            task_id=task_id,
            project_id=project_id,
            goal=goal,
        )
        graph = self.build(spec)
        async for event in self.astream(
            graph, state, task_id,
            stream_mode=stream_mode, context=context,
        ):
            yield event


# ═══════════════════════════════════════════
# 内部: 表达式求值辅助
# ═══════════════════════════════════════════

def _eval_items_expr(expr: str, state: WorkflowState) -> Any:
    """
    安全求值 items 表达式。

    支持的语法：
    - "state.items" → state["items"]
    - "state.metadata.files" → state["metadata"]["files"]
    - "[]" → 空列表

    安全限制：只支持字典访问链，不执行任意代码。
    """
    expr = expr.strip()
    if not expr or expr == "[]":
        return []

    if expr.startswith("state."):
        path = expr[6:].split(".")
        current = state
        for key in path:
            if isinstance(current, dict):
                current = current.get(key, [])
            else:
                return []
        return current if isinstance(current, list) else []

    return []


# ═══════════════════════════════════════════
# 全局默认实例
# ═══════════════════════════════════════════

default_adapter = LangGraphAdapter()
