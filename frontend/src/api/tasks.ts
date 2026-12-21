// ============================================================
// api/tasks.ts — Task 数据请求（Kanban 看板后端对接）
// ============================================================

import { http } from './http';
import type { KanbanColumn, KanbanColumnType } from '../types/agent';

/** Task — 后端返回的完整任务对象 */
export interface Task {
  id: string;
  title: string;
  name?: string;
  goal_description?: string;
  agentId?: string;
  agentName?: string;
  status: string;
  kanban_column?: string;
  priority: string;
  createdAt: string;
  updatedAt?: string;
  startedAt?: string;
  completedAt?: string;
  duration?: number;
  tokenUsage?: number;
  cost?: number;
  tags: string[];
  workflow_graph?: any;
  /** 验收结果（state_json.metadata.verification，存在验收用例且执行过才有） */
  verification?: {
    passed: boolean;
    attempts?: number;
    total?: number;
    failed?: number;
    report?: string;
  } | null;
  /** 真实 DB 状态（status 字段是看板列名，不是原始状态） */
  rawStatus?: string;
  /** 审批上下文（waiting_approval 时非空） */
  approval?: {
    needed: boolean;
    node_id: string;
    message: string;
    result?: boolean | null;
  } | null;
}

/** 获取任务列表 */
export async function fetchTaskList(): Promise<Task[]> {
  return http.get<Task[]>('/tasks');
}

/** 获取单个 Task 详情 */
export async function fetchTaskDetail(id: string): Promise<Task> {
  return http.get<Task>(`/tasks/${id}`);
}

// ── 兼容旧 API ──
/** @deprecated 使用 fetchTaskList 替代 */
export async function fetchTasks(): Promise<Task[]> {
  return fetchTaskList();
}

/** 获取 Kanban 看板数据（5 列 + tasks）
 * 后端可能返回 array 或 dict，这里统一规范化为 KanbanColumn[] */
export async function fetchKanbanBoard(): Promise<KanbanColumn[]> {
  const raw = await http.get<KanbanColumn[] | Record<string, KanbanColumn>>('/tasks/kanban');

  // 如果后端返回数组，直接用
  if (Array.isArray(raw)) return raw;

  // 如果后端返回 {todo:{...}, in_progress:{...}, ...}，转为数组
  const ORDER: KanbanColumnType[] = ['todo', 'in_progress', 'review', 'done', 'failed'];
  return ORDER.map((key) => {
    const col = (raw as Record<string, KanbanColumn>)[key];
    return col ?? { id: `col-${key}`, type: key, title: key, tasks: [] };
  });
}

/** 创建 Task */
export async function createTask(body: {
  name: string;
  goal_description?: string;
  title?: string;
  agent_id?: string;
  priority?: string;
  tags?: string[];
}): Promise<any> {
  return http.post<any>('/tasks', body);
}

/** 更新 Task（字段与后端 TaskUpdate 对齐） */
export async function updateTask(id: string, body: Partial<{
  name: string;
  title: string;
  goal_description: string;
  status: string;
  kanban_column: string;
  priority: string;
  tags: string[];
  agent_id: string | null;
  agent_name: string | null;
}>): Promise<any> {
  return http.put<any>(`/tasks/${id}`, body);
}

/** 删除 Task */
export async function deleteTask(id: string): Promise<void> {
  return http.delete<void>(`/tasks/${id}`);
}

/** 执行任务（requireApproval=true 时在 Agent 回复后插入人工审批节点，任务进入 waiting_approval） */
export async function executeTask(
  id: string,
  options?: { requireApproval?: boolean; approvalMessage?: string },
): Promise<{ status: string; task_id: string }> {
  const body = options
    ? {
        require_approval: !!options.requireApproval,
        approval_message: options.approvalMessage || undefined,
      }
    : undefined;
  return http.post<{ status: string; task_id: string }>(`/tasks/${id}/execute`, body);
}

/** 批准等待审批的任务：waiting_approval → 继续执行 → completed */
export async function approveTask(
  id: string,
  reason?: string,
): Promise<{ status: string; task_id: string }> {
  return http.post<{ status: string; task_id: string }>(`/tasks/${id}/approve`, {
    reason: reason || '',
  });
}

/** 拒绝等待审批的任务：waiting_approval → cancelled（看板 failed 列） */
export async function rejectTask(
  id: string,
  reason?: string,
): Promise<{ status: string; task_id: string }> {
  return http.post<{ status: string; task_id: string }>(`/tasks/${id}/reject`, {
    reason: reason || '',
  });
}

/** 取消正在执行的任务 */
export async function cancelTask(id: string): Promise<{ status: string; task_id: string }> {
  return http.post<{ status: string; task_id: string }>(`/tasks/${id}/cancel`);
}

/** 获取当前正在运行的任务列表 */
export interface TaskExecutions {
  active_count: number;
  max_concurrent: number;
  task_ids: string[];
}
export async function fetchExecutions(): Promise<TaskExecutions> {
  return http.get<TaskExecutions>('/tasks/executions');
}
