# 架构图

README 使用手写的动态图 [architecture.svg](architecture.svg)；[Archify 总览图](diagrams/README.md) 保留可编辑 JSON、交互 HTML 和静态 SVG。
本页以 GitHub 原生支持的 Mermaid 补充请求链路、路由、存储与部署细节；修改架构时需同步更新两处。

仓库里有三部分：客服 Agent（`backend/`、`frontend/`，本页讲的就是它）、SQL Agent（`ai-sql-agent/`，见它的 [README](../ai-sql-agent/README.zh-CN.md) 和[设计说明](../ai-sql-agent/docs/design.zh-CN.md)），以及两者之间的 A2A 契约（`a2a-contract/`，见 [README](../a2a-contract/README.zh-CN.md)）。两个后端是两个服务，各用各的 Python 环境，中间只走 A2A 或 HTTP `/query`；契约的 schema 和 fixtures 由两侧测试读同一个提交上的那一份。动态图展示员工端如何并行查询业务数据和知识库、核验证据并衔接下一轮对话。Compose 中的客户实例关闭了 SQL 委派。

## 1. 总体架构

```mermaid
flowchart LR
    U[员工] --> FE[员工工作台<br/>React + TS]
    C[客户端] --> NG[Nginx :80]
    FE -->|/api/* · SSE| APP[员工实例<br/>FastAPI]
    NG --> CUS[客户实例<br/>同一镜像]
    APP & CUS --> AUTH[HMAC 令牌校验 + 每用户限流]

    APP & CUS --> R[(Redis<br/>工作记忆 · 限流计数<br/>熔断与路由扣分共享状态)]
    APP & CUS --> PG[(PostgreSQL + pgvector<br/>知识向量 / 情景记忆 / 画像<br/>工单 / 审计日志)]
    APP & CUS --> LLM[[对话模型<br/>Anthropic / OpenAI 两套协议<br/>控制台可在线切换]]
    APP & CUS --> EMB[[Embedding / Rerank API<br/>没配时用本地向量 / LLM 重排]]
    APP -->|A2A message/stream<br/>或 HTTP /query| SQL[[ai-sql-agent/ 下的 SQL Agent<br/>规划 · 写 SQL · 执行 · 自修]]

    APP & CUS -->|/metrics| P[Prometheus]
    APP & CUS -->|OTLP trace| OC[OTel Collector] --> TP[Tempo]
    APP & CUS -->|JSON 日志| PT[Promtail] --> LK[Loki]
    P & TP & LK --> GF[Grafana]

    classDef store fill:#1e293b,stroke:#475569,color:#e2e8f0
    class R,PG store
```

客户实例和员工实例是同一个镜像，配置不同（完整对照见第 6 节）：最要紧的两处是不委派 SQL Agent（`SQL_AGENT_URL` 留空），关掉跨会话记忆（它的 user_id 取自请求体）。委派走哪条传输由 `SQL_AGENT_TRANSPORT` 决定：`a2a` 走 `message/stream`，把下游每个阶段实时转给工作台；默认的 `query` 调同步的 `POST /query`，没有进度事件。

对外接口：`/chat`、`/chat/stream`、`/auth/token`、`/search`、`/skills`、`/sops`、
`/knowledge/*`、`/tickets`、`/conversations/{conv_id}`、`/eval/run`、`/eval/promote`、`/admin/model*`、`/health`、`/monitor`、`/metrics`。

## 2. `/chat` 主链路

```mermaid
flowchart TD
    A[请求进入] --> A2[HMAC 令牌推导 user_id<br/>每用户限流]
    A2 --> B[读取三级记忆]
    B --> C{意图识别}
    C -->|规则锚点命中且不冲突| D[快通道<br/>零模型调用]
    C -->|否则| E[三路投票<br/>规则 10% + Embedding 20% + LLM 70%]
    D --> F[按意图和实体决定这一轮用哪些工具<br/>纯规则判断]
    E --> F
    F --> G[知识检索]
    F --> W[委派 SQL Agent 查业务数据<br/>A2A 或 /query]
    G -->|快通道| G1[直接检索<br/>跳过改写与重排]
    G -->|完整链路| G2[改写成三个子查询 → 每个子查询稠密 + 关键词并行召回<br/>真模型 RRF，本地向量关键词优先 → 去重<br/>→ cross-encoder 重排，没配时 LLM 重排]
    G2 --> G3{依据够吗<br/>LLM 判定或分数阈值}
    G3 -->|不够| G4[针对缺口再检索一轮]
    W --> W1[证据判定<br/>success/partial 且无风险、无降级才算证据]
    G1 & G3 & G4 & W1 --> J[领域打分路由]
    J --> K{置信度够吗}
    K -->|意图落到 OTHER 且置信度低| L[澄清追问]
    K -->|够| M[主专家 + 辅助专家并行执行<br/>按路由分选副本，注入各自的 SOP<br/>工具循环打开时可自己补查，每轮最多 3 次模型调用]
    M --> N[答案策略守卫逐句检查<br/>无依据的价格/时效承诺替换成安全说法]
    N --> O{专家声明要人工？<br/>三路置信度都达标？}
    O -->|要人工 / 不达标| P[转人工 → 建工单<br/>四态状态机 + outbox 通知]
    O -->|否| Q[返回回复]
    Q --> S[写入记忆 · 异步更新画像]
    S --> S2[对话审计原文留档]
    S2 --> T[Monitor 采集 → 路由扣分写回]
```

知识检索和委派查库在专家运行之前就并发跑完，查不查由规则决定。工具循环（`AI_HELPDESK_TOOL_LOOP`，默认关）打开后，专家读完这些资料还缺东西时，可以通过 function calling 自己再调同样的两个工具：每个专家每轮最多 3 次模型调用、1 次由模型发起的委派，模型只填查询词、身份由服务端注入，报价意图不许查库，和预取相同的查询直接复用，墙钟上限按最慢工具的超时推算，规则预取那次委派已经超时就不再委派；工具的任何失败都作为结果交还模型。关着时每一轮的模型调用次数可预期。开放式的循环（规划 SQL、出错自修）在 SQL Agent 里，由钉住版本的契约约束。模型服务不可用时这一轮返回"没有作答"，不建工单。

轨迹 A/B（[评测记录](evaluation/tool-loop-ab.md)）第二轮 10 道打开门槛全过：规则漏掉数据的 B 类问题从 0/30 轮拿到数据变成 26/30，没有越权调用、没有编造数字，所以员工实例上打开了循环，客户实例保持关闭。

每一轮从开始到结束发生的事——上图的每个节点、每次模型调用（意图、改写、重排、作答、摘要、画像，带用途和 token）、每次工具调用、守卫替换、转人工和工单、最终回答，以及没答完、模型不可用、客户端中途断开——都按顺序记成事件（`AI_HELPDESK_EVENT_LOG`，默认关）。记日志不在回答路径上等任何 I/O，写不进去只丢日志、不影响回答；每轮结束时拿内存里的事件投影一次，和真正发出去的响应比（影子校验），对不上只记日志和指标。见第 4 节。

## 3. Agent 阵容与路由

```mermaid
flowchart TD
    I[意图 + 实体 + 关键词] --> S[领域打分]

    S --> T["产品与安装 Agent<br/>TechnicalAgent"]
    S --> B["报价与账款 Agent<br/>BillingAgent"]
    S --> O["订单履约 Agent<br/>OrderAgent"]
    S -.三个专家都不达标.-> G["展厅接待 Agent<br/>GeneralAgent（兜底）"]

    T -.执行失败.-> G
    B -.执行失败.-> G
    O -.执行失败.-> G

    S -.明确要求人工 / CRITICAL.-> H["运营升级通道<br/>不是 LLM Agent"]

    subgraph SK[按 Agent 类型隔离注入的 SOP]
        SK1[technical_support/SKILL.md]
        SK2[billing_support/SKILL.md]
        SK3[order_logistics/SKILL.md]
        SK4[general_customer_service/SKILL.md]
    end
    SK1 -.-> T
    SK2 -.-> B
    SK3 -.-> O
    SK4 -.-> G
```

要点：

- **三个专家按领域分竞争主 Agent**，General 只拿固定基准分，不参与专家域竞争。
- 跨域问题里分数不低于 0.45、且不低于主专家 55% 的其他专家升为**辅助 Agent**，与主 Agent 并行执行后合并结果。并行的结果一次性返回，单个专家的回答才逐句流式输出。
- 每种类型默认起两个实例（`AI_HELPDESK_AGENT_REPLICAS`）。路由分 = (成功率 × 0.7 + 延迟分 × 0.3) × (1 − 监控扣分)；成功率低于 90% 或变慢时 Monitor 扣分，最多 0.9，流量自动倒向同类型的健康实例，同分时轮询。
- 专家在回答末尾用 `[[handoff:yes|no]]` 声明要不要人工，这个标记在流里就被摘掉；声明要人工时自评置信度降到 0.65，低于 0.70 的门槛。标记缺失时退回关键词判断。
- 查过资料的轮次，模型写的正文不发给客户，发的是程序排版的记录和政策原文。还缺资料时专家再写一个 `[[ask:order_no,photo]]` 这样的标记，取值是封闭列表（`_ASKABLE`），由程序用固定句式追问；要转人工时不追问。
- 流式输出到一半失败时不降级重跑（已经发出去的内容收不回来），如实报告没有答完。
- Skill 按 `agents` 和 `keywords` 匹配，避免不同领域的规则互相污染。

## 4. 数据与存储

```mermaid
flowchart LR
    subgraph Redis
        WM[工作记忆<br/>当前会话最近消息<br/>TTL 24h]
        SUM[会话摘要<br/>压缩后写入]
        CB[熔断状态 · 路由惩罚<br/>限流计数（多实例共享）]
    end
    subgraph PG[PostgreSQL + pgvector]
        KD[(kb_documents<br/>文档原文 · 来源 · 分类)]
        KB[(kb_chunks<br/>RAG 知识库切片向量)]
        EP[(memory_episodic<br/>历史会话摘要)]
        UP[(memory_profile<br/>用户画像，每用户单条)]
        TK[(tickets<br/>人工工单，四态)]
        TN[(ticket_notifications<br/>工单通知待发送记录)]
        CL[(conversation_log<br/>审计原文 append-only)]
        SM[(storage_meta<br/>库里的向量是哪个模型算的)]
        TE[(turn_events<br/>一轮的事件日志<br/>原文 30 天 · 结构 180 天)]
    end
    subgraph 文件
        SK[skills/*/SKILL.md<br/>可热加载]
        BL[data/eval/baseline.json<br/>评测基线]
        MS[data/runtime/model_settings.json<br/>控制台保存的模型连接，权限 0600]
    end

    WM -->|满 15 条触发 LLM 摘要压缩| SUM
    SUM --> EP
    KD --> KB
    TK -->|配了 webhook 时入队| TN
    CL -.->|turn_id| TE
    TK -.->|turn_id| TE
```

`turn_events` 的主键是 `turn_id + seq`：`turn_id` 由服务端生成（`request_id` 在客户实例上由客户端决定，不能当主键），seq 在进程里分配，写入重试时同一条事件还是同一个主键，`ON CONFLICT DO NOTHING` 天然幂等。每条事件分成结构（`data`：枚举、数字、id、哈希）和原文（`body`：客户、模型、知识库、业务系统说的话）两半；原文员工实例 30 天、客户实例 14 天后由服务自己清空，结构留半年。两个实例共用这张表，按 `instance` 列分开，每个查询都带它。审计和工单各有一个 `turn_id` 指回那一轮（Postgres 上记在旁边的 `conversation_log_turns`、`ticket_turns` 里，不给原表加列：两个实例共用一个库，还没升级的那个实例和回滚用的旧镜像都按 `SELECT *` 读原表）：工作台刷新之后、工单详情里，都按它从 `GET /turns/{turn_id}` 取回那一轮的路由和经过。备份只带这张表的结构，不带数据。

这份日志也是持久执行的数据基础：每一步的原始输出和工具结果都在，循环状态可以从事件纯函数地重建（`app/events/replay.py` 的 `rebuild_loop_state`），在途的工具调用看得出来，幂等键（`turn_id:call_id`）已经记在 `tool_started` 上。同步落盘、租约和续跑还没有做。

## 5. 监控与评测闭环

```mermaid
flowchart LR
    AG[Agent 实例] -->|成功率 / 延迟| MON[Monitor]
    TL[工具] -->|熔断状态 / 连续失败| MON
    MON -->|Z-score 异常检测| AL[告警]
    MON -->|monitor_penalty| RT[路由评分]
    RT -->|绕开劣化实例| AG

    EV[/eval/run/] --> ORC[真实调用编排器]
    ORC --> JG[LLM-as-Judge<br/>相关性/准确性/完整性/有用性]
    JG --> CMP{对比存档基线}
    CMP -->|退化超阈值| REG[回归项]
    CMP -->|显式 promote 才更新| BL[(baseline.json)]
```

**基线只在显式 `/eval/promote` 时更新**——每跑完一次就覆盖的话，
"相比基线退化"永远为空。

**工具循环另有一套轨迹评测**（`scripts/run_trajectory_eval.py`）：40 条用例，每条只做一次准备阶段，
规则组和循环组从同一个请求分别作答，订单数据走读 a2a-contract 夹具的桩。打分是确定性规则
（资料到没到手、该调的调了没有、参数对不对、多余调用、编造数字），可选再加 LLM 评审，
按 6 道门槛决定开不开。线上由 Prometheus 的 `agent_loop_*` 指标看每轮的模型调用次数、
每个工具的结局、被要求直接作答和退回单次生成的次数。

## 6. 部署结构

```mermaid
flowchart TD
    subgraph compose[docker compose up]
        FE[ai-helpdesk-frontend<br/>127.0.0.1:5174]
        APP[ai-helpdesk-app 员工实例<br/>127.0.0.1:8080→8000]
        CUS[ai-helpdesk-customer 客户实例<br/>127.0.0.1:8081→8000]
        NG[ai-helpdesk-nginx<br/>:80]
        R[redis]
        PG[postgres<br/>pgvector 扩展]
        P[prometheus<br/>:9090]
        OC[otel-collector]
        TP[tempo]
        LK[loki]
        PT[promtail]
        GF[grafana<br/>:3000]
        SQL[ai-helpdesk-sql-agent<br/>只在 sql-net，无宿主机端口]
    end
    FE -->|/api/ 走 sql-net| APP
    NG --> CUS
    APP & CUS --> R
    APP & CUS --> PG
    APP & CUS --> OC --> TP
    APP -->|sql-net，带 API Key| SQL
    SQL --> OC
    PT --> LK
    P & TP & LK --> GF
```

SQL Agent（代码在 `ai-sql-agent/`）是这套 compose 里的 `sql-agent` 服务，按生产模式启动（就绪检查不过就不起来），只认 API Key。它只挂自己的网络 `sql-net`，**不发布宿主机端口**：发布了的话，任何容器都能经 `host.docker.internal` 连到它。`sql-net` 上还有员工实例（排队模式下连同它的 worker）、工作台、Prometheus 和 OTel Collector；客户实例、Nginx 和 Postgres 不在上面——Postgres 用超级用户连，挂上来就成了从客户实例进 `sql-net` 的跳板。工作台只挂 `sql-net`。所以客户实例到 SQL Agent 有两道：网络连不到，手里也没有 Key。

它的状态（审计和反馈、运行记录、对话记忆、页面保存的模型连接）是 SQLite，在 `sql-agent-state` 卷里，不放进客服的 Postgres；只开一个副本。模型配置在它自己的 `deploy/sql-agent/sql-agent.env`，不和 `backend/.env` 共用（它也认不带前缀的 `OPENAI_API_KEY`）。语义层和四个业务库在 `deploy/sql-agent/data/`，只读挂载。

共 13 个服务。只有 Nginx 的 80 端口对外，其余端口只绑本机：员工实例和工作台背后没有 API key，不能直接开放给其他机器。两个实例共用 Redis 和 PostgreSQL，并挂同一个模型设置目录：员工工作台保存模型连接后，客户实例几秒内跟上。观测栈（Collector / Tempo / Loki / Promtail / Grafana）与业务无耦合，不需要时删掉对应 service 即可，应用侧只是少了 trace 上报目标。

两个后端实例是同一个镜像、同一套 Redis 和 Postgres，区别在配置：

| | 员工实例 `ai-helpdesk-app` | 客户实例 `ai-helpdesk-customer` |
|---|---|---|
| 入口 | `127.0.0.1:8080`；工作台 `127.0.0.1:5174` 经 Docker 内网转发到它 | Nginx 的 80（`127.0.0.1:8081` 只给本机排障） |
| 模型设置 | 本机控制台可改 | 只读（`AI_HELPDESK_MODEL_SETTINGS_EDITABLE=false`），几秒内跟上员工实例保存的设置 |
| 跨会话记忆 | 开：读写 `memory_episodic` / `memory_profile` | 关（`ENABLE_CROSS_SESSION_MEMORY=false`），只留当前会话记忆 |
| SQL Agent | 订单类问题委派给 `http://sql-agent:8000`（经 `sql-net`，Key 是 `backend/.env` 的 `SQL_AGENT_API_KEY`） | 不接（`SQL_AGENT_URL`、`SQL_AGENT_API_KEY` 都留空，也不在 `sql-net` 上），订单类问题只走知识库 |
| 工具循环 | 看 `backend/.env` 里的 `AI_HELPDESK_TOOL_LOOP` | 写死关（`AI_HELPDESK_TOOL_LOOP=off`） |
| 事件日志 | 原文默认留 30 天，读接口开 | 原文留 14 天，读接口关（`AI_HELPDESK_EVENT_LOG_READ=off`） |
| API key | 无（只绑本机） | `backend/.env.customer` 里配了 `AI_HELPDESK_API_KEY` 后，工单、对话、知识库等端点要 `X-API-Key`，`/chat` 开放 |

客户拿不到订单数据只靠"客户流量必须进客户实例"这一层：委派闸门本身不区分员工和客户。

挂载 `./backend/skills`（热加载 SOP）、`./backend/data/eval`（评测基线）、`./backend/data/runtime`（模型设置）、
`./backend/logs`（供 Promtail 采集）。

前端容器的 Nginx 用变量 + `resolver` **在请求时**解析后端地址而不是启动时：
否则后端还没就绪，前端容器会直接 `[emerg] host not found` 起不来，
后端重启换 IP 后又会一直打到旧地址。

## 7. 排队模式（可恢复的运行）

`AI_HELPDESK_RUN_MODE=queued` 时一轮对话不再跑在请求里：API 把它记成一个 run（Postgres），派发给 worker（Redis Streams），客户端从一条能续读的帧流里拿进度和回答。设计、取舍和故障处理见 [durable-agent-runs.md](design/durable-agent-runs.md)。

```mermaid
sequenceDiagram
    participant C as 客户端
    participant A as API（ROLE=api）
    participant PG as Postgres agent_runs
    participant RS as Redis Streams
    participant W as Worker（ROLE=worker）
    C->>A: POST /chat/stream（Idempotency-Key）
    A->>PG: INSERT run（queued）
    A->>RS: XADD ai-helpdesk:runs:{instance}
    A-->>C: event: run（run_id）
    W->>RS: XREADGROUP（消费组 workers）
    W->>PG: 条件 UPDATE 抢租约（attempt+1）
    W->>RS: XADD 帧 attempt / progress / meta / routing / delta
    RS-->>A: XREAD（帧流）
    A-->>C: 每帧带 id:，断线后带 Last-Event-ID 续读
    W->>PG: 写提交点（回答已定）
    W->>PG: 工单 / 审计（按 run 去重）
    W->>RS: 工作记忆（按 run 只写一次）
    W->>PG: 写结局（带栅栏）
    W->>RS: XADD result，XACK
    A-->>C: event: result
```

部署上，每个实例拆成 api 和 worker 两份，同一个镜像、只差 `AI_HELPDESK_ROLE`：

```mermaid
flowchart LR
    subgraph k8s[deploy/k8s（kind 上验证）]
        AS[api-staff ×2] & AC[api-customer]
        WS[worker-staff 1..4] & WC[worker-customer 1..2]
        K[KEDA<br/>按派发流的 pending + lag 扩缩]
        R[(redis<br/>AOF)]
        PG[(postgres<br/>pgvector)]
    end
    AS --> R & PG
    WS --> R & PG
    AC --> R & PG
    WC --> R & PG
    K -.->|ai-helpdesk:runs:staff| WS
    K -.->|ai-helpdesk:runs:customer| WC
```

两个实例的派发流、run 存储（每条查询都带实例）和 worker 都是分开的：员工那边的 worker 能委派查订单，它领不到客户的问题。

### 事件日志走 Kafka（可选）

`AI_HELPDESK_EVENT_SINK=kafka` 时，每一轮的事件不直接写 `turn_events`，而是发进 Kafka；两个消费组各读各的。
只有事件日志走 Kafka——它只追加、有几个读的一方、要能回放；派发和帧流仍在 Redis（理由见
[durable-agent-runs.md](design/durable-agent-runs.md) 的"The event log on Kafka"）。

```mermaid
flowchart LR
    W[worker / API<br/>EventWriter] -->|key conv_id| T[(ai-helpdesk.turn-events.staff<br/>6 个分区，留 7 天)]
    T --> P[投影消费者<br/>写库后才提交 offset]
    T --> S[采样消费者<br/>一轮结束才判断]
    P --> PG[(turn_events)]
    P -.->|解不开、库拒收| D[(… .dlq)]
    S --> E[(eval_candidates)]
    PG --> R[读接口 / 控制台 / 保留期 / forget]
    K[KEDA<br/>按消费组积压] -.->|最多 = 分区数| P
```

投影按主键去重、跳过删除请求删过的会话（`forgotten_conversations`），所以随时可以换一个消费组从头重建；
采样换了规则就换一个消费组，新旧两份候选并排。客户实例和员工实例各一个 topic。
