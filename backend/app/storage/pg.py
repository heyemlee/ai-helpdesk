"""
Postgres 连接与 schema 管理（asyncpg）。

存储收敛：工单、对话审计、KB 向量、情景记忆、用户画像统一进一个
Postgres 库（pgvector 扩展做向量检索），替换掉 chromadb 容器和
两个 SQLite 文件。Redis 保持不动（工作记忆 / 限流 / 熔断共享）。

知识库片段同时建两套索引：稠密的 pgvector 列走语义匹配，稀疏的 tsvector
列（GIN 索引）走关键词字面匹配，两路在 KnowledgeBase 层用 RRF 融合。
tsvector 用 'simple' 配置——中文分词由 core/lexical.py 在写入前完成
（字符二元组），不依赖 zhparser/pg_bigm 这类需要单独编译的扩展。

片段之上还有一张文档表（policy_documents）：存导入时的原文、来源、时间和分类，
片段用 doc_id 指回去。它不参与检索，只回答"知识库里到底有哪些文档"。

维度契约：向量列的维度在建表时由当前 Embedder 决定。启动时校验现有
表的维度与配置一致，不一致直接抛错——静默把 256 维向量塞进 1536 维列
（或反过来）产生的是无意义的检索结果，宁可 fail fast 逼运维重建向量
（scripts/reembed.py：原地重算两张表的向量，文档和记忆的内容不动）。
维度相同、模型不同的情况这里看不出来，由 storage_meta 里记的向量来源把关，
见 vector_store.check_embedding_signature。

一轮对话的事件日志（turn_events）也在这里建表，读写和保留期见 app/events/。
"""
from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS tickets (
    id                TEXT PRIMARY KEY,
    conv_id           TEXT NOT NULL,
    user_id           TEXT NOT NULL,
    request_id        TEXT NOT NULL DEFAULT '',
    reason            TEXT NOT NULL,
    intent            TEXT NOT NULL DEFAULT '',
    urgency           TEXT NOT NULL DEFAULT '',
    answer_confidence DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    last_message      TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'open',
    created_at        DOUBLE PRECISION NOT NULL,
    updated_at        DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets (status, created_at);
CREATE INDEX IF NOT EXISTS idx_tickets_conv   ON tickets (conv_id);
-- 工单是转人工的哪一轮（turn_events）。**单独一张表，不在 tickets 上加列**：两个实例共用
-- 这个库，旧镜像（还没升级的那个实例、回滚用的镜像）按 `SELECT *` 读 tickets 再按字段
-- 名构造对象，表上多一列它就报错。老工单在这里没有行。
CREATE TABLE IF NOT EXISTS ticket_turns (
    ticket_id TEXT PRIMARY KEY,
    turn_id   TEXT NOT NULL
);

-- 每次转人工一行。一个会话的后续转人工沿用没关闭的工单（ticket_store.create 的 reuse_open），
-- 原因、原话和轮次记在这里，坐席才看得到又转了一次。第一次那一行的 id 就是工单号。
-- instance：两个实例共用工单表，沿用只认同一个实例建的；老工单没有行，所以从不沿用。
CREATE TABLE IF NOT EXISTS ticket_handoffs (
    id         TEXT PRIMARY KEY,
    ticket_id  TEXT NOT NULL,
    instance   TEXT NOT NULL DEFAULT '',
    turn_id    TEXT NOT NULL DEFAULT '',
    reason     TEXT NOT NULL,
    message    TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ticket_handoffs ON ticket_handoffs (ticket_id, created_at);

-- 工单通知的待发送记录（outbox）。与 tickets/ticket_store.py 的 SQLite 版同构，
-- 说明见那边。`ticket_id` 的唯一约束就是去重：同一次转人工只入队一次
-- （第一次存工单号，沿用工单的那几次存 ticket_handoffs.id），
-- 重试重发的是同一条记录（`id` 同时是发出去的 Idempotency-Key）。
CREATE TABLE IF NOT EXISTS ticket_notifications (
    id              TEXT PRIMARY KEY,
    ticket_id       TEXT NOT NULL UNIQUE,
    url             TEXT NOT NULL,
    payload         TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending',
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at DOUBLE PRECISION NOT NULL,
    last_error      TEXT NOT NULL DEFAULT '',
    created_at      DOUBLE PRECISION NOT NULL,
    updated_at      DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notif_due ON ticket_notifications (status, next_attempt_at);

CREATE TABLE IF NOT EXISTS conversation_log (
    seq         BIGSERIAL PRIMARY KEY,
    conv_id     TEXT NOT NULL,
    user_id     TEXT NOT NULL,
    request_id  TEXT NOT NULL DEFAULT '',
    role        TEXT NOT NULL,
    content     TEXT NOT NULL,
    agent_type  TEXT NOT NULL DEFAULT '',
    created_at  DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_convlog_conv ON conversation_log (conv_id, seq);
CREATE INDEX IF NOT EXISTS idx_convlog_time ON conversation_log (created_at);
-- 审计记录是哪一轮、哪个实例写的。turn_id 指回那一轮的事件；instance 分开两个实例的记录
-- （两个实例共用这张表，客户自己挑的 conv_id 可能撞上员工的会话）。和 ticket_turns 一样
-- 单独成表，不在 conversation_log 上加列，理由见上。没有行的记录（老记录、旧镜像写的）
-- 读出来两项都是空串
CREATE TABLE IF NOT EXISTS conversation_log_turns (
    seq      BIGINT PRIMARY KEY,
    turn_id  TEXT NOT NULL DEFAULT '',
    instance TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS policy_chunks (
    id           TEXT PRIMARY KEY,
    title        TEXT NOT NULL DEFAULT '',
    content      TEXT NOT NULL,
    chunk_index  INTEGER NOT NULL DEFAULT 0,
    total_chunks INTEGER NOT NULL DEFAULT 1,
    ingested_at  DOUBLE PRECISION NOT NULL,
    embedding    vector({dim}) NOT NULL,
    tokens       tsvector,
    doc_id       TEXT NOT NULL DEFAULT ''
);
-- 稀疏检索列。对已存在的老表补列（CREATE TABLE IF NOT EXISTS 不会改已有表），
-- 老数据的 tokens 为 NULL，由 KnowledgeBase.backfill_lexical 在启动时回填。
ALTER TABLE policy_chunks ADD COLUMN IF NOT EXISTS tokens tsvector;
CREATE INDEX IF NOT EXISTS idx_kb_tokens ON policy_chunks USING GIN (tokens);

-- 文档：人读的单位。与 storage/vector_store.py 的 SQLite 版同构，说明见那边。
-- 分片用 doc_id 指回来；老分片补出来的 doc_id 是空串，表示"还不知道属于哪篇"，
-- 由 KnowledgeBase.ensure_documents 在启动时归档。带常量默认值的 ADD COLUMN
-- 不重写表（PG 11+），已有的分片、向量和关键词索引一行不动。
ALTER TABLE policy_chunks ADD COLUMN IF NOT EXISTS doc_id TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_policy_chunks_doc ON policy_chunks (doc_id);
CREATE TABLE IF NOT EXISTS policy_documents (
    id           TEXT PRIMARY KEY,
    title        TEXT NOT NULL DEFAULT '',
    content      TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    origin       TEXT NOT NULL DEFAULT 'original',
    source_type  TEXT NOT NULL DEFAULT '',
    source_name  TEXT NOT NULL DEFAULT '',
    chunk_count  INTEGER NOT NULL DEFAULT 0,
    created_at   DOUBLE PRECISION NOT NULL,
    category     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_kb_docs_hash ON policy_documents (content_hash);
CREATE INDEX IF NOT EXISTS idx_kb_docs_created ON policy_documents (created_at);
-- 分类：工作台整理文档用，检索不看它。老表补出来是空串（未分类），同样不重写表。
ALTER TABLE policy_documents ADD COLUMN IF NOT EXISTS category TEXT NOT NULL DEFAULT '';

ALTER TABLE policy_documents ADD COLUMN IF NOT EXISTS policy JSONB NOT NULL DEFAULT '{{}}';
ALTER TABLE policy_documents ADD COLUMN IF NOT EXISTS policy_revision TEXT NOT NULL DEFAULT 'legacy';
CREATE TABLE IF NOT EXISTS memory_episodic (
    id        TEXT PRIMARY KEY,
    user_id   TEXT NOT NULL,
    conv_id   TEXT NOT NULL DEFAULT '',
    summary   TEXT NOT NULL,
    full_text TEXT NOT NULL DEFAULT '',
    ts        DOUBLE PRECISION NOT NULL,
    embedding vector({dim}) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_episodic_user ON memory_episodic (user_id, ts);

CREATE TABLE IF NOT EXISTS memory_profile (
    user_id TEXT PRIMARY KEY,
    conv_id TEXT NOT NULL DEFAULT '',
    profile TEXT NOT NULL,
    ts      DOUBLE PRECISION NOT NULL
);

-- 存储层自己要记的事。目前只有一条：库里的向量是哪个 Embedding 模型算的。
CREATE TABLE IF NOT EXISTS storage_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 一轮对话的事件日志（app/events/）。主键 (turn_id, seq)：seq 在进程里分配，写入重试时
-- 同一条事件还是同一个主键，ON CONFLICT DO NOTHING 天然幂等。data 只放代码自己产生的
-- 结构；body 是原文，到期清空成 NULL。两个实例共用这张表，按 instance 分开，每个查询都带它。
CREATE TABLE IF NOT EXISTS turn_events (
    turn_id     TEXT             NOT NULL,
    seq         INTEGER          NOT NULL,
    instance    TEXT             NOT NULL,
    conv_id     TEXT             NOT NULL,
    request_id  TEXT             NOT NULL DEFAULT '',
    type        TEXT             NOT NULL,
    agent       TEXT             NOT NULL DEFAULT '',
    step        SMALLINT,
    call_id     TEXT             NOT NULL DEFAULT '',
    ts          DOUBLE PRECISION NOT NULL,
    t_ms        DOUBLE PRECISION NOT NULL,
    v           SMALLINT         NOT NULL DEFAULT 1,
    data        JSONB            NOT NULL DEFAULT '{{}}'::jsonb,
    body        JSONB,
    PRIMARY KEY (turn_id, seq)
);
-- 列出一个会话的各轮；按时间清理和导出；客户拿着 X-Request-ID 报障时按它找那一轮
CREATE INDEX IF NOT EXISTS idx_turn_events_conv ON turn_events (instance, conv_id, ts);
CREATE INDEX IF NOT EXISTS idx_turn_events_ts   ON turn_events (instance, ts);
CREATE INDEX IF NOT EXISTS idx_turn_events_req  ON turn_events (request_id) WHERE type = 'turn_started';

-- 排队模式的 run（app/runs/）。状态只有这一份：Redis 里的派发消息和帧流都能从这里重建。
-- (instance, idempotency_key) 唯一：同一个 Idempotency-Key 重复提交拿到的是同一个 run。
-- 租约、栅栏和时间都用数据库的钟，说明见 app/runs/store.py。history 每次执行一条
CREATE TABLE IF NOT EXISTS agent_runs (
    run_id          TEXT             PRIMARY KEY,
    instance        TEXT             NOT NULL,
    idempotency_key TEXT             NOT NULL,
    conv_id         TEXT             NOT NULL,
    user_id         TEXT             NOT NULL,
    message         TEXT             NOT NULL,
    request_id      TEXT             NOT NULL DEFAULT '',
    transport       TEXT             NOT NULL DEFAULT '',
    status          TEXT             NOT NULL DEFAULT 'queued',
    attempt         INTEGER          NOT NULL DEFAULT 0,
    lease_owner     TEXT             NOT NULL DEFAULT '',
    lease_until     DOUBLE PRECISION NOT NULL DEFAULT 0,
    turn_id         TEXT             NOT NULL DEFAULT '',
    degrade_level   SMALLINT         NOT NULL DEFAULT 0,
    checkpoint      JSONB,
    result          JSONB,
    error           TEXT             NOT NULL DEFAULT '',
    history         JSONB            NOT NULL DEFAULT '[]'::jsonb,
    created_at      DOUBLE PRECISION NOT NULL,
    updated_at      DOUBLE PRECISION NOT NULL,
    dispatched_at   DOUBLE PRECISION NOT NULL,
    started_at      DOUBLE PRECISION,
    finished_at     DOUBLE PRECISION,
    UNIQUE (instance, idempotency_key)
);
-- 清扫：queued 太久没人领、租约过期太久的
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS case_context JSONB;
CREATE INDEX IF NOT EXISTS idx_runs_sweep    ON agent_runs (instance, status, dispatched_at);
CREATE INDEX IF NOT EXISTS idx_runs_finished ON agent_runs (instance, finished_at) WHERE finished_at IS NOT NULL;

-- 审计记录的去重键（排队模式下一轮可能跑不止一遍，审计只写一次）。和 conversation_log_turns
-- 一样单独成表，不在 conversation_log 上加列。键是 run 加角色
CREATE TABLE IF NOT EXISTS conversation_log_dedup (
    dedup_key TEXT   PRIMARY KEY,
    seq       BIGINT NOT NULL
);

-- 删除请求删掉的会话（events/ops.forget）。事件日志写进 Kafka 时（AI_HELPDESK_EVENT_SINK=kafka），
-- topic 里的副本删不掉、要等保留期到了才没；投影消费者回放时按这张表跳过，不把删掉的写回来。
-- 只记会话 id，不记是谁、为什么
CREATE TABLE IF NOT EXISTS forgotten_conversations (
    instance     TEXT             NOT NULL,
    conv_id      TEXT             NOT NULL,
    forgotten_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (instance, conv_id)
);

-- 评测候选（events/consumers.py 的采样消费者从 Kafka 挑出来的轮次）。只有结构：为什么挑中、
-- 这一轮的摘要；导出成用例时再按 turn_id 去事件日志取原文（scripts/replay_turns.py export）。
-- rules 是采样规则的版本：改了规则换一个版本、换一个消费组从头读，新旧两份并存
CREATE TABLE IF NOT EXISTS eval_candidates (
    instance   TEXT             NOT NULL,
    rules      TEXT             NOT NULL,
    turn_id    TEXT             NOT NULL,
    conv_id    TEXT             NOT NULL,
    turn_ts    DOUBLE PRECISION NOT NULL,
    sampled_at DOUBLE PRECISION NOT NULL,
    reasons    JSONB            NOT NULL,
    summary    JSONB            NOT NULL,
    PRIMARY KEY (instance, rules, turn_id)
);
CREATE INDEX IF NOT EXISTS idx_eval_candidates_time ON eval_candidates (instance, rules, sampled_at);
"""

# 数据量到十万级后再建 ivfflat/hnsw 索引；demo 阶段顺序扫描反而更快，
# 且 ivfflat 需要先有数据才能训练聚类中心。DDL 保留在注释里作为运维手册：
#   CREATE INDEX ON policy_chunks USING hnsw (embedding vector_cosine_ops);
#   CREATE INDEX ON memory_episodic USING hnsw (embedding vector_cosine_ops);


# 建表那一段的 advisory lock 的键（任取的一个常数，库里别的地方不用它）
_SCHEMA_LOCK = 7_284_620_011

# schema 里声明了哪些表、补了哪些列、建了哪些索引：只认行首的语句（注释里也写着
# "CREATE TABLE IF NOT EXISTS 不会改已有表"）
_TABLES = re.compile(r"^CREATE TABLE IF NOT EXISTS ([a-z_][a-z0-9_]*)", re.MULTILINE)
_INDEXES = re.compile(r"^CREATE INDEX IF NOT EXISTS ([a-z_][a-z0-9_]*)", re.MULTILINE)
_COLUMNS = re.compile(r"^ALTER TABLE ([a-z_][a-z0-9_]*) ADD COLUMN IF NOT EXISTS ([a-z_][a-z0-9_]*)",
                      re.MULTILINE)


async def _schema_complete(conn: asyncpg.Connection, schema: str) -> bool:
    """
    schema 声明的东西库里都有了没有。

    只在 current_schema() 里找：不带 schema 名的 CREATE TABLE 建在那里，而 to_regclass(名字)
    会沿整条 search_path 找。临时 schema 排在 public 前面时（scripts/eval_retrieval.py、测试），
    public 里现成的表会被当成"都在了"，建表被跳过，之后的读写全落到 public 的表上。
    """
    relations = _TABLES.findall(schema) + _INDEXES.findall(schema)
    columns = _COLUMNS.findall(schema)
    row = await conn.fetchrow(
        "SELECT"
        " (SELECT count(*) FROM unnest($1::text[]) AS r(name)"
        "   WHERE to_regclass(format('%I.%I', current_schema(), r.name)) IS NULL) AS relations,"
        " (SELECT count(*) FROM unnest($2::text[], $3::text[]) AS c(tbl, col) WHERE NOT EXISTS ("
        "   SELECT 1 FROM pg_attribute a"
        "   WHERE a.attrelid = to_regclass(format('%I.%I', current_schema(), c.tbl)) AND a.attname = c.col"
        "   AND NOT a.attisdropped)) AS columns,"
        " (SELECT count(*) FROM pg_extension WHERE extname = 'vector') AS vector",
        relations, [t for t, _ in columns], [c for _, c in columns],
    )
    return row["relations"] == 0 and row["columns"] == 0 and row["vector"] == 1


class Database:
    """asyncpg 连接池 + schema 初始化。所有 PG 存储实现共用一个池。"""

    def __init__(self, dsn: str, min_size: int = 1, max_size: int = 10):
        self._dsn = dsn
        self._min = min_size
        self._max = max_size
        self._pool: asyncpg.Pool | None = None

    async def connect(self, embedding_dim: int, verify_dim: bool = True) -> None:
        """
        建连接池并初始化 schema。

        verify_dim=False 只给 scripts/reembed.py 用：它连上来就是为了把维度对不上
        的向量重建掉，不能被这道校验挡在门外。
        """
        self._pool = await asyncpg.create_pool(
            self._dsn, min_size=self._min, max_size=self._max, timeout=10.0
        )
        await self._init_schema(embedding_dim, verify_dim)
        logger.info(f"Postgres 已连接，向量维度 {embedding_dim}")

    async def connect_pool(self) -> None:
        """只建连接池，不建表、不校验维度。给只读、只删事件日志的运维脚本用（scripts/turn_events.py）。"""
        self._pool = await asyncpg.create_pool(
            self._dsn, min_size=1, max_size=self._max, timeout=10.0
        )

    async def _init_schema(self, dim: int, verify_dim: bool = True) -> None:
        """
        建表、补列。几个进程同时起来时排队做，而且库里什么都不缺时一条 DDL 都不执行。

        两个问题都是排队模式下 k8s 一次起五六个 api 和 worker 时撞上的：

        - `CREATE EXTENSION / TABLE IF NOT EXISTS` 并不防并发——两个进程同时在一个新库上建，
          后提交的那个撞上系统表的唯一约束（pg_extension_name_index），进程起不来。所以先拿一把
          事务级的 advisory lock，排队做，锁在事务结束时自己放掉。
        - 排队之后又出了死锁：`ALTER TABLE … ADD COLUMN IF NOT EXISTS` 即使什么都不用加也要拿
          表上的排他锁，`CREATE INDEX IF NOT EXISTS` 要拿共享锁，后起的进程执行这段时，先起的进程
          已经在读写这些表了。所以先查目录：schema 里建的表、补的列、建的索引和 vector 扩展都在，
          整段跳过，一把表锁都不拿；缺了任何一样（新库、换了代码、老表要升级）才执行。
        """
        assert self._pool is not None
        schema = _SCHEMA.format(dim=dim)
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1)", _SCHEMA_LOCK)
                from app.storage.policy_migration import pg_rename, pg_seal
                await pg_rename(conn)
                if not await _schema_complete(conn, schema):
                    await conn.execute(schema)
                await pg_seal(conn)
                from app.tickets.case_schema import migrate
                await migrate(conn)
                from app.attachments.schema import migrate as migrate_attachments
                await migrate_attachments(conn)
                if not await conn.fetchval("SELECT 1 FROM helpdesk_migrations WHERE version='policy-evidence-v1'"):
                    await conn.execute("ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS policy_scope JSONB NOT NULL DEFAULT '{}'")
                    await conn.execute("ALTER TABLE ticket_case_state ADD COLUMN IF NOT EXISTS policy_scope JSONB NOT NULL DEFAULT '{}'")
                    await conn.execute("ALTER TABLE case_drafts ADD COLUMN IF NOT EXISTS evidence_version INTEGER NOT NULL DEFAULT 0")
                    await conn.execute("""
                        CREATE OR REPLACE FUNCTION helpdesk_evidence_approval() RETURNS trigger AS $$
                        BEGIN
                            IF NEW.status='approved' AND (NEW.evidence_version<>1 OR
                                current_setting('ai_helpdesk.evidence_approval',true) IS DISTINCT FROM 'on') THEN
                                RAISE EXCEPTION 'evidence_requires_current_approval' USING ERRCODE='55000';
                            END IF;
                            RETURN NEW;
                        END; $$ LANGUAGE plpgsql;
                        CREATE TRIGGER helpdesk_evidence_approval BEFORE UPDATE ON case_drafts
                        FOR EACH ROW EXECUTE FUNCTION helpdesk_evidence_approval();
                    """)
                    await conn.execute("INSERT INTO helpdesk_migrations VALUES('policy-evidence-v1')")
                if not await conn.fetchval("SELECT 1 FROM helpdesk_migrations WHERE version='staff-auth-v1'"):
                    from app.core.staff_schema import SCHEMA as staff_schema
                    await conn.execute(staff_schema)
                    await conn.execute("INSERT INTO helpdesk_migrations VALUES('staff-auth-v1')")
            if verify_dim:
                await self._check_vector_dim(conn, "policy_chunks", dim)
                await self._check_vector_dim(conn, "memory_episodic", dim)

    @staticmethod
    async def vector_dim(conn: asyncpg.Connection, table: str) -> int | None:
        """
        表里 embedding 列现在的维度；没有这张表返回 None。

        用 to_regclass 按当前 search_path 找表，不按表名在 pg_class 里搜：同一个库的
        别的 schema 里也可以有一张同名的表（scripts/eval_retrieval.py 就在临时 schema
        里建了一整套），按名字搜会拿到别人那张的维度。
        """
        row = await conn.fetchrow(
            "SELECT format_type(a.atttypid, a.atttypmod) AS t FROM pg_attribute a"
            " WHERE a.attrelid = to_regclass($1) AND a.attname = 'embedding'"
            " AND NOT a.attisdropped",
            table,
        )
        match = re.search(r"vector\((\d+)\)", (row["t"] if row else "") or "")
        return int(match.group(1)) if match else None

    @classmethod
    async def _check_vector_dim(cls, conn: asyncpg.Connection, table: str, expected: int) -> None:
        """现有表的向量维度必须与当前 Embedder 一致，否则 fail fast。"""
        actual = await cls.vector_dim(conn, table)
        if actual is not None and actual != expected:
            raise RuntimeError(
                f"表 {table} 的向量维度是 {actual}，当前 Embedder 是 {expected} 维。"
                f"换嵌入后端后库里的向量必须重建（历史向量已无意义）：\n"
                f"  python scripts/reembed.py          # 先看要重建什么\n"
                f"  python scripts/reembed.py --apply  # 重算向量并换上，文档内容不动\n"
                f"不要 DROP TABLE：分片没了，文档记录会在下次启动时被当成空壳清掉。"
            )

    # ── 查询封装 ──────────────────────────────────────────────────────────────

    def _require_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("Database 未连接，先调用 connect()")
        return self._pool

    async def execute(self, sql: str, *args: Any) -> str:
        async with self._require_pool().acquire() as conn:
            return await conn.execute(sql, *args)

    async def executemany(self, sql: str, args_list: list[tuple]) -> None:
        if not args_list:
            return
        async with self._require_pool().acquire() as conn:
            await conn.executemany(sql, args_list)

    async def fetch(self, sql: str, *args: Any) -> list[asyncpg.Record]:
        async with self._require_pool().acquire() as conn:
            return await conn.fetch(sql, *args)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        async with self._require_pool().acquire() as conn:
            return await conn.fetchval(sql, *args)

    async def fetchrow(self, sql: str, *args: Any) -> asyncpg.Record | None:
        async with self._require_pool().acquire() as conn:
            return await conn.fetchrow(sql, *args)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[asyncpg.Connection]:
        """一条连接上的一个事务。上面几个封装每次调用各取一条连接，凑不成事务。"""
        async with self._require_pool().acquire() as conn:
            async with conn.transaction():
                yield conn

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
