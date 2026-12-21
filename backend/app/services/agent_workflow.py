"""
Agent → WorkflowSpec 桥接（P3）

把「Agent + Task」翻译成可在 LangGraph 上执行的 WorkflowSpec：

  无审批：start → think(LLM, auto_tools) → check_tools(CONDITION)
                     ├─ true  → act(动态 TOOL) → respond(LLM)
                     └─ false ──────────────────┐
                                                ▼
                                 evaluate(EVALUATION) → end

  带审批（require_approval=True）：
      check_tools 的两个分支 / respond 都汇入 approval(HUMAN_APPROVAL)
      ├─ approved → evaluate → end
      └─ rejected → WorkflowHalted("rejected") 终止（不发 TASK_FAILED）

约定：
- check_tools 的条件表达式读取「最近一条 assistant 消息是否带 tool_calls」
  （NodeExecutor._evaluate_expression 的 eval 沙箱支持属性链 + len）
- evaluate 节点由 NodeExecutor 调 SelfEvaluator 并落 evaluation_records；
  TaskFinalizer 若发现 state 已有评估结果就复用之，避免重复评估
- 所有节点只返回 delta，由 LangGraph reducer 合并
"""
from __future__ import annotations

import logging
from typing import Any

from app.config import settings
from app.runtime.execution_engine.workflow_schema import (
    EdgeSpec,
    NodeSpec,
    NodeType,
    WorkflowSpec,
)

logger = logging.getLogger("ai_runtime_os.agent_workflow")

# NodeExecutor._evaluate_expression 的沙箱支持 `state.<字段>`（dict→StateProxy）与
# 内置 len；`state.messages[-1]` 是普通 dict，可直接调 .get()
CHECK_TOOLS_EXPR = 'len(state.messages[-1].get("tool_calls") or []) > 0'
TOOL_INSTRUCTION = (
    "\n\n你拥有工具调用能力。在需要获取外部数据、执行代码或操作文件时使用工具。"
    "收到工具结果后分析并继续推进任务。"
)


async def build_agent_system_prompt(task: Any, agent: Any, include_tools: bool = True) -> str:
    """与旧 AgentExecutor._build_messages 对齐的系统提示词组装。"""
    from app.prompts import get_effective_prompt

    system_msg = get_effective_prompt(agent.role, agent.system_prompt)
    system_msg += f"\n\n你的名称是 {agent.name}，角色是 {agent.role}。"
    if include_tools:
        system_msg += TOOL_INSTRUCTION

    # Context Engine 注入（失败不影响主流程，对齐旧行为）
    try:
        from app.runtime.context_engine import context_engine

        task_desc = task.goal_description or task.name or getattr(task, "title", "") or ""
        if task_desc:
            ctx_result = await context_engine.build(
                query=task_desc,
                project_id=str(task.project_id) if getattr(task, "project_id", None) else "",
                token_budget=2000,
                use_cache=True,
            )
            if getattr(ctx_result, "context", ""):
                system_msg += f"\n\n## 相关上下文\n{ctx_result.context}"
    except Exception:
        pass
    return system_msg


def build_agent_initial_messages(task: Any, agent: Any) -> list[dict[str, Any]]:
    """首条 user 消息（与旧 AgentExecutor._build_messages 对齐）。"""
    from app.prompts import get_role_prompt

    role_info = get_role_prompt(agent.role)
    task_prefix = role_info.get("task_prefix", "")
    task_msg = f"{task_prefix}\n\n任务名称: {task.name}".strip()
    if task.goal_description:
        task_msg += f"\n任务描述: {task.goal_description}"
    return [{"role": "user", "content": task_msg}]


async def build_agent_workflow_spec(
    agent: Any,
    task: Any,
    *,
    require_approval: bool = False,
    acceptance_cases: list[dict[str, Any]] | None = None,
    verification_max_attempts: int = 3,
    verifier_model: str | None = None,
    verifier_prompt: str | None = None,
) -> WorkflowSpec:
    """构造 Agent 任务的 WorkflowSpec。

    当任务带验收用例（acceptance_cases，来自 task.state_json.metadata）时，
    在评估节点之前插入「验收闭环」：

        verify(VERIFICATION：沙箱真实执行 + 断言)
          ├─ 通过 → [approval] → evaluate → end
          └─ 失败 → fix(LLM，按结构化失败报告改代码) → verify（最多 max_attempts 次）

    fix 节点是「验证 AI」：`verifier_model` 传入时用它（通常来自 role=verifier 的
    验证员 Agent 绑定的模型，如 gpt-6），否则回退到任务 Agent 自己的模型；
    提示词优先用验证员 Agent 的自定义 system_prompt，否则用 verifier 角色默认提示词。

    没有验收用例时不加 verify 节点，工作流与旧版完全一致。
    """
    model = (getattr(agent, "model", "") or "").strip() or settings.default_llm_model
    # 验证 AI 的模型 / 提示词：优先使用验证员 Agent 的绑定；缺省回退到任务 Agent 与角色默认提示词
    fix_model = (verifier_model or "").strip() or model
    from app.prompts import get_effective_prompt
    fix_prompt = get_effective_prompt("verifier", verifier_prompt)
    system_prompt = await build_agent_system_prompt(task, agent, include_tools=True)
    approval_message = "Agent 已完成分析与工具调用，是否继续评估并提交结果？"
    if require_approval:
        approval_message = (
            getattr(task, "_approval_message", "")
            or approval_message
        )

    if acceptance_cases is None:
        st = getattr(task, "state_json", None)
        st = st if isinstance(st, dict) else {}
        meta = st.get("metadata") if isinstance(st.get("metadata"), dict) else {}
        acceptance_cases = meta.get("acceptance_cases")

    nodes: list[NodeSpec] = [
        NodeSpec(id="start", type=NodeType.START, label="开始"),
        NodeSpec(
            id="think",
            type=NodeType.LLM,
            label="分析任务",
            config={
                "system_prompt": system_prompt,
                "model": model,
                "temperature": 0.7,
                "max_tokens": 4096,
                "auto_tools": True,
            },
        ),
        NodeSpec(
            id="check_tools",
            type=NodeType.CONDITION,
            label="是否需要调用工具",
            config={"expression": CHECK_TOOLS_EXPR},
        ),
        NodeSpec(
            id="act",
            type=NodeType.TOOL,
            label="执行工具",
            config={"dynamic": True, "permission_level": "normal"},
        ),
        NodeSpec(
            id="respond",
            type=NodeType.LLM,
            label="整理回答",
            config={
                "system_prompt": system_prompt,
                "model": model,
                "temperature": 0.7,
                "max_tokens": 4096,
            },
        ),
    ]

    edges: list[EdgeSpec] = [
        EdgeSpec(source="start", target="think"),
        EdgeSpec(source="think", target="check_tools"),
        # 条件为真走 act；条件为假走默认直连边（CONDition 的 default_target）
        EdgeSpec(source="check_tools", target="act", condition="true"),
        EdgeSpec(source="act", target="respond"),
    ]
    nodes.append(
        NodeSpec(
            id="evaluate",
            type=NodeType.EVALUATION,
            label="自动评估",
            config={"scope": "task"},
        )
    )
    nodes.append(NodeSpec(id="end", type=NodeType.END, label="结束"))

    has_verification = bool(acceptance_cases)

    if has_verification:
        # 验收闭环：verify（沙箱真实执行）→ verify_ok（条件）→ 通过走后续 / 失败走 fix
        nodes.append(
            NodeSpec(
                id="verify",
                type=NodeType.VERIFICATION,
                label="执行验收",
                config={
                    "language": "python",
                    "cases": acceptance_cases,
                    "max_attempts": int(verification_max_attempts or 3),
                    "timeout_sec": 10,
                    "smoke": True,
                    "bounded_retry": True,
                },
            )
        )
        nodes.append(
            NodeSpec(
                id="verify_ok",
                type=NodeType.CONDITION,
                label="验收是否通过",
                config={
                    "expression": "state.metadata.verification.passed == True",
                    "bounded_retry": True,
                },
            )
        )
        nodes.append(
            NodeSpec(
                id="fix",
                type=NodeType.LLM,
                label="按失败报告修正代码",
                config={
                    "system_prompt": fix_prompt,
                    "model": fix_model,
                    "temperature": 0.1,
                    "max_tokens": 4096,
                    "bounded_retry": True,
                },
            )
        )

    if require_approval:
        nodes.append(
            NodeSpec(
                id="approval",
                type=NodeType.HUMAN_APPROVAL,
                label="人工审批",
                config={"message": approval_message, "timeout_seconds": 3600},
            )
        )

    if has_verification:
        # 工具分支与无工具分支都汇入 verify
        edges.extend([
            EdgeSpec(source="check_tools", target="verify"),   # 默认（无工具）
            EdgeSpec(source="respond", target="verify"),
            EdgeSpec(source="verify", target="verify_ok"),
            # 验收通过 → 后续节点；失败 → fix 修正后再验
            EdgeSpec(
                source="verify_ok",
                target="approval" if require_approval else "evaluate",
                condition="true",
            ),
            EdgeSpec(source="verify_ok", target="fix"),
            EdgeSpec(source="fix", target="verify"),
        ])
        if require_approval:
            edges.append(EdgeSpec(source="approval", target="evaluate"))
    elif require_approval:
        edges.extend([
            EdgeSpec(source="check_tools", target="approval"),   # 默认（无工具）
            EdgeSpec(source="respond", target="approval"),
            EdgeSpec(source="approval", target="evaluate"),
        ])
    else:
        edges.extend([
            EdgeSpec(source="check_tools", target="evaluate"),   # 默认（无工具）
            EdgeSpec(source="respond", target="evaluate"),
        ])
    edges.append(EdgeSpec(source="evaluate", target="end"))

    spec = WorkflowSpec(
        name=f"agent-{getattr(agent, 'role', 'agent')}-{str(getattr(task, 'id', ''))[:8]}",
        description="Agent 任务自动生成工作流（P3 统一入口）",
        nodes=nodes,
        edges=edges,
    )
    logger.info(
        "Agent workflow built: task=%s agent=%s nodes=%d require_approval=%s verification=%s model=%s",
        getattr(task, "id", ""), getattr(agent, "name", ""),
        len(spec.nodes), require_approval, has_verification, model,
    )
    return spec
