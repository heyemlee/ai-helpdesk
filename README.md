<div align="center">

# AI Helpdesk

**An AI support desk that shows the source behind each answer.**

AI Helpdesk checks order status against business records and answers warranty questions from published policies. Staff can inspect the exact SQL results and policy excerpts behind a reply, then pick up the case when it needs a human decision.

[![Python](https://img.shields.io/badge/Python-3.12_%C2%B7_3.11-3776AB?style=flat-square&logo=python&logoColor=white)](backend/Dockerfile)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.119_%C2%B7_0.141-009688?style=flat-square&logo=fastapi&logoColor=white)](backend/requirements.txt)
[![React](https://img.shields.io/badge/React-18-149ECA?style=flat-square&logo=react&logoColor=white)](frontend/package.json)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16_%2B_pgvector-4169E1?style=flat-square&logo=postgresql&logoColor=white)](docker-compose.yml)
[![Redis](https://img.shields.io/badge/Redis-7-FF4438?style=flat-square&logo=redis&logoColor=white)](docker-compose.yml)
[![A2A](https://img.shields.io/badge/A2A_0.2-contract_v1.18-6E56CF?style=flat-square)](a2a-contract/README.md)
[![CI](https://github.com/heyemlee/ai-helpdesk/actions/workflows/ci.yml/badge.svg)](https://github.com/heyemlee/ai-helpdesk/actions/workflows/ci.yml)

[Architecture](#architecture) · [Key results](#key-results) · [Core design](#core-design) · [Tech stack](#tech-stack) · [Quick start](#quick-start) · [Docs](#docs) · [简体中文](README.zh-CN.md)

</div>

<p align="center">
  <img src="docs/screenshots/chat.webp" width="960" alt="System Explorer traces order SO-24817 through a repaired SQL query, then shows how the agent found and ranked the cabinet door warranty." />
  <br>
  <sub>20s · 1.5× playback with short pauses · Follow a SQL repair and a warranty lookup in System Explorer. Mock API and sample data.</sub>
</p>

## Architecture

“Where is my order, and are the doors still under warranty?” The staff console can check **order records and policy documents in parallel**. The next question can reuse the order number.

<p align="center">
  <img src="docs/architecture.svg" width="960" alt="The support agent selects knowledge search, the staff-only SQL agent or both. It checks the returned evidence before replying or opening a ticket. Redis supplies context for the next turn." />
</p>

- **Support.** The [support agent](backend/app/agents/agent_orchestrator.py) reads recent messages, identifies the request and routes it to order, technical or billing specialists. Low confidence can trigger a handoff with a ticket.
- **Evidence.** Knowledge search returns published passages. The [SQL agent](ai-sql-agent/README.md) streams query progress over [A2A](a2a-contract/README.md) and returns rows. The service [checks those rows](backend/app/core/evidence.py) before using them in a reply.
- **Follow-up.** Redis keeps the conversation in context. [System Explorer](frontend/src/components/SystemExplorer.tsx) can replay the turn, and [Cases](backend/app/tickets/cases.py) track missing details and recheck evidence when staff approve a draft.

The diagram follows the **staff instance**. In [Docker Compose](docker-compose.yml), the customer instance behind Nginx has SQL delegation disabled. Staff queries share one business data identity within a [single tenant](docs/deployment-boundaries.md).

## Key results

These benchmarks use test data. Each experiment links to its setup and full results.

| Experiment | Result | Test conditions |
| --- | --- | --- |
| [Policy retrieval](docs/evaluation/retrieval-remote-embedding.md) | **77 → 101** top-three hits out of 108 | Local vectors vs. Qwen3 embeddings on PostgreSQL, 52 documents |
| [Specialist tool use](docs/evaluation/tool-loop-ab.md) | **37.5% → 91.7%** evidence coverage on cases with missing data | 72 paired trials with replayed SQL results. Overall p95 answer time rose from 6.7 to 9.6 s |
| [Text2SQL](ai-sql-agent/benchmark/baseline/2026-10-16/README.md) | **94.7%** cross-database accuracy, **0.9%** silent errors overall | Three runs of 150 tasks on demo databases |
| [Worker recovery](docs/evaluation/chaos-drill.md) | **340/340** runs finished with no duplicate replies or tickets | Five fault drills, including 24 worker takeovers and 23 model-unavailable replies |
| [Queue scaling](docs/evaluation/load-test.md) | **42.8 → 7.5 s** end-to-end p95 latency | One vs. two workers, up to 120 runs/min with a mock model |

## Core design

### Agent orchestration

The [intent vote](backend/app/agents/turn_prep.py) combines rules, embeddings and a model. When a follow-up omits the order number, a specialist can look back in the conversation and [call a tool again](backend/app/agents/tool_loop.py). The optional loop allows three model calls per specialist by default. Specialists share four tool calls and one model-initiated SQL delegation per turn.

### Retrieval

- **Policy questions.** With remote embeddings, [knowledge search](backend/app/tools/knowledge_base.py) fuses pgvector and keyword rankings, reranks passages and can search once more for missing evidence. [Policy citations](backend/app/core/policy_completion.py) include the version, scope and effective dates.
- **Order questions.** The SQL agent plans one step per data source, checks table and column permissions with SQLGlot and runs read-only queries. It can repair a failed query twice. [Reply formatting](backend/app/core/business_facts.py) takes facts directly from verified result cells.

### Durable runs

Requests run inline by default. In [queued mode](docs/design/durable-agent-runs.md), PostgreSQL stores checkpoints and Redis Streams dispatches work. An attempt-specific lease lets a replacement worker take over safely. The console reconnects with `Last-Event-ID` to resume the reply.

## Tech stack

| Component | Technologies | Source |
| --- | --- | --- |
| Staff console | React 18 · TypeScript · Vite · TanStack Query · Tailwind CSS | [frontend](frontend/) |
| Support agent | Python 3.12 · FastAPI · asyncio · Pydantic · Anthropic · OpenAI | [backend](backend/) |
| Data agent | Python 3.11 · FastAPI · SQLGlot · psycopg · MCP | [ai-sql-agent](ai-sql-agent/) |
| Agent communication | A2A 0.2 · JSON-RPC · SSE · JSON Schema · shared test fixtures | [a2a-contract](a2a-contract/) |
| Search and state | PostgreSQL 16 · pgvector · Redis 7 · optional Kafka | [tools](backend/app/tools/) · [runs](backend/app/runs/) · [events](backend/app/events/) |
| Deployment and tracing | Docker Compose · Kubernetes · KEDA · OpenTelemetry · Grafana | [deploy](deploy/) |
| Testing | pytest · Vitest · k6 · GitHub Actions | [CI](.github/workflows/ci.yml) · [load tests](loadtest/) |

## Quick start

Run both agents and the console on a trusted development machine with Python 3.12 and 3.11, Node.js 24 and Docker Compose. Start in the root of a fresh checkout.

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

In `backend/.env`, set a [model provider and key](docs/setup.md#choose-a-model-provider), uncomment the sample `POSTGRES_DSN` on port 5433 and set `REDIS_URL` to `redis://:<password>@127.0.0.1:6379/0` using `REDIS_PASSWORD` from the root `.env`. Set these values for the staff demo.

```dotenv
APP_ENV=development
AI_HELPDESK_INSTANCE=staff
AI_HELPDESK_PUBLIC_ORIGIN=http://localhost:5173
SQL_AGENT_TRANSPORT=a2a
AI_HELPDESK_EVENT_LOG=full
AI_HELPDESK_TOOL_LOOP=on
```

Set `AI_HELPDESK_DEMO_ADMIN_LOGIN` and `AI_HELPDESK_DEMO_ADMIN_PASSWORD` in `backend/.env` for local sign-in only. The full event log stores message text, so use sample data. The SQL agent uses a [mock model](ai-sql-agent/README.md#develop) until configured separately.

```bash
scripts/dev-all.sh
```

Sign in at [localhost:5173](http://localhost:5173). Open **System Explorer** next to a conversation to inspect a lookup.

## Docs

- **Setup and API** · [Configuration](docs/setup.md) · [SQL agent](ai-sql-agent/README.md) · [A2A contract](a2a-contract/README.md)
- **Operations** · [Deployment boundaries](docs/deployment-boundaries.md) · [Turn event log](docs/ops/turn-event-log.md) · [Durable runs](docs/design/durable-agent-runs.md)
- **Evaluation** · [End-to-end tests](docs/evaluation/end-to-end.md) · [Retrieval and generation](docs/evaluation/kb-full-chain.md) · [Release acceptance](acceptance/README.md)

<details>
<summary>AI-assisted development</summary>

[Backend tests](.claude/skills/test-backend/SKILL.md) run in disposable copies. The [read-only MCP server](backend/scripts/dev_mcp_server.py) inspects development traces. [Claude review](.github/workflows/claude-review.yml) comments on pull requests, while [CI](.github/workflows/ci.yml) checks both agents against the same contract.

</details>
