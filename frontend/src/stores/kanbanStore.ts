// ============================================================
// Kanban Board 状态管理 (Zustand)
// ============================================================

import { create } from 'zustand';
import type { KanbanColumn, KanbanTask, KanbanColumnType } from '../types/agent';
import {
  fetchKanbanBoard,
  createTask as apiCreateTask,
  updateTask as apiUpdateTask,
  deleteTask as apiDeleteTask,
  executeTask as apiExecuteTask,
  cancelTask as apiCancelTask,
  approveTask as apiApproveTask,
  rejectTask as apiRejectTask,
} from '../api/tasks';

// ── camelCase (KanbanTask) → snake_case (API body) ──
function toSnakeCase(updates: Partial<KanbanTask>): Record<string, unknown> {
  const mapping: Record<string, string> = {
    agentId: 'agent_id',
    agentName: 'agent_name',
    kanbanColumn: 'kanban_column',
    createdAt: 'created_at',
    startedAt: 'started_at',
    completedAt: 'completed_at',
    tokenUsage: 'token_usage',
  };
  const result: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(updates)) {
    const snakeKey = mapping[key] || key;
    if (value !== undefined) {
      result[snakeKey] = value;
    }
  }
  return result;
}

interface KanbanState {
  columns: KanbanColumn[];
  isLoading: boolean;

  // 操作
  loadData: () => Promise<void>;
  moveTask: (taskId: string, fromCol: KanbanColumnType, toCol: KanbanColumnType, index: number) => void;
  updateTask: (taskId: string, updates: Partial<KanbanTask>) => void;
  addTask: (task: KanbanTask, columnType: KanbanColumnType) => void;
  removeTask: (taskId: string, columnType: KanbanColumnType) => void;
  executeTask: (taskId: string, options?: { requireApproval?: boolean; approvalMessage?: string }) => Promise<void>;
  cancelTask: (taskId: string) => Promise<void>;
  /** 批准等待审批的任务：waiting_approval → 继续执行 → completed */
  approveTask: (taskId: string, reason?: string) => Promise<void>;
  /** 拒绝等待审批的任务：waiting_approval → failed 列 */
  rejectTask: (taskId: string, reason?: string) => Promise<void>;

  // SSE 事件处理
  handleSSEEvent: (eventType: string, data: Record<string, unknown>) => void;
}

/** 把任务从当前所在列搬到目标列（同列则就地更新）；用于审批/终态/取消等局部更新 */
function moveTaskToColumn(
  state: Pick<KanbanState, 'columns'>,
  taskId: string,
  toCol: KanbanColumnType,
  patch: Partial<KanbanTask> = {},
): Pick<KanbanState, 'columns'> {
  let moved: KanbanTask | null = null;
  const stripped = state.columns.map((col) => {
    const idx = col.tasks.findIndex((t) => t.id === taskId);
    if (idx === -1) return col;
    const tasks = [...col.tasks];
    const [task] = tasks.splice(idx, 1);
    moved = { ...task, ...patch };
    return { ...col, tasks };
  });
  if (!moved) {
    // 任务不在看板里（如从列表页触发）：不改动看板
    return { columns: state.columns };
  }
  const target = stripped.find((c) => c.type === toCol);
  if (!target) {
    // 目标列不存在：原列先移除，保证状态不残留
    return { columns: stripped };
  }
  return {
    columns: stripped.map((col) =>
      col.type === toCol ? { ...col, tasks: [moved as KanbanTask, ...col.tasks] } : col,
    ),
  };
}

export const useKanbanStore = create<KanbanState>((set) => ({
  columns: [],
  isLoading: false,

  loadData: async () => {
    set({ isLoading: true });
    try {
      const data = await fetchKanbanBoard();
      set({ columns: data, isLoading: false });
    } catch (e) {
      console.error('Failed to load kanban data:', e);
      set({ isLoading: false });
    }
  },

  moveTask: (taskId, fromCol, toCol, toIndex) => {
    set((state) => {
      const newColumns = state.columns.map((col) => ({ ...col, tasks: [...col.tasks] }));
      const fromColumn = newColumns.find((c) => c.type === fromCol);
      const toColumn = newColumns.find((c) => c.type === toCol);
      if (!fromColumn || !toColumn) return state;

      const taskIndex = fromColumn.tasks.findIndex((t) => t.id === taskId);
      if (taskIndex === -1) return state;

      const [task] = fromColumn.tasks.splice(taskIndex, 1);
      const updatedTask: KanbanTask = { ...task, status: toCol };
      toColumn.tasks.splice(toIndex, 0, updatedTask);

      // 同步到后端
      apiUpdateTask(taskId, { kanban_column: toCol }).catch(console.error);

      return { columns: newColumns };
    });
  },

  updateTask: (taskId, updates) => {
    set((state) => ({
      columns: state.columns.map((col) => ({
        ...col,
        tasks: col.tasks.map((t) => (t.id === taskId ? { ...t, ...updates } : t)),
      })),
    }));
    // 转换 camelCase → snake_case 再发 API
    apiUpdateTask(taskId, toSnakeCase(updates) as Parameters<typeof apiUpdateTask>[1]).catch(console.error);
  },

  addTask: (task, columnType) => {
    // 乐观更新本地 + 异步持久化到后端
    set((state) => ({
      columns: state.columns.map((col) =>
        col.type === columnType ? { ...col, tasks: [...col.tasks, task] } : col,
      ),
    }));
    apiCreateTask({
      name: task.title,
      title: task.title,
      goal_description: '',
      agent_id: task.agentId || undefined,
      priority: task.priority,
      tags: task.tags,
    }).catch(console.error);
  },

  removeTask: (taskId, columnType) => {
    set((state) => ({
      columns: state.columns.map((col) =>
        col.type === columnType
          ? { ...col, tasks: col.tasks.filter((t) => t.id !== taskId) }
          : col,
      ),
    }));
    apiDeleteTask(taskId).catch(console.error);
  },

  executeTask: async (taskId, options) => {
    await apiExecuteTask(taskId, options);
    // 从任意列找到该任务，移到"进行中"列
    set((state) => moveTaskToColumn(state, taskId, 'in_progress', { status: 'running' as any }));
  },

  cancelTask: async (taskId) => {
    await apiCancelTask(taskId);
    set((state) => moveTaskToColumn(state, taskId, 'failed', {
      status: 'failed' as any,
      _error: '已取消',
    } as Partial<KanbanTask>));
  },

  approveTask: async (taskId, reason) => {
    const res = await apiApproveTask(taskId, reason);
    // 后端 approve 同步跑完恢复后的图并落终态：按返回状态直接归位
    const finalStatus = res?.status || 'completed';
    if (finalStatus === 'completed') {
      set((state) => moveTaskToColumn(state, taskId, 'done', {
        status: 'completed' as any,
      } as Partial<KanbanTask>));
    } else if (finalStatus === 'waiting_approval') {
      set((state) => moveTaskToColumn(state, taskId, 'review', {
        status: 'review' as any,
        rawStatus: 'waiting_approval',
      } as Partial<KanbanTask>));
    } else {
      set((state) => moveTaskToColumn(state, taskId, 'failed', {
        status: 'failed' as any,
        _error: `审批恢复结束：${finalStatus}`,
      } as Partial<KanbanTask>));
    }
  },

  rejectTask: async (taskId, reason) => {
    await apiRejectTask(taskId, reason);
    set((state) => moveTaskToColumn(state, taskId, 'failed', {
      status: 'failed' as any,
      _error: reason || '审批被拒绝',
    } as Partial<KanbanTask>));
  },

  /** 处理 SSE 实时事件，更新看板状态 */
  handleSSEEvent: (eventType, data) => {
    const taskId = data.task_id as string;
    const taskData = data.task as KanbanTask | undefined;
    if (!taskId) return;

    const withRaw = (status: string): Partial<KanbanTask> =>
      ({ status: status as any, rawStatus: status } as Partial<KanbanTask>);

    switch (eventType) {
      case 'task_started':
        if (taskData) {
          set((state) => moveTaskToColumn(state, taskId, 'in_progress', {
            ...taskData,
            status: 'running' as any,
            rawStatus: 'running',
            _thinking: undefined,
          } as Partial<KanbanTask>));
        }
        break;

      case 'task_paused': {
        // 人工审批中断：任务进入 review 列并携带审批上下文
        const approval = (data.approval || taskData?.approval || null) as KanbanTask['approval'];
        set((state) => {
          const base = taskData
            ? moveTaskToColumn(state, taskId, 'review', {
                ...taskData,
                status: 'review' as any,
                rawStatus: 'waiting_approval',
                approval,
              } as Partial<KanbanTask>)
            : state;
          return base;
        });
        break;
      }

      case 'task_resumed':
        if (taskData) {
          set((state) => moveTaskToColumn(state, taskId, 'in_progress', {
            ...taskData,
            status: 'running' as any,
            rawStatus: 'running',
            approval: null,
          } as Partial<KanbanTask>));
        }
        break;

      case 'agent_thinking':
        if (taskId) {
          set((state) => ({
            columns: state.columns.map((col) => ({
              ...col,
              tasks: col.tasks.map((t) =>
                t.id === taskId
                  ? { ...t, status: 'in_progress' as any, rawStatus: 'running', _thinking: data.message as string }
                  : t,
              ),
            })),
          }));
        }
        break;

      case 'task_completed':
        set((state) => moveTaskToColumn(state, taskId, 'done', {
          ...(taskData || {}),
          ...withRaw('completed'),
          approval: null,
          _thinking: undefined,
        } as Partial<KanbanTask>));
        break;

      case 'task_failed':
        set((state) => moveTaskToColumn(state, taskId, 'failed', {
          ...(taskData || {}),
          ...withRaw('failed'),
          _error: (data.error as string) || '任务失败',
          _thinking: undefined,
        } as Partial<KanbanTask>));
        break;

      case 'task_cancelled':
        set((state) => moveTaskToColumn(state, taskId, 'failed', {
          ...(taskData || {}),
          ...withRaw('cancelled'),
          _error: (data.reason as string) || '任务已取消',
          _thinking: undefined,
        } as Partial<KanbanTask>));
        break;
    }
  },
}));
