# 李金路 AI Agent 开发工厂

> 一个全自动化的专业软件开发平台 —— 需求进来，Agent 组队把代码写出来。

后端是一套 **AI Runtime OS**：把「需求 → 任务分解 → Agent 编排 → 代码生成 → 自检 → 交付」拆成可观测的流水线，对外暴露 308 个 REST 接口 + WebSocket 实时通道；前端是一个 28 个页面的运维控制台（其中 6 个实验页已从菜单隐藏，见 [已隐藏的实验模块](#已隐藏的实验模块2026-12-22)），用来盯着这些 Agent 到底在干什么。

---

## 一眼看现状

| 维度 | 现状 |
|---|---|
| 后端规模 | 234 个 Python 文件，308 个接口（257 条路径 / 28 个路由模块），25 张数据表 |
| 前端规模 | 105 个 TS/TSX 文件，28 个页面（含 6 个已隐藏的实验页），`tsc --noEmit` 与 `npm run build` 通过 |
| 测试 | 34 个测试文件，**实测 1642 项全部通过** |
| 软件骨架 | ✅ 完整：认证、任务、Agent、流水线、产物、成本、评估、多租户、K8s 调度都有 |
| 端到端出码 | ⚠️ **尚未打通**，详见 [已知断链](#已知断链) |
| 计费能力 | ✅ LLM 调用记账、成本看板（`llm_calls` 表 + `/costs` 接口）已可用 |

这个项目**不是** Demo 糊出来的空壳 —— 接口和页面都是真的。此前的三条断链里，流水线空转与事件不落库已修复（见 [已知断链](#已知断链)），现在只剩 LLM 账户欠费这一条外部阻塞。

---

## 架构

```mermaid
flowchart TB
    subgraph CLIENT["客户端"]
        B["浏览器 · React SPA<br/>antd 6 · @xyflow/react · echarts"]
    end

    subgraph FE["前端 :5176"]
        V["Vite Dev Server<br/>/api 与 /ws 反向代理"]
    end

    subgraph BE["后端 :8002 · FastAPI"]
        direction TB
        A["api 层 · 28 个路由模块<br/>308 个接口"]
        S["services 业务层<br/>task_submitter · task_finalizer · llm_service · issue_decomposer"]
        R["runtime 运行时<br/>24 个能力模块"]
    end

    subgraph INFRA["基础设施"]
        L["LLM 网关<br/>DeepSeek / OpenAI 兼容 / Ollama / mock 假模型"]
        DB[("SQLite ai_runtime.db<br/>25 张表 · 可切 PostgreSQL")]
        BUS["EventBus · 内存 + 扇出"]
    end

    B --> V --> A --> S --> R
    S --> DB
    R --> L
    R --> BUS
    BUS -->|"异步落库 events 表<br/>+ lowercase SSE/WS"| DB
```

### 运行时能力模块（`backend/app/runtime/`）

| 分类 | 模块 |
|---|---|
| 执行 | `execution_engine`（LangGraph 适配）、`task_dispatcher`、`scheduler`、`worker_manager`、`planner`、`loop_detector` |
| 状态 | `state_manager`、`execution_engine/native_checkpoint_store`、`recovery_manager`、`artifact_store`、`context_engine` |
| 治理 | `policy_engine`、`evaluation`、`runtime_monitor`、`performance` |
| 扩展 | `model_router`、`tool_runtime`、`sandbox`、`marketplace`、`federation`、`multi_node`、`tenant`、`k8s_scheduler` |

---

## 技术栈

**后端** — Python 3.11+（本机 3.13）

- FastAPI 0.115+ / Uvicorn / Pydantic 2
- LangGraph 0.4–0.6 + LangChain 0.3（工作流编排）
- SQLAlchemy 2.0 async + `aiosqlite`（开发）/ `asyncpg`（生产）+ Alembic
- LLM：DeepSeek（OpenAI 兼容协议）、Ollama 兜底、`mock:` 前缀假模型

**前端** — Node 18+

- React 19.2 + TypeScript 6.0 + Vite 8
- antd 6.4、@xyflow/react 12（画布编排）、zustand 5（状态）、
  @tanstack/react-query 5（数据）、echarts 6（图表）、@dnd-kit（拖拽）

---

## 目录结构

```
ai-agent-os/
├── backend/
│   ├── app/
│   │   ├── main.py            # FastAPI 入口，聚合 28 个 router
│   │   ├── config.py          # pydantic-settings，读 .env
│   │   ├── api/               # 路由层，一模块一文件
│   │   ├── models/            # SQLAlchemy ORM，25 张表
│   │   ├── schemas/           # Pydantic 请求/响应模型
│   │   ├── services/          # 业务层：agent 执行、LLM 网关、Issue 拆解
│   │   ├── runtime/           # 运行时能力（24 个子模块）
│   │   ├── core/              # EventBus、SSE、安全、数据库引擎
│   │   └── prompts/           # Agent 提示词模板
│   ├── tests/                 # 34 个测试文件 / 1642 项实测通过
│   ├── requirements.txt           # 依赖（版本下限）
│   ├── requirements.lock.txt      # 依赖（精确锁定，可复现）
│   ├── requirements-optional.txt  # 可选能力依赖
│   ├── .env.example               # 全部配置项说明
│   └── docker-compose.yml         # postgres + redis
├── frontend/
│   ├── src/
│   │   ├── pages/             # 28 个页面
│   │   ├── api/               # 按模块划分的请求函数
│   │   ├── stores/            # zustand
│   │   └── components/
│   ├── package-lock.json      # 前端精确版本锁定
│   └── .nvmrc                 # Node 22
├── scripts/
│   ├── setup.ps1              # Windows 一键环境准备
│   └── setup.sh               # macOS / Linux 一键环境准备
├── docs/                      # 架构设计、开发计划、修复报告（14 篇）
├── k8s/                       # 部署清单
└── DEVELOPMENT.md             # 开发运行手册（更细的操作步骤）
```

---

## 环境准备

仓库里**只放代码，不放环境** —— `node_modules`、`.venv`、`*.db`、`.env` 全在 `.gitignore` 里。
原因很简单：`node_modules` 十几万个文件、venv 里全是跟平台绑定的二进制（Windows 的 `.pyd` 在 Linux 上没用），
提交它们只会让仓库膨胀到几百 MB 且换机器仍然跑不起来。

可复现性靠的是三样东西，都已经在库里：

| 文件 | 作用 |
|---|---|
| `frontend/package-lock.json` | 锁定前端每个包的精确版本 |
| `backend/requirements.lock.txt` | 锁定后端 77 个包的精确版本（由实测可用的 `.venv` 生成） |
| `backend/.env.example` | 列出全部 15 个配置项，照着填即可 |

> 这套依赖清单已经在**全新虚拟环境里从零装过一遍**并跑通当时全部测试（Python 3.13，2026-11-20 验证）；本轮改动后全量实测 1642 项通过（2026-12-22）。
> 之前 `requirements.txt` 漏掉了 `PyJWT` 和 `bcrypt`（都是模块顶层 import），照旧清单装完服务根本起不来，已修正。

### 方式一：一键脚本（推荐）

```bash
# Windows
pwsh -File scripts\setup.ps1

# macOS / Linux
bash scripts/setup.sh
```

脚本会依次完成：检查 Python/Node 版本 → 建 `backend/.venv` → 装依赖 → 从 `.env.example` 生成 `.env`
→ `npm install`，然后打印后续启动命令。可重复执行，已存在的东西不会覆盖。

想 100% 复现开发机上的版本：`bash scripts/setup.sh --locked`（Windows 加 `-Locked`）。

### 方式二：手动

```bash
# 后端
cd backend
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt     # Windows
# .venv/bin/python -m pip install -r requirements.txt           # macOS / Linux
cp .env.example .env

# 前端
cd ../frontend
npm install
```

### 方式三：只要基础设施（可选）

不装 SQLite 以外的东西也能跑。需要 PostgreSQL + pgvector 或 Redis 时：

```bash
cd backend
docker compose up -d          # postgres:5432 / redis:6379
```

### 可选能力依赖

下面这些是「函数内延迟 import」的，不装也能启动，只影响对应功能：

```bash
cd backend
.venv\Scripts\python.exe -m pip install -r requirements-optional.txt
```

PDF/Word 文本抽取（`PyPDF2`、`python-docx`）、向量检索（`faiss-cpu`）、
K8s 调度（`kubernetes`）、浏览器沙箱（`playwright`）。

### 环境变量

`.env` 必填的四个键（其余有合理默认值）：

| 变量 | 说明 | 示例 |
|---|---|---|
| `OPENAI_API_KEY` | LLM 密钥（DeepSeek 或其他 OpenAI 兼容服务） | `sk-...` |
| `OPENAI_BASE_URL` | 兼容接口地址 | `https://api.deepseek.com/v1` |
| `SECRET_KEY` | JWT 签名密钥，**生产必须换成随机强密钥** | `python -c "import secrets;print(secrets.token_hex(32))"` |
| `DATABASE_URL` | 数据库连接串，默认 SQLite 无需安装 | `sqlite+aiosqlite:///./ai_runtime.db` |

没有可用 key 时也能验证链路：`DEFAULT_LLM_MODEL=mock:test`，会返回固定假数据、不产生费用。

**三个容易踩的坑**：

1. `.env` 是相对「进程工作目录」读的（`config.py` 里 `env_file=".env"`），所以**必须在 `backend/` 目录下启动** uvicorn，否则配置不生效、表现为「明明填了 key 却说没配」。
2. **表是启动时自动建的**，前提是 `DEBUG=true`（`main.py:194` 的 `if settings.debug: await init_db()`）。首次运行别把 DEBUG 改成 false，否则连表都没有。
3. `app/seed.py` 没有去重保护，**重复执行会因唯一约束报错**，灌一次就够。

---

## 快速开始

### 1. 灌种子数据（只跑一次）

```bash
cd backend
.venv\Scripts\python.exe -m app.seed          # Windows
# .venv/bin/python -m app.seed                # macOS / Linux
```

写入默认角色权限、预设 Agent 等基础数据。注意是 `-m app.seed`，不是 `python seed.py`
（脚本在 `backend/app/seed.py`，不在 `backend/` 根下）。

### 2. 启动后端

```bash
cd backend
.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8002 --reload
```

- Swagger UI：http://127.0.0.1:8002/docs
- OpenAPI：http://127.0.0.1:8002/openapi.json
- 首次启动会自动建表（需 `DEBUG=true`）

### 3. 启动前端

```bash
cd frontend
npm run dev
```

- 控制台：http://localhost:5176
- `/api` 与 `/ws` 由 Vite 代理到 `127.0.0.1:8002`，无需处理跨域

### 4. 造一个账号

```bash
curl -X POST http://127.0.0.1:8002/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"admin123","email":"admin@example.com"}'
```

---

## 接口概览（308 个）

按路由分组统计（数字来自运行中的 `/openapi.json`）：

| 分组 | 数量 | 分组 | 数量 |
|---|---:|---|---:|
| RuntimeOps 运维 | 39 | Artifacts 产物 | 9 |
| Federation 联邦 | 34 | Costs 成本 | 7 |
| Tenants 多租户 | 26 | Tools 工具 | 7 |
| Marketplace 市场 | 22 | Agents | 6 |
| Performance 性能 | 21 | Events 事件 | 6 |
| Issues | 16 | Projects | 5 |
| K8s Scheduler | 13 | Skills | 4 |
| Multi-Node | 13 | Memory | 4 |
| Settings | 12 | Auth | 4 |
| Evaluation 评估 | 12 | Traces | 3 |
| Context 上下文 | 11 | Dashboard | 2 |
| Pipelines | 10 | Tasks | 11 |
| State & Checkpoints | 10 | 根路径（健康检查等） | 1 |
| | | **合计** | **308** |

---

## 数据模型（25 张表）

| 域 | 表 |
|---|---|
| 账号与配置 | `users`、`api_keys`、`agent_permissions`、`runtime_settings`、`model_configs` |
| Agent 与执行 | `agents`、`tasks`、`workflow_checkpoints`（+blobs/writes）、`tool_definitions`、`tool_executions`、`skills` |
| 项目与流程 | `projects`、`pipeline_templates`、`pipeline_runs`、`issues`、`issue_attachments`、`comments` |
| 运行时数据 | `events`、`artifacts`、`memories`、`context_index`、`llm_calls`、`evaluation_records` |

---

## 已知断链

一条外部阻塞 + 两条已修复（保留记录，便于回溯）。

### ① LLM 账户欠费，所有真实调用返回 402（仍存在，外部阻塞）

**证据**：`GET https://api.deepseek.com/v1/user/balance` 返回
`{"is_available": false, "total_balance": "-2.92", "currency": "CNY"}`

**影响**：任何走到 LLM 的 Agent 执行都会失败。此前全部功能验证都是靠 `mock:` 前缀的假模型
（`backend/app/services/llm_service.py:182`）跑通的 —— 它验证的是链路形状，不是推理质量。

**修复**：充值或换一个可用 key，改 `backend/.env` 的 `OPENAI_API_KEY` / `OPENAI_BASE_URL`，
重启后端即可，无需改代码。

### ② 流水线的 Agent 步骤静默空转 —— ✅ 已修复（2026-12-21）

**原问题**：模板步骤里的 `agent_role` 是空串或 Agent UUID，查询 `Agent.role == agent_role`
永远匹配不上，匹配失败直接 `return`；非 agent 步骤是 `asyncio.sleep(0.5)` 纯延时；
循环结束后无条件 `run.status = "completed"` —— 每一步都空转，前端仍显示「全部成功」。

**修复**（`backend/app/api/pipelines.py`）：

- `_resolve_step_agent`：候选序列 `step.agent_id` → `step.agent_role`（UUID 走主键，否则按
  role 查、idle 优先）→ 类型默认角色（review→reviewer、deploy→deployer）→ `developer` →
  任意 active Agent；全无则抛 `RuntimeError`，**不再静默跳过**；
- Agent 步骤走统一入口 `TaskSubmitter.submit_and_wait`，失败即 `step_state=failed`、
  `failed_steps=1`、`run.status="failed"`、`run.error` 写明原因，并立即终止；
- `_execute_generic_step` 去掉 sleep，返回真实摘要；`condition` 步骤支持 `SKIP:` 语义；
- 步骤状态 `step_states` 持久化（JSON 列），暂停/中断后 `resume_run` 从首个非 success
  步骤续跑；暂停在步骤边界让出（`_reload_run` 读最新 DB 状态），不在执行内核里死等；
- `completed` 只在真正跑完所有步骤时写入，`result` 记录 `Completed N/M steps`。

**测试**：`backend/tests/test_pipelines.py`（16 项，全过）。

### ③ EventBus 只写内存，事件永远不落库 —— ✅ 已修复（2026-12-21）

**原问题**：`publish()` 只 append 内存 `_history`，`events` 表 0 行；事件总线页 / 回放 / Trace 全空白。

**修复**：

- 新增 `backend/app/core/event_bridge.py`：EventBus 统一扇出 → SSE（lowercase 契约）→
  WebSocket → `events` 表落库；生命周期事件（TASK_STARTED/PAUSED/RESUMED/COMPLETED/FAILED/
  CANCELLED）由 `TaskFinalizer` 负责，桥接层跳过避免重复行/重复 SSE；
- **落库走「非阻塞入队 + 后台单 worker 串行写」**：发布常发生在调用方未提交的写事务里
  （LLMService 先 flush `llm_calls` 再 publish 再 commit），同步另开 session 写 `events`
  会在 SQLite 单写者下自死锁（30s 后 `database is locked`）；入队后发布方立即返回；
- `database.py`：SQLite 连接设 WAL + `synchronous=NORMAL` + `busy_timeout=30000`，
  且 **busy_timeout 先于 journal_mode** 设置；旧库 `events.id` 为 `BIGINT` 不自增的
  历史 DDL 自动重建为 `INTEGER PRIMARY KEY`（保留数据）。

**测试**：`backend/tests/test_event_bridge.py`（10 项，全过，含自死锁回归）。

### ④ 代码生成无验证闭环（LLM 自评打分）—— ✅ 已修复（2026-12-21）

**原问题**：`SelfEvaluator.code_quality` 只做静态检查（有无函数 / 有无异常处理 / 长度），
生成的代码从未真正运行过 —— 「没执行过的正确只是假设」。

**修复**：执行链里新增 **`VERIFICATION` 验收节点**（`NodeType.VERIFICATION`），判定完全由
退出码与断言决定，不经过 LLM 打分：

- `backend/app/runtime/execution_engine/verification.py`：`verify_python(code, cases)`
  把「基础代码 + 验收用例」拼成脚本，在 `PythonSandbox` 子进程里逐条真实执行
  （`auto_invoke_main=False` 避免干扰）；支持 `assert` 断言、`expect_output` 输出比对、
  `expect_error` 异常路径、空用例冒烟；失败产出结构化报告（用例名 / 原因 / stderr / stdout）；
- `NodeExecutor._execute_verification`：取上游 assistant 消息里的代码块（或 `config.code`），
  发布 `VERIFICATION_COMPLETED` 事件，摘要写入 `state.metadata.verification`；
  **失败把结构化报告回灌为 user 消息**给 `fix` 节点；达到 `max_attempts` 仍失败则抛
  `NodeExecutionError`，任务落 `failed`（不把未验证的代码当完成）；
- `services/agent_workflow.py`：任务带 `acceptance_cases` 时自动插入
  `respond → verify → verify_ok → (通过 → evaluate / 失败 → fix → verify)` 回环；
  不带用例时拓扑保持不变；
- 入口：`POST /tasks`（`acceptance_cases` 落 `state_json.metadata`）、
  `POST /tasks/{id}/execute`（透传 `acceptance_cases` / `verification_max_attempts`）；
  `task_to_dict` 返回 `verification` 字段。

**测试**：`backend/tests/test_verification.py`（24 项，全过：执行器 / 节点 / LangGraph 回环 /
装配 / 统一入口端到端 / HTTP 契约）。

### ⑤ 验证 AI 的模型配置 —— ✅ 已支持（2026-12-21）

验证 AI（验收失败后按失败报告修正代码的 `fix` 节点）接入了「系统设置 → Agent 配置」：

- **新增 `verifier` 角色（验证员）**：`app/prompts/roles.py` 内置 `VERIFIER_PROMPT`，
  角色在「Agent 配置」Tab 的「添加 Agent」下拉可选；该 Agent 绑定的模型（如 `gpt-6`）
  就是验收闭环 `fix` 节点使用的模型，自定义提示词也可覆盖默认；
- **模型 / API Key 接入**：「LLM 模型」Tab 添加模型（如 `gpt-6`）时选择「API Key」
  （先在「API Keys」Tab 添加），调用时 `llm_service` 自动解析 Key + Base URL；
  `_calc_cost` 优先用模型配置里的单价，新模型无需改代码；
- **修复两处真实缺陷**：① `settings/models` 用字符串比较 `ApiKey.id`（Uuid 列）导致
  `'str' object has no attribute 'hex'`，创建/更新/列表全部 500 —— 统一转 `UUID`；
  ② `_resolve_model_credentials` 查 `api_keys` 用带连字符 UUID 但 SQLite 存 32 位 hex，
  Key 永远查不到、静默回退 .env —— 两种形态都兼容；
- **执行链透传**：`TaskSubmitter` / `POST /tasks/{id}/execute` 支持 `verifier_model`
  （显式参数 > role=verifier 的验证员 Agent > 任务 Agent 自身模型），并写入
  `state_json.metadata.verifier_model` / `verifier_agent_name`；
- **种子数据**：`app/seed.py` 增加 `Verifier-01`（role=verifier，model=gpt-6）。

**测试**：`backend/tests/test_verifier_model.py`（12 项，全过：模型-Key 绑定 HTTP 契约 /
凭证与定价解析 / 工作流 fix 节点模型与提示词 / 统一入口端到端 / execute 透传）。

---

## 已隐藏的实验模块（2026-12-22）

6 个「可运行但未接入真实执行链」的模块已从**前端菜单与路由**隐藏，代码、后端接口与测试全部保留。
它们的数据只存在后端进程内存字典（不落库、无对应数据表、重启即清空）；执行链
（`TaskSubmitter → Scheduler → LangGraph → NodeExecutor → TaskFinalizer`）没有任何一处 import 它们。

| 模块 | 原前端路由 | 后端接口（保留） | 数据形态与说明 |
|---|---|---|---|
| K8s 调度 | `/k8s` | `/api/v1/k8s`（13 端点） | 内存；默认 `LocalK8sClient`，subprocess 本地模拟 Job（`api_server_version="simulated"`） |
| 多节点调度 | `/multi-node` | `/api/v1/multi-node`（13 端点） | 内存；节点仅 API 手动注册，无真实节点发现 |
| 运行时联邦 | `/federation` | `/api/v1/federation`（34 端点） | 内存；`main.py` 启动时拉起内存态清理/心跳后台任务 |
| 能力市场 | `/marketplace` | `/api/v1/marketplace`（22 端点） | 内存；「安装」不落盘 |
| 多租户 | `/tenants` | `/api/v1/tenants`（26 端点） | 内存；与真实用户体系无关 |
| 性能监控 | `/performance` | `/api/v1/performance`（21 端点） | 内存（源码注释「暂用内存存储」）；采集器无生产写入方 |

**为什么隐藏**：它们都能跑、有完整页面与测试（`test_k8s_scheduler` / `test_multi_node` /
`test_federation` / `test_marketplace` / `test_tenant` / `test_performance`），但与真实任务无关；
留在菜单里会让人误以为是平台真实能力。它们是原架构预留给后续分布式/多租户的骨架，所以不删。

**如何恢复 / 位置标记**：
- 前端：`frontend/src/routes.tsx` 取消对应 lazy import 与路由注释；`frontend/src/components/layout/Sidebar.tsx` 加回菜单项；
- 6 个页面（`K8sPage` / `MultiNodePage` / `MarketplacePage` / `FederationPage` / `TenantPage` / `PerformancePage`）与 6 个后端 API 文件（`app/api/{k8s,multi_node,marketplace,federation,tenant,performance}.py`）顶部都有「⚠️ 实验模块 · 已隐藏」注释块，写明状态 / 数据 / 原因 / 恢复方式；`app/api/router.py` 的注册处也有同样说明；
- 若将来要真正启用：需先接进真实执行链并把状态落库（目前均为内存态）。

**同一轮删除的调试桩**：
- 后端 `@app.websocket("/api/v1/ws-test")`（`backend/app/main.py`，无认证 Echo 临时端点）；
- 前端 `/ws-test-react` 路由、`pages/WebSocketTest/`、仅它使用的 `hooks/useWebSocket.ts`。

---

## 开发

```bash
# 后端测试（34 个文件，实测 1642 项通过）
cd backend && .venv\Scripts\python.exe -m pytest -q

# 前端类型检查 + 构建
cd frontend && npx tsc --noEmit && npm run build
```

`backend/pytest.ini` 已把收集范围限定在 `tests/`。`backend/` 根下的
`test_auth.py` / `test_ws_app.py` / `test_ws_minimal.py` 是「需要先手动起后端」的联调脚本，
模块级就会发 HTTP 请求，**不要**用 pytest 直接跑它们，否则 collection 阶段直接 404 中断。

更细的操作流程、新增功能的三步走示例见 [DEVELOPMENT.md](DEVELOPMENT.md)；
架构设计与历次修复记录见 [docs/](docs/)。

**提交约定**：Conventional Commits（`feat:` / `fix:` / `chore:` / `docs:`），
`fix:` 需在正文里说明根因，不要只写「修复 bug」。

---

## 路线图

- [ ] **P0** 接通可用 LLM，跑通「一句话需求 → 产出可运行代码」的最小闭环
- [x] **P0** 修掉断链 ②，让流水线步骤要么真执行、要么显式失败（2026-12-21）
- [x] **P0** 修掉断链 ③，事件落库，把回放和 Trace 点亮（2026-12-21）
- [ ] P1 补齐 `_execute_generic_step` 的条件判断 / 审查 / 部署真实逻辑
- [ ] P1 沙箱执行结果的自动回归验证接进流水线
- [ ] P2 多租户与联邦模块的权限隔离压测

---

## License

[Apache License 2.0](LICENSE)
