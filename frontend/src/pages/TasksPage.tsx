/**
 * TasksPage - 任务管理页面
 * 覆盖: Kanban 看板 + 任务列表 + 任务执行监控
 */
import React, { useState, useEffect, useCallback, useMemo } from 'react';
import {
  Table,
  Button,
  Modal,
  Form,
  Input,
  Select,
  Tag,
  Space,
  Card,
  Statistic,
  Row,
  Col,
  message,
  Popconfirm,
  Tooltip,
  Badge,
} from 'antd';
import {
  PlusOutlined,
  ReloadOutlined,
  PlayCircleOutlined,
  StopOutlined,
  DeleteOutlined,
  EditOutlined,
  CheckOutlined,
  CloseOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import {
  fetchTaskList,
  createTask,
  updateTask,
  deleteTask,
  executeTask,
  cancelTask,
  approveTask,
  rejectTask,
  type Task,
} from '../api/tasks';
import { fetchAgents } from '../api/agents';
import { AGENT_ROLE_LABELS, type Agent } from '../types/agent';

const statusColors: Record<string, string> = {
  pending: 'default',
  running: 'processing',
  completed: 'success',
  failed: 'error',
  canceling: 'warning',
  waiting_approval: 'warning',
  cancelled: 'default',
};

const STATUS_LABELS: Record<string, string> = {
  pending: '待执行',
  running: '执行中',
  waiting_approval: '等待审批',
  completed: '已完成',
  failed: '已失败',
  cancelled: '已取消',
};

const priorityColors: Record<string, string> = {
  critical: 'red',
  high: 'orange',
  medium: 'blue',
  low: 'default',
};

const PRIORITY_OPTIONS: { value: string; label: string }[] = [
  { value: 'critical', label: 'critical - 紧急' },
  { value: 'high', label: 'high - 高' },
  { value: 'medium', label: 'medium - 中' },
  { value: 'low', label: 'low - 低' },
];

export default function TasksPage() {
  const [tasks, setTasks] = useState<Task[]>([]);
  const [loading, setLoading] = useState(false);
  const [modalOpen, setModalOpen] = useState(false);
  const [editingTask, setEditingTask] = useState<Task | null>(null);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [form] = Form.useForm();

  const loadTasks = useCallback(async () => {
    setLoading(true);
    try {
      const data = await fetchTaskList();
      setTasks(data);
    } catch (e: unknown) {
      message.error(`加载任务失败: ${(e as Error).message}`);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadTasks();
  }, [loadTasks]);

  useEffect(() => {
    fetchAgents()
      .then((list) => setAgents(list.filter((a) => a.is_active !== false && a.role !== 'verifier')))
      .catch(() => setAgents([]));
  }, []);

  const handleCreate = () => {
    setEditingTask(null);
    form.resetFields();
    setModalOpen(true);
  };

  const handleEdit = (task: Task) => {
    setEditingTask(task);
    // 后端响应是 title / goal_description / agentId（camel），表单字段是 name / goal_description / agent_id
    form.setFieldsValue({
      name: task.name || task.title,
      goal_description: task.goal_description || '',
      agent_id: task.agentId || undefined,
      priority: task.priority || 'medium',
    });
    setModalOpen(true);
  };

  const handleSubmit = async () => {
    try {
      const values = await form.validateFields();
      if (editingTask) {
        await updateTask(editingTask.id, values);
        message.success('任务已更新');
      } else {
        await createTask(values);
        message.success('任务已创建');
      }
      setModalOpen(false);
      loadTasks();
    } catch (e: unknown) {
      message.error(`操作失败: ${(e as Error).message}`);
    }
  };

  const handleDelete = async (taskId: string) => {
    try {
      await deleteTask(taskId);
      message.success('任务已删除');
      loadTasks();
    } catch (e: unknown) {
      message.error(`删除失败: ${(e as Error).message}`);
    }
  };

  const handleExecute = async (taskId: string) => {
    try {
      await executeTask(taskId);
      message.success('任务已提交执行');
      loadTasks();
    } catch (e: unknown) {
      message.error(`执行失败: ${(e as Error).message}`);
    }
  };

  const handleCancel = async (taskId: string) => {
    try {
      await cancelTask(taskId);
      message.success('任务已取消');
      loadTasks();
    } catch (e: unknown) {
      message.error(`取消失败: ${(e as Error).message}`);
    }
  };

  const handleApprove = async (taskId: string, reason?: string) => {
    try {
      const res = await approveTask(taskId, reason);
      message.success(res?.status === 'completed' ? '已批准，任务已完成' : '已批准');
      loadTasks();
    } catch (e: unknown) {
      message.error(`批准失败: ${(e as Error).message}`);
    }
  };

  const handleReject = async (taskId: string, reason?: string) => {
    try {
      await rejectTask(taskId, reason);
      message.info('已拒绝，任务已取消');
      loadTasks();
    } catch (e: unknown) {
      message.error(`拒绝失败: ${(e as Error).message}`);
    }
  };

  // ── 表格列定义（memoize） ──
  const columns: ColumnsType<Task> = useMemo(() => [
    {
      title: '任务名称',
      dataIndex: 'title',
      key: 'title',
      ellipsis: true,
      render: (text: string, record: Task) => (
        <Tooltip title={record.goal_description || text} key={`name-${record.id}`}>
          <a onClick={() => handleEdit(record)}>{text || record.goal_description}</a>
        </Tooltip>
      ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 120,
      render: (status: string, record: Task) => {
        const raw = record.rawStatus || status;
        return (
          <Tooltip title={record.approval?.message || ''}>
            <Badge
              key={`status-${record.id}`}
              status={statusColors[raw] as 'default' | 'processing' | 'success' | 'error' | 'warning'}
              text={STATUS_LABELS[raw] || raw}
            />
          </Tooltip>
        );
      },
    },
    {
      title: '优先级',
      dataIndex: 'priority',
      key: 'priority',
      width: 100,
      render: (p: string, record: Task) => <Tag color={priorityColors[p] ?? 'blue'} key={`pri-${record.id}`}>{p}</Tag>,
    },
    {
      title: 'Agent',
      dataIndex: 'agentName',
      key: 'agentName',
      width: 200,
      ellipsis: true,
      render: (name: string, record: Task) => name || record.agentId || '-',
    },
    {
      title: '创建时间',
      dataIndex: 'createdAt',
      key: 'createdAt',
      width: 180,
      render: (val: string) => val ? new Date(val).toLocaleString('zh-CN') : '-',
    },
    {
      title: '操作',
      key: 'actions',
      width: 240,
      render: (_: unknown, record: Task) => (
        <Space key={`actions-${record.id}`}>
          {(record.rawStatus || record.status) === 'waiting_approval' && (
            <>
              <Popconfirm
                key={`approve-${record.id}`}
                title="批准并继续执行？"
                okText="批准"
                cancelText="取消"
                onConfirm={() => handleApprove(record.id)}
              >
                <Tooltip title="批准">
                  <Button type="link" size="small" icon={<CheckOutlined />} />
                </Tooltip>
              </Popconfirm>
              <Popconfirm
                key={`reject-${record.id}`}
                title="拒绝并取消该任务？"
                okText="拒绝"
                okButtonProps={{ danger: true }}
                cancelText="取消"
                onConfirm={() => handleReject(record.id)}
              >
                <Tooltip title="拒绝">
                  <Button type="link" size="small" danger icon={<CloseOutlined />} />
                </Tooltip>
              </Popconfirm>
            </>
          )}
          {(record.rawStatus || record.status) === 'pending' && (
            <Tooltip title="执行" key={`execute-${record.id}`}>
              <Button
                type="link"
                size="small"
                icon={<PlayCircleOutlined />}
                onClick={() => handleExecute(record.id)}
              />
            </Tooltip>
          )}
          {(record.rawStatus || record.status) === 'running' && (
            <Tooltip title="取消" key={`cancel-${record.id}`}>
              <Button
                type="link"
                size="small"
                danger
                icon={<StopOutlined />}
                onClick={() => handleCancel(record.id)}
              />
            </Tooltip>
          )}
          <Tooltip title="编辑" key={`edit-${record.id}`}>
            <Button
              type="link"
              size="small"
              icon={<EditOutlined />}
              onClick={() => handleEdit(record)}
            />
          </Tooltip>
          <Popconfirm
            key={`delete-${record.id}`}
            title="确认删除此任务？"
            onConfirm={() => handleDelete(record.id)}
          >
            <Tooltip title="删除">
              <Button type="link" size="small" danger icon={<DeleteOutlined />} />
            </Tooltip>
          </Popconfirm>
        </Space>
      ),
    },
  ], []);

  const stats = useMemo(() => {
    const raw = (t: Task) => t.rawStatus || t.status;
    return {
      total: tasks.length,
      running: tasks.filter((t) => raw(t) === 'running').length,
      completed: tasks.filter((t) => raw(t) === 'completed').length,
      failed: tasks.filter((t) => raw(t) === 'failed').length,
      waitingApproval: tasks.filter((t) => raw(t) === 'waiting_approval').length,
    };
  }, [tasks]);

  return (
    <div>
      <Row gutter={16} style={{ marginBottom: 24 }}>
        <Col span={6}>
          <Card><Statistic title="总任务" value={stats.total} /></Card>
        </Col>
        <Col span={6}>
          <Card><Statistic title="执行中" value={stats.running} styles={{ content: { color: '#1890ff' } }} /></Card>
        </Col>
        <Col span={6}>
          <Card><Statistic title="已完成" value={stats.completed} styles={{ content: { color: '#52c41a' } }} /></Card>
        </Col>
        <Col span={6}>
          <Card><Statistic title="失败" value={stats.failed} styles={{ content: { color: '#ff4d4f' } }} /></Card>
        </Col>
      </Row>

      <Card
        title="任务管理"
        extra={
          <Space>
            <Button icon={<ReloadOutlined />} onClick={loadTasks} loading={loading}>
              刷新
            </Button>
            <Button type="primary" icon={<PlusOutlined />} onClick={handleCreate}>
              新建任务
            </Button>
          </Space>
        }
      >
        <Table
          key={`tasks-table-${tasks.length}`}
          rowKey={(record) => record.id}
          columns={columns}
          dataSource={tasks}
          loading={loading}
          pagination={{ pageSize: 20 }}
          locale={{ emptyText: <div key="tasks-empty">暂无任务</div> }}
        />
      </Card>

      <Modal
        title={editingTask ? '编辑任务' : '新建任务'}
        open={modalOpen}
        onOk={handleSubmit}
        onCancel={() => setModalOpen(false)}
        destroyOnHidden
        width={600}
      >
        <Form form={form} layout="vertical">
          <Form.Item name="name" label="任务名称" rules={[{ required: true, message: '请输入任务名称' }]}>
            <Input placeholder="请输入任务名称" />
          </Form.Item>
          <Form.Item name="goal_description" label="目标描述">
            <Input.TextArea rows={3} placeholder="描述任务要达成的目标（会作为执行目标交给 Agent）" />
          </Form.Item>
          <Form.Item name="agent_id" label="执行 Agent" rules={[{ required: true, message: '请选择执行 Agent' }]}>
            <Select
              showSearch
              placeholder="选择执行该任务的 Agent"
              optionFilterProp="label"
              options={agents.map((a) => ({
                value: a.id,
                label: `${a.name}（${AGENT_ROLE_LABELS[a.role] || a.role} · ${a.model || '默认模型'}）`,
              }))}
            />
          </Form.Item>
          <Form.Item name="priority" label="优先级" initialValue="medium">
            <Select options={PRIORITY_OPTIONS} />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
