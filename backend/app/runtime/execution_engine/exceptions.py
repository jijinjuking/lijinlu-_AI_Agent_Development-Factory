"""
Execution Engine 控制流异常

- NodeExecutionError: 节点执行抛出的真实异常包装（带 node_id / 原始异常），
  由 NodeExecutor 向上抛出，Adapter 统一落 error 状态与事件。
- WorkflowHalted     : 图进入 rejected / failed 终态后，后续节点入口抛出，
  用于立即停止图执行（不当作错误处理）。
"""
from __future__ import annotations


class NodeExecutionError(RuntimeError):
    """节点执行失败（保留原始异常类型与消息）。

    state_delta: 节点在抛错前已产生、但无法通过正常返回值交给 reducer 的
    状态增量（例如验收节点最后一次尝试的失败摘要）。Adapter 捕获后先把它
    合并进本地 state 镜像，再产出 error 事件，保证落库状态与错误信息一致。
    """

    def __init__(
        self,
        node_id: str,
        node_type: str,
        cause: BaseException,
        *,
        state_delta: dict | None = None,
    ):
        self.node_id = node_id
        self.node_type = node_type
        self.cause = cause
        self.state_delta = state_delta
        cause_msg = str(cause).strip()
        cause_name = type(cause).__name__
        detail = f"{cause_name}: {cause_msg}" if cause_msg else cause_name
        super().__init__(f"node '{node_id}' ({node_type}) failed: {detail}")
        self.error_type = cause_name


class WorkflowHalted(BaseException):
    """工作流已进入终态（rejected / failed），停止继续执行。

    继承 BaseException 以免被普通 `except Exception` 误吞。
    """

    def __init__(self, status: str, reason: str = ""):
        self.status = status
        self.reason = reason
        super().__init__(f"workflow halted: status={status} reason={reason}")
