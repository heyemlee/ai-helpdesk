<div align="center">

# AI Helpdesk

**每条客服答复都能查到依据。**

AI Helpdesk 查业务记录确认订单进度，从已发布的政策中找到保修条款。客服可以直接查看答复引用的 SQL 结果和政策原文，需要人工判断时接手处理。

[![Python](https://img.shields.io/badge/Python-3.12_%C2%B7_3.11-3776AB?style=flat-square&logo=python&logoColor=white)](backend/Dockerfile)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.119_%C2%B7_0.141-009688?style=flat-square&logo=fastapi&logoColor=white)](backend/requirements.txt)
[![React](https://img.shields.io/badge/React-18-149ECA?style=flat-square&logo=react&logoColor=white)](frontend/package.json)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16_%2B_pgvector-4169E1?style=flat-square&logo=postgresql&logoColor=white)](docker-compose.yml)
[![Redis](https://img.shields.io/badge/Redis-7-FF4438?style=flat-square&logo=redis&logoColor=white)](docker-compose.yml)
[![A2A](https://img.shields.io/badge/A2A_0.2-contract_v1.16-6E56CF?style=flat-square)](a2a-contract/README.zh-CN.md)
[![CI](https://github.com/heyemlee/ai-helpdesk/actions/workflows/ci.yml/badge.svg)](https://github.com/heyemlee/ai-helpdesk/actions/workflows/ci.yml)

[系统架构](#系统架构) · [关键结果](#关键结果) · [核心设计](#核心设计) · [技术栈](#技术栈) · [快速开始](#快速开始) · [文档](#文档) · [English](README.md)

</div>

<p align="center">
  <img src="docs/screenshots/chat.webp" width="960" alt="System Explorer 展示订单 SO-24817 的 SQL 查询与修复过程，随后展示柜门保修条款的检索和重排。" />
  <br>
  <sub>20 秒 · 1.5 倍速，关键画面短暂停留 · 在 System Explorer 中查看 SQL 修复和保修条款检索。演示使用模拟接口和示例数据。</sub>
</p>

## 系统架构

“我的订单到哪了，柜门还在保修期吗？”员工端可以**并行查询订单记录和保修政策**。用户接着追问时，系统还能沿用上一轮的订单号。

<p align="center">
  <img src="docs/architecture.svg" width="960" alt="客服 Agent 按需检索知识库、调用员工端专用的 SQL Agent 或同时执行两者，核验证据后回复或开工单。Redis 为下一轮对话提供上下文。" />
</p>

- **客服处理。** [客服 Agent](backend/app/agents/agent_orchestrator.py) 读取近期对话、识别意图，再把问题交给订单、技术或账务专员。置信度不足时可以创建工单并转人工。
- **证据核验。** 知识库返回已发布的条款原文。[SQL Agent](ai-sql-agent/README.zh-CN.md) 通过 [A2A](a2a-contract/README.zh-CN.md) 实时回传查询进度和结果。客服服务[核验结果行](backend/app/core/evidence.py)后才会引用其中的业务数据。
- **后续跟进。** Redis 保留对话上下文。[System Explorer](frontend/src/components/SystemExplorer.tsx) 可以回放本轮处理过程。[Case](backend/app/tickets/cases.py) 跨轮记录待补信息，员工批准草稿时系统再次核验证据。

图中展示的是**员工端**。[Docker Compose](docker-compose.yml) 中经 Nginx 接入的客户实例已关闭 SQL 委派。员工查询共用同一个业务数据访问身份，适用于[单租户部署](docs/deployment-boundaries.zh-CN.md)。

## 关键结果

以下数据来自不同的测试环境。每项实验的样本、配置和复现步骤见对应报告。

| 实验 | 结果 | 测试条件 |
| --- | --- | --- |
| [政策检索](docs/evaluation/retrieval-remote-embedding.md) | 108 道可回答问题中，前三条结果命中 **77 → 101** 题 | PostgreSQL，52 份文档，本地向量与 Qwen3 向量对比 |
| [专员补查](docs/evaluation/tool-loop-ab.md) | 在首轮漏查的两组问题中，证据覆盖率 **37.5% → 91.7%** | 72 组配对测试，回放 SQL 结果。整体答复耗时 p95 从 6.7 秒增至 9.6 秒 |
| [Text2SQL](ai-sql-agent/benchmark/baseline/2026-10-16/README.md) | 跨库执行准确率 **94.7%**，整体静默错误率 **0.9%** | 示例数据库，每轮 150 项任务，共三轮 |
| [故障恢复](docs/evaluation/chaos-drill.md) | **340/340** 次运行完成，无重复回复或工单 | 五次故障演练，含 24 次工作进程接管和 23 次模型不可用提示 |
| [队列扩容](docs/evaluation/load-test.md) | 端到端耗时 p95 从 **42.8 秒降至 7.5 秒** | 模拟模型，工作进程从 1 个增至 2 个，每分钟最多 120 次运行 |

## 核心设计

### Agent 编排

[意图识别](backend/app/agents/turn_prep.py)结合规则、向量相似度和模型投票。用户追问时省略了订单号，专员可以从上文找到订单号，再[调用工具补查](backend/app/agents/tool_loop.py)。开启这项功能后，默认每名专员最多调用模型三次，同一轮的所有专员共用四次工具调用额度，其中模型最多主动发起一次 SQL 委派。

### 检索

- **查政策。** 使用远程向量模型时，[知识库](backend/app/tools/knowledge_base.py)会融合 pgvector 和关键词检索的排名，对候选段落重排。证据不足时可再检索一次。[答复引用](backend/app/core/policy_completion.py)标明政策版本、适用范围和生效日期。
- **查订单。** SQL Agent 按数据源拆解查询，用 SQLGlot 检查表和列的权限，再以只读方式执行。查询失败时最多修复两次。[答复生成逻辑](backend/app/core/business_facts.py)直接读取已核验的结果单元格，填入订单状态、日期等业务事实。

### 任务恢复

请求默认在当前进程执行。启用[队列模式](docs/design/durable-agent-runs.md)后，PostgreSQL 保存检查点，Redis Streams 分发任务。每次执行都有独立租约，工作进程中断后其他进程可以接管。控制台断线重连时用 `Last-Event-ID` 接着接收回复。

## 技术栈

| 组件 | 技术 | 源码 |
| --- | --- | --- |
| 员工工作台 | React 18 · TypeScript · Vite · TanStack Query · Tailwind CSS | [frontend](frontend/) |
| 客服 Agent | Python 3.12 · FastAPI · asyncio · Pydantic · Anthropic · OpenAI | [backend](backend/) |
| SQL Agent | Python 3.11 · FastAPI · SQLGlot · psycopg · MCP | [ai-sql-agent](ai-sql-agent/) |
| Agent 通信 | A2A 0.2 · JSON-RPC · SSE · JSON Schema · 共用测试样例 | [a2a-contract](a2a-contract/) |
| 检索与状态 | PostgreSQL 16 · pgvector · Redis 7 · 可选 Kafka | [工具](backend/app/tools/) · [任务](backend/app/runs/) · [事件](backend/app/events/) |
| 部署与追踪 | Docker Compose · Kubernetes · KEDA · OpenTelemetry · Grafana | [deploy](deploy/) |
| 测试 | pytest · Vitest · k6 · GitHub Actions | [CI](.github/workflows/ci.yml) · [压测](loadtest/) |

## 快速开始

在可信的本地开发机上运行两个 Agent 和员工工作台。先安装 Python 3.12 和 3.11、Node.js 24 及 Docker Compose，再从新克隆的仓库根目录执行以下命令。

```bash
cp .env.example .env
cp backend/.env.example backend/.env
cp backend/.env.customer.example backend/.env.customer
docker compose up -d --wait redis postgres

python3.12 -m venv backend/.venv
backend/.venv/bin/python -m pip install -r backend/requirements.txt
python3.11 -m venv ai-sql-agent/.venv
ai-sql-agent/.venv/bin/python -m pip install -e './ai-sql-agent[dev]'
(cd frontend && npm ci)
```

在 `backend/.env` 中配置[模型和密钥](docs/setup.md#choose-a-model-provider)，取消示例中端口为 5433 的 `POSTGRES_DSN` 的注释。将 `REDIS_URL` 设为 `redis://:<password>@127.0.0.1:6379/0`，密码取自根目录 `.env` 中的 `REDIS_PASSWORD`。员工端演示使用以下配置。

```dotenv
APP_ENV=development
AI_HELPDESK_INSTANCE=staff
AI_HELPDESK_PUBLIC_ORIGIN=http://localhost:5173
SQL_AGENT_TRANSPORT=a2a
AI_HELPDESK_EVENT_LOG=full
AI_HELPDESK_TOOL_LOOP=on
```

在 `backend/.env` 中设置仅供本地登录的 `AI_HELPDESK_DEMO_ADMIN_LOGIN` 和 `AI_HELPDESK_DEMO_ADMIN_PASSWORD`。完整事件日志会保存消息原文，请使用示例数据。SQL Agent 单独配置模型，未配置时使用[模拟模型](ai-sql-agent/README.zh-CN.md)。

```bash
scripts/dev-all.sh
```

在 [localhost:5173](http://localhost:5173) 登录，进入对话并打开 **System Explorer**，即可查看查询过程。

## 文档

- **配置与接口** · [安装与 API](docs/setup.md) · [SQL Agent](ai-sql-agent/README.zh-CN.md) · [A2A 契约](a2a-contract/README.zh-CN.md)
- **运行与维护** · [架构详解](docs/architecture.md) · [部署边界](docs/deployment-boundaries.zh-CN.md) · [对话事件日志](docs/ops/turn-event-log.md) · [任务恢复](docs/design/durable-agent-runs.md)
- **评测与验收** · [端到端测试](docs/evaluation/end-to-end.md) · [检索与生成](docs/evaluation/kb-full-chain.md) · [发布验收](acceptance/README.md)

<details>
<summary>AI 辅助开发</summary>

[后端测试](.claude/skills/test-backend/SKILL.md)在临时副本中运行。[只读 MCP 服务](backend/scripts/dev_mcp_server.py)用于查看开发环境的对话记录。[Claude 评审](.github/workflows/claude-review.yml)给出合并建议，[CI](.github/workflows/ci.yml) 用同一份契约检查两个 Agent。

</details>
