"""
转人工工单持久化。

核心问题：原来的转人工只有一句 logger.warning——用户被告知"已转交人工客服"，
但没有任何系统记录这件事，24h 后 Redis TTL 一过连对话都找不回来。
对客服产品来说 handoff 是核心业务动作，必须落库、可查询、可流转。

实现取舍：
  - SQLite + 标准库 sqlite3，不引入 ORM 和额外依赖。写入频率 = 转人工频率，
    远低于 SQLite 的写入能力；换 Postgres 是改这一个模块的事。
  - sqlite3 是同步库，所有操作放进线程池（asyncio.to_thread），
    与项目里其他同步库的处理方式一致，不阻塞事件循环。
  - 状态机只有 open → assigned → resolved / cancelled 四态，
    不做更细的流转——那是工单系统的事，这里只保证"转了就有记录"。
"""
from __future__ import annotations  # list 方法名会遮蔽内建 list 的注解求值

import asyncio
import logging
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

VALID_STATUSES = ("open", "assigned", "resolved", "cancelled")

# 合法的状态流转。open 可以直接 resolved（坐席秒处理）也可以 cancelled（用户撤回）。
_TRANSITIONS: dict[str, set[str]] = {
    "open":     {"assigned", "resolved", "cancelled"},
    "assigned": {"resolved", "cancelled", "open"},   # open：坐席退回队列
    "resolved": set(),
    "cancelled": set(),
}


# 还没处理完的工单。同一个会话里有这样一张，再转人工就沿用它，不新建
_UNFINISHED = ("open", "assigned")


def allowed_transitions(status: str) -> list[str]:
    """从某个状态能流转到哪些状态，按 VALID_STATUSES 的顺序。界面按它出按钮。"""
    targets = _TRANSITIONS.get(status, set())
    return [s for s in VALID_STATUSES if s in targets]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    id                TEXT PRIMARY KEY,
    conv_id           TEXT NOT NULL,
    user_id           TEXT NOT NULL,
    request_id        TEXT NOT NULL DEFAULT '',
    reason            TEXT NOT NULL,
    intent            TEXT NOT NULL DEFAULT '',
    urgency           TEXT NOT NULL DEFAULT '',
    answer_confidence REAL NOT NULL DEFAULT 0.0,
    last_message      TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'open',
    created_at        REAL NOT NULL,
    updated_at        REAL NOT NULL,
    turn_id           TEXT NOT NULL DEFAULT ''   -- 转人工的那一轮（app/events/）；老工单是空串
);
CREATE INDEX IF NOT EXISTS idx_tickets_status  ON tickets (status, created_at);
CREATE INDEX IF NOT EXISTS idx_tickets_conv    ON tickets (conv_id);

-- 每次转人工一行，说明见 storage/pg.py。第一次那一行的 id 就是工单号
CREATE TABLE IF NOT EXISTS ticket_handoffs (
    id         TEXT PRIMARY KEY,
    ticket_id  TEXT NOT NULL,
    instance   TEXT NOT NULL DEFAULT '',
    turn_id    TEXT NOT NULL DEFAULT '',
    reason     TEXT NOT NULL,
    message    TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ticket_handoffs ON ticket_handoffs (ticket_id, created_at);

-- 待发送记录（outbox）。工单落库和"通知出去了"是两件事，原先第二件没有任何
-- 记录：`_notify_ticket_webhook` 发一次、异常吞掉、连 HTTP 状态都不看。
-- 于是「客户被告知已转人工」和「值班的人真的收到了」之间没有任何东西连着。
--
-- `id` 同时是**幂等键**（随 Idempotency-Key 发出去），`ticket_id` 上的唯一索引
-- 保证同一个工单只入队一次——重试重发的是同一条记录，不是新造一条。
CREATE TABLE IF NOT EXISTS ticket_notifications (
    id              TEXT PRIMARY KEY,
    ticket_id       TEXT NOT NULL,
    url             TEXT NOT NULL,
    payload         TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending',
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL,
    last_error      TEXT NOT NULL DEFAULT '',
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_notif_ticket ON ticket_notifications (ticket_id);
CREATE INDEX IF NOT EXISTS idx_notif_due ON ticket_notifications (status, next_attempt_at);
"""

# 加列之前建的库要补的列。SQLite 的 ADD COLUMN 没有 IF NOT EXISTS，先看有没有再加
_ADDED_COLUMNS = {"turn_id": "TEXT NOT NULL DEFAULT ''"}

_HANDOFF_COLUMNS = "id, ticket_id, instance, turn_id, reason, message, created_at"
_LATER_HANDOFFS = ("SELECT ticket_id, id, turn_id, reason, message, created_at FROM ticket_handoffs"
                   " WHERE ticket_id {match} AND id <> ticket_id ORDER BY created_at, id")
# 列表按最近一次转人工排：沿用旧工单的客户又来找人，和新工单一样要排到前面
_LATEST_FIRST = ("ORDER BY COALESCE((SELECT MAX(h.created_at) FROM ticket_handoffs h WHERE h.ticket_id = t.id),"
                 " t.created_at) DESC")

NOTIFY_STATUSES = ("pending", "delivered", "failed")


@dataclass
class Delivery:
    """一条待发送/已发送的工单通知。`id` 同时是发给接收方的幂等键。"""

    id:              str
    ticket_id:       str
    url:             str
    payload:         str
    status:          str = "pending"
    attempts:        int = 0
    next_attempt_at: float = 0.0
    last_error:      str = ""
    created_at:      float = field(default_factory=time.time)
    updated_at:      float = field(default_factory=time.time)
    lease_owner:     str = ""


@dataclass
class Ticket:
    id:                str
    conv_id:           str
    user_id:           str
    reason:            str
    request_id:        str = ""
    intent:            str = ""
    urgency:           str = ""
    answer_confidence: float = 0.0
    last_message:      str = ""
    status:            str = "open"
    created_at:        float = field(default_factory=time.time)
    updated_at:        float = field(default_factory=time.time)
    # 转人工的那一轮。工单详情据此打开"这一轮的经过"；request_id 可能由客户端决定，对不上
    turn_id:           str = ""
    # create 沿用了已有的工单时，这一次转人工的 id、原因、原话和轮次；新建的是 None。不在这张表上
    again:             dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "conv_id": self.conv_id,
            "user_id": self.user_id,
            "request_id": self.request_id,
            "reason": self.reason,
            "intent": self.intent,
            "urgency": self.urgency,
            "answer_confidence": self.answer_confidence,
            "last_message": self.last_message,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "turn_id": self.turn_id,
        }


_TICKET_FIELDS = tuple(f.name for f in fields(Ticket) if f.name != "again")


def _ticket(row: Any) -> Ticket:
    """读出来的列只取 Ticket 有的：表上以后再加列，按 `**行` 构造对象的旧代码会报错，这里不重演。"""
    return Ticket(**{k: row[k] for k in _TICKET_FIELDS if k in row.keys()})


def _by_ticket(rows) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = {}
    for row in map(dict, rows):
        found.setdefault(row.pop("ticket_id"), []).append(row)
    return found


def _handoff_row(t: Ticket, ticket_id: str, instance: str) -> tuple:
    return (t.id, ticket_id, instance, t.turn_id, t.reason, t.last_message, t.created_at)


def _again(found: Ticket, t: Ticket) -> Ticket:
    """沿用 found；t 是这一次本来要建的那一张。"""
    return replace(found, again={"id": t.id, "turn_id": t.turn_id, "reason": t.reason, "message": t.last_message})


class TicketStore:
    """SQLite 工单存储。所有公开方法均为 async，内部走线程池。"""

    def __init__(self, db_path: str = "./data/tickets.db"):
        self._db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        # 单连接 + 锁：asyncio.to_thread 的线程池会在不同线程间轮转，
        # per-thread 连接会导致"创建线程"和"关闭线程"不一致而报错。
        # 工单写入频率 = 转人工频率，串行化完全无压力。
        self._db = sqlite3.connect(self._db_path, timeout=10.0, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(_SCHEMA)
            existing = {row["name"] for row in self._db.execute("PRAGMA table_info(tickets)")}
            for column, ddl in _ADDED_COLUMNS.items():
                if column not in existing:
                    self._db.execute(f"ALTER TABLE tickets ADD COLUMN {column} {ddl}")
            self._db.commit()

    def _conn(self) -> sqlite3.Connection:
        return self._db

    # ── 写入 ──────────────────────────────────────────────────────────────────

    async def create(
        self,
        conv_id: str,
        user_id: str,
        reason: str,
        request_id: str = "",
        intent: str = "",
        urgency: str = "",
        answer_confidence: float = 0.0,
        last_message: str = "",
        turn_id: str = "",
        ticket_id: str | None = None,
        reuse_open: bool = False,
        instance: str = "",
    ) -> Ticket:
        """
        建一张工单。ticket_id 不给就随机生成。

        给了 ticket_id（排队模式下由 run 推出来，app/runs/memo.deterministic_id）时插入是幂等的：
        同一个 run 重跑多少遍都只有这一张，已经有了就把那一张原样返回。

        reuse_open：同一个客户在同一个实例的同一个会话里已有没关闭的工单时，返回那一张，不新建；
        这一次的原因和原话另记一行（ticket_handoffs），并放在返回值的 again 里，由调用方再通知一次。
        查和建在一把锁里，两条消息同时转人工也只有一张。
        """
        ticket = Ticket(
            id=ticket_id or f"tk_{uuid.uuid4().hex[:12]}",
            conv_id=conv_id,
            user_id=user_id,
            reason=reason,
            request_id=request_id,
            intent=intent,
            urgency=urgency,
            answer_confidence=answer_confidence,
            last_message=last_message[:500],
            turn_id=turn_id,
        )
        if ticket_id or reuse_open:
            existing = await asyncio.to_thread(self._insert_once, ticket, reuse_open, instance)
            if existing is not None:
                logger.info(f"沿用已有工单: {existing.id} conv={conv_id}")
                return existing
        else:
            await asyncio.to_thread(self._insert, ticket)
        logger.info(f"工单已创建: {ticket.id} conv={conv_id} reason={reason[:60]}")
        return ticket

    def _insert(self, t: Ticket) -> None:
        with self._lock:
            self._insert_locked(t)

    async def unfinished(self, conv_id: str, user_id: str, instance: str = "") -> Ticket | None:
        """这个客户在这个实例的这个会话里还没关闭的工单，有几张时取最新的。"""
        return await asyncio.to_thread(self._unfinished, conv_id, user_id, instance)

    def _unfinished(self, conv_id: str, user_id: str, instance: str) -> Ticket | None:
        with self._lock:
            return self._unfinished_locked(conv_id, user_id, instance)

    def _unfinished_locked(self, conv_id: str, user_id: str, instance: str) -> Ticket | None:
        # 会话号可能由客户端给，只按它找会把别人的工单号报出去，所以连客户一起对
        row = self._conn().execute(
            "SELECT t.* FROM tickets t JOIN ticket_handoffs h ON h.id = t.id AND h.instance = ?"
            " WHERE t.conv_id = ? AND t.user_id = ? AND t.status IN (?, ?)"
            " ORDER BY t.created_at DESC LIMIT 1", (instance, conv_id, user_id, *_UNFINISHED),
        ).fetchone()
        return _ticket(row) if row else None

    def _insert_once(self, t: Ticket, reuse_open: bool, instance: str) -> Ticket | None:
        """插入；已经有该用的那一张就不插，返回它（插进去了返回 None）。"""
        with self._lock:
            existing = self._get_locked(t.id)
            if existing is not None:
                return existing
            if not reuse_open:
                self._insert_locked(t)
                return None
            conn = self._conn()
            done = conn.execute("SELECT ticket_id FROM ticket_handoffs WHERE id = ?", (t.id,)).fetchone()
            if done:        # 同一个 run 重跑：上次沿用了哪一张，这次还是那一张，哪怕它已经关了
                return _again(self._get_locked(done["ticket_id"]), t)
            found = self._unfinished_locked(t.conv_id, t.user_id, instance)
            try:
                conn.execute(f"INSERT INTO ticket_handoffs ({_HANDOFF_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                             _handoff_row(t, found.id if found else t.id, instance))
                if found:
                    conn.commit()
                    return _again(found, t)
                self._insert_locked(t)          # 和上面那一行一起提交
            except BaseException:
                conn.rollback()     # 只留下转人工那一行的话，重试会去找一张不存在的工单
                raise
            return None

    def _insert_locked(self, t: Ticket) -> None:
        conn = self._conn()
        conn.execute(
            "INSERT INTO tickets (id, conv_id, user_id, request_id, reason, intent,"
            " urgency, answer_confidence, last_message, status, created_at, updated_at, turn_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (t.id, t.conv_id, t.user_id, t.request_id, t.reason, t.intent,
             t.urgency, t.answer_confidence, t.last_message, t.status,
             t.created_at, t.updated_at, t.turn_id),
        )
        conn.commit()

    async def handoffs(self, ticket_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """工单 id → 建单之后又转的那几次，旧的在前。第一次就在工单自己的字段里，不重复给。"""
        def read():
            with self._lock:
                return self._conn().execute(
                    _LATER_HANDOFFS.format(match=f"IN ({','.join('?' * len(ticket_ids))})"), ticket_ids).fetchall()
        return _by_ticket(await asyncio.to_thread(read)) if ticket_ids else {}

    async def update_status(self, ticket_id: str, status: str) -> Ticket:
        """按状态机流转工单。非法流转抛 ValueError。"""
        if status not in VALID_STATUSES:
            raise ValueError(f"非法状态: {status}，可选 {VALID_STATUSES}")
        return await asyncio.to_thread(self._update_status, ticket_id, status)

    def _update_status(self, ticket_id: str, status: str) -> Ticket:
        with self._lock:
            return self._update_status_locked(ticket_id, status)

    def _update_status_locked(self, ticket_id: str, status: str) -> Ticket:
        conn = self._conn()
        row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if row is None:
            raise KeyError(ticket_id)
        current = row["status"]
        if status != current and status not in _TRANSITIONS.get(current, set()):
            raise ValueError(f"工单 {ticket_id} 不允许从 {current} 流转到 {status}")
        conn.execute(
            "UPDATE tickets SET status = ?, updated_at = ? WHERE id = ?",
            (status, time.time(), ticket_id),
        )
        conn.commit()
        return self._row_to_ticket(
            conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        )

    # ── 查询 ──────────────────────────────────────────────────────────────────

    async def get(self, ticket_id: str) -> Ticket | None:
        return await asyncio.to_thread(self._get, ticket_id)

    def _get(self, ticket_id: str) -> Ticket | None:
        with self._lock:
            return self._get_locked(ticket_id)

    def _get_locked(self, ticket_id: str) -> Ticket | None:
        row = self._conn().execute(
            "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
        ).fetchone()
        return self._row_to_ticket(row) if row else None

    async def list(self, status: str | None = None, limit: int = 50) -> list[Ticket]:
        return await asyncio.to_thread(self._list, status, limit)

    def _list(self, status: str | None, limit: int) -> list[Ticket]:
        with self._lock:
            return self._list_locked(status, limit)

    def _list_locked(self, status: str | None, limit: int) -> list[Ticket]:
        conn = self._conn()
        if status:
            rows = conn.execute(
                f"SELECT t.* FROM tickets t WHERE t.status = ? {_LATEST_FIRST} LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT t.* FROM tickets t {_LATEST_FIRST} LIMIT ?", (limit,)
            ).fetchall()
        return [self._row_to_ticket(r) for r in rows]

    async def stats(self) -> dict[str, int]:
        """按状态统计，供 /health 和监控面板使用。"""
        return await asyncio.to_thread(self._stats)

    def _stats(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn().execute(
                "SELECT status, COUNT(*) AS n FROM tickets GROUP BY status"
            ).fetchall()
        result = {s: 0 for s in VALID_STATUSES}
        for row in rows:
            result[row["status"]] = row["n"]
        result["total"] = sum(result.values())
        return result

    # ── 通知 outbox ───────────────────────────────────────────────────────────

    async def notify_enqueue(self, ticket_id: str, url: str, payload: str) -> Delivery | None:
        """
        登记一条待发送通知。已经登记过就返回 `None`——**去重靠唯一索引，
        不靠调用方记得只调一次**。

        `ticket_id` 传的是**这一次转人工**的 id：第一次就是工单号，沿用工单的那几次各有各的 id
        （ticket_handoffs）。所以每次转人工一条记录，后来的不会盖掉还没送达或已经失败的那条。
        """
        return await asyncio.to_thread(self._notify_enqueue, ticket_id, url, payload)

    def _notify_enqueue(self, ticket_id: str, url: str, payload: str) -> Delivery | None:
        d = Delivery(id=f"nt_{uuid.uuid4().hex[:12]}", ticket_id=ticket_id,
                     url=url, payload=payload, next_attempt_at=time.time())
        with self._lock:
            try:
                self._conn().execute(
                    "INSERT INTO ticket_notifications (id, ticket_id, url, payload, status,"
                    " attempts, next_attempt_at, last_error, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (d.id, d.ticket_id, d.url, d.payload, d.status, d.attempts,
                     d.next_attempt_at, d.last_error, d.created_at, d.updated_at),
                )
                self._conn().commit()
            except sqlite3.IntegrityError:
                return None
        return d

    async def notify_due(self, now: float, limit: int = 20) -> list[Delivery]:
        """到期该发的那些。进程重启后靠它把积压捡回来。"""
        return await asyncio.to_thread(self._notify_due, now, limit)

    def _notify_due(self, now: float, limit: int) -> list[Delivery]:
        with self._lock:
            rows = self._conn().execute(
                "SELECT * FROM ticket_notifications WHERE status = 'pending'"
                " AND next_attempt_at <= ? ORDER BY next_attempt_at LIMIT ?",
                (now, limit),
            ).fetchall()
        return [Delivery(**{k: r[k] for k in r.keys()}) for r in rows]

    async def notify_mark(self, delivery_id: str, status: str, *, attempts: int,
                          next_attempt_at: float = 0.0, last_error: str = "") -> None:
        await asyncio.to_thread(self._notify_mark, delivery_id, status,
                                attempts, next_attempt_at, last_error)

    def _notify_mark(self, delivery_id: str, status: str, attempts: int,
                     next_attempt_at: float, last_error: str) -> None:
        with self._lock:
            self._conn().execute(
                "UPDATE ticket_notifications SET status = ?, attempts = ?,"
                " next_attempt_at = ?, last_error = ?, updated_at = ? WHERE id = ?",
                (status, attempts, next_attempt_at, last_error[:500], time.time(), delivery_id),
            )
            self._conn().commit()

    async def notify_for(self, ticket_ids: list[str]) -> dict[str, Delivery]:
        """工单 id → 它的通知记录。没有记录的工单不在返回里（通知没配，或没入队）。"""
        return await asyncio.to_thread(self._notify_for, ticket_ids) if ticket_ids else {}

    def _notify_for(self, ticket_ids: list[str]) -> dict[str, Delivery]:
        marks = ",".join("?" * len(ticket_ids))
        with self._lock:
            rows = self._conn().execute(
                f"SELECT * FROM ticket_notifications WHERE ticket_id IN ({marks})", ticket_ids
            ).fetchall()
        return {r["ticket_id"]: Delivery(**{k: r[k] for k in r.keys()}) for r in rows}

    async def notify_stats(self) -> dict[str, int]:
        return await asyncio.to_thread(self._notify_stats)

    def _notify_stats(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn().execute(
                "SELECT status, COUNT(*) AS n FROM ticket_notifications GROUP BY status"
            ).fetchall()
        result = {s: 0 for s in NOTIFY_STATUSES}
        for row in rows:
            result[row["status"]] = row["n"]
        return result

    @staticmethod
    def _row_to_ticket(row: sqlite3.Row) -> Ticket:
        return _ticket(row)

    async def close(self) -> None:
        def _close() -> None:
            with self._lock:
                self._db.close()
        await asyncio.to_thread(_close)


_PG_SELECT = (
    "SELECT t.id, t.conv_id, t.user_id, t.request_id, t.reason, t.intent, t.urgency,"
    " t.answer_confidence, t.last_message, t.status, t.created_at, t.updated_at,"
    " COALESCE(k.turn_id, '') AS turn_id"
    " FROM tickets t LEFT JOIN ticket_turns k ON k.ticket_id = t.id"
    " JOIN ticket_case_state c ON c.case_id=t.id AND NOT c.managed"
)


# 已接入 Case 的工单（managed）不沿用：它只能经带版本的员工接口改，客户再转人工另建一张
_PG_UNFINISHED = (f"{_PG_SELECT} JOIN ticket_handoffs h ON h.id = t.id AND h.instance = $4"
                  " WHERE t.conv_id = $1 AND t.user_id = $2 AND t.status = ANY($3::text[])"
                  " ORDER BY t.created_at DESC LIMIT 1")


class PgTicketStore:
    """
    Postgres 版工单存储，接口与 TicketStore 完全一致。建表由 storage/pg.py 完成。

    turn_id 存在旁边的 ticket_turns 里，不在 tickets 上加列：两个实例共用这个库，
    旧镜像按 `SELECT *` 读这张表（见 storage/pg.py）。
    """

    def __init__(self, db):
        self._db = db

    async def create(
        self,
        conv_id: str,
        user_id: str,
        reason: str,
        request_id: str = "",
        intent: str = "",
        urgency: str = "",
        answer_confidence: float = 0.0,
        last_message: str = "",
        turn_id: str = "",
        ticket_id: str | None = None,
        reuse_open: bool = False,
        instance: str = "",
    ) -> Ticket:
        """和 TicketStore.create 一样：ticket_id 幂等，reuse_open 沿用会话里没关闭的工单。"""
        ticket = Ticket(
            id=ticket_id or f"tk_{uuid.uuid4().hex[:12]}",
            conv_id=conv_id,
            user_id=user_id,
            reason=reason,
            request_id=request_id,
            intent=intent,
            urgency=urgency,
            answer_confidence=answer_confidence,
            last_message=last_message[:500],
            turn_id=turn_id,
        )
        async with self._db.transaction() as conn:
            if reuse_open:
                # 按会话排队：两条消息同时转人工时，后一个等前一个提交，再看得到它那一张
                await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))", "ticket-conv:" + conv_id)
                # 同一个 run 重跑：上次用的是哪一张，这次还是那一张，哪怕它已经关了
                target = await conn.fetchval("SELECT ticket_id FROM ticket_handoffs WHERE id = $1", ticket.id)
                known = target is not None or await conn.fetchval("SELECT 1 FROM tickets WHERE id = $1", ticket.id)
                if not known:
                    row = await conn.fetchrow(_PG_UNFINISHED, conv_id, user_id, list(_UNFINISHED), instance)
                    target = row["id"] if row else None
                    await conn.execute(
                        f"INSERT INTO ticket_handoffs ({_HANDOFF_COLUMNS}) VALUES ($1, $2, $3, $4, $5, $6, $7)",
                        *_handoff_row(ticket, target or ticket.id, instance))
                if target not in (None, ticket.id):
                    logger.info(f"沿用已有工单: {target} conv={conv_id}")
                    row = await conn.fetchrow(f"{_PG_SELECT} WHERE t.id = $1", target)
                    # 重跑时它可能已经转成员工工单（managed），上面读不到：号还是那个号
                    return _again(_ticket(row) if row else replace(ticket, id=target), ticket)
            inserted = await conn.fetchval(
                "INSERT INTO tickets (id, conv_id, user_id, request_id, reason, intent,"
                " urgency, answer_confidence, last_message, status, created_at, updated_at)"
                " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)"
                " ON CONFLICT (id) DO NOTHING RETURNING id",
                ticket.id, ticket.conv_id, ticket.user_id, ticket.request_id,
                ticket.reason, ticket.intent, ticket.urgency, ticket.answer_confidence,
                ticket.last_message, ticket.status, ticket.created_at, ticket.updated_at,
            )
            if inserted is not None and ticket.turn_id:
                await conn.execute(
                    "INSERT INTO ticket_turns (ticket_id, turn_id) VALUES ($1, $2)",
                    ticket.id, ticket.turn_id,
                )
        if inserted is None:
            if not ticket_id:
                # 随机 id 撞了（不该发生）：和原来一样当成错误
                raise RuntimeError(f"工单 id 冲突: {ticket.id}")
            existing = await self.get(ticket.id)
            logger.info(f"工单已存在（同一个 run 重跑）: {ticket.id} conv={conv_id}")
            return existing if existing is not None else ticket
        logger.info(f"工单已创建: {ticket.id} conv={conv_id} reason={reason[:60]}")
        return ticket

    async def unfinished(self, conv_id: str, user_id: str, instance: str = "") -> Ticket | None:
        """这个客户在这个实例的这个会话里还没关闭的工单，有几张时取最新的。"""
        row = await self._db.fetchrow(_PG_UNFINISHED, conv_id, user_id, list(_UNFINISHED), instance)
        return _ticket(row) if row else None

    async def handoffs(self, ticket_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """工单 id → 建单之后又转的那几次，旧的在前。"""
        return _by_ticket(await self._db.fetch(
            _LATER_HANDOFFS.format(match="= ANY($1::text[])"), ticket_ids)) if ticket_ids else {}

    async def update_status(self, ticket_id: str, status: str) -> Ticket:
        if status not in VALID_STATUSES:
            raise ValueError(f"非法状态: {status}，可选 {VALID_STATUSES}")
        from app.core.staff_auth import authorize_operations
        async with self._db.transaction() as conn:
            await authorize_operations(conn)
            row = await conn.fetchrow("SELECT * FROM tickets WHERE id=$1 FOR UPDATE", ticket_id)
            if row is None:
                raise KeyError(ticket_id)
            if await conn.fetchval("SELECT managed FROM ticket_case_state WHERE case_id=$1", ticket_id):
                raise ValueError("case_requires_versioned_api")
            current = row["status"]
            if status != current and status not in _TRANSITIONS.get(current, set()):
                raise ValueError(f"工单 {ticket_id} 不允许从 {current} 流转到 {status}")
            await conn.execute("UPDATE tickets SET status=$1,updated_at=$2 WHERE id=$3", status, time.time(), ticket_id)
        return await self.get(ticket_id)

    async def get(self, ticket_id: str) -> Ticket | None:
        row = await self._db.fetchrow(f"{_PG_SELECT} WHERE t.id = $1", ticket_id)
        return _ticket(row) if row else None

    async def list(self, status: str | None = None, limit: int = 50) -> list[Ticket]:
        if status:
            rows = await self._db.fetch(
                f"{_PG_SELECT} WHERE t.status = $1 {_LATEST_FIRST} LIMIT $2",
                status, limit,
            )
        else:
            rows = await self._db.fetch(
                f"{_PG_SELECT} {_LATEST_FIRST} LIMIT $1", limit
            )
        return [_ticket(r) for r in rows]

    # ── 通知 outbox（与 SQLite 版同构，说明见那边）──────────────────────────

    async def notify_enqueue(self, ticket_id: str, url: str, payload: str) -> Delivery | None:
        d = Delivery(id=f"nt_{uuid.uuid4().hex[:12]}", ticket_id=ticket_id,
                     url=url, payload=payload, next_attempt_at=time.time())
        # ON CONFLICT DO NOTHING + RETURNING：冲突时不返回行，等价于 SQLite 那边
        # 的 IntegrityError 分支。去重靠 ticket_id 的唯一索引，不靠调用方自觉。
        row = await self._db.fetchrow(
            "INSERT INTO ticket_notifications (id, ticket_id, url, payload, status,"
            " attempts, next_attempt_at, last_error, created_at, updated_at)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)"
            " ON CONFLICT (ticket_id) DO NOTHING RETURNING id",
            d.id, d.ticket_id, d.url, d.payload, d.status, d.attempts,
            d.next_attempt_at, d.last_error, d.created_at, d.updated_at,
        )
        return d if row else None

    async def notify_due(self, now: float, limit: int = 20) -> list[Delivery]:
        rows = await self._db.fetch(
            "SELECT * FROM ticket_notifications WHERE status = 'pending'"
            " AND next_attempt_at <= $1 ORDER BY next_attempt_at LIMIT $2",
            now, limit,
        )
        return [Delivery(**dict(r)) for r in rows]

    async def notify_mark(self, delivery_id: str, status: str, *, attempts: int,
                          next_attempt_at: float = 0.0, last_error: str = "", owner: str = "") -> None:
        async with self._db.transaction() as conn:
            await conn.fetchrow("SELECT id FROM ticket_notifications WHERE id=$1 FOR UPDATE", delivery_id)
            if owner and not await conn.fetchval(
                "SELECT 1 FROM ticket_notification_claims WHERE delivery_id=$1 AND owner=$2"
                " AND lease_until>EXTRACT(EPOCH FROM clock_timestamp())", delivery_id, owner):
                return
            await conn.execute(
                "UPDATE ticket_notifications SET status=$1,attempts=$2,next_attempt_at=$3,last_error=$4,updated_at=$5 WHERE id=$6",
                status, attempts, next_attempt_at, last_error[:500], time.time(), delivery_id)
            if owner:
                await conn.execute("DELETE FROM ticket_notification_claims WHERE delivery_id=$1 AND owner=$2", delivery_id, owner)

    async def notify_claim(self, delivery_id: str, lease_s: float) -> Delivery | None:
        async with self._db.transaction() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM ticket_notifications WHERE id=$1 AND status='pending'"
                " AND next_attempt_at<=EXTRACT(EPOCH FROM clock_timestamp()) FOR UPDATE", delivery_id)
            if row is None:
                return None
            owner = uuid.uuid4().hex
            claimed = await conn.fetchval(
                "INSERT INTO ticket_notification_claims VALUES($1,$2,EXTRACT(EPOCH FROM clock_timestamp())+$3)"
                " ON CONFLICT(delivery_id) DO UPDATE SET owner=$2,lease_until=EXCLUDED.lease_until"
                " WHERE ticket_notification_claims.lease_until<EXTRACT(EPOCH FROM clock_timestamp()) RETURNING owner",
                delivery_id, owner, lease_s)
            return Delivery(**dict(row), lease_owner=owner) if claimed else None

    async def notify_for(self, ticket_ids: list[str]) -> dict[str, Delivery]:
        if not ticket_ids:
            return {}
        rows = await self._db.fetch(
            "SELECT * FROM ticket_notifications WHERE ticket_id = ANY($1::text[])", ticket_ids
        )
        return {r["ticket_id"]: Delivery(**dict(r)) for r in rows}

    async def notify_stats(self) -> dict[str, int]:
        rows = await self._db.fetch(
            "SELECT status, COUNT(*) AS n FROM ticket_notifications GROUP BY status"
        )
        result = {s: 0 for s in NOTIFY_STATUSES}
        for row in rows:
            result[row["status"]] = row["n"]
        return result

    async def stats(self) -> dict[str, int]:
        rows = await self._db.fetch(
            "SELECT t.status, COUNT(*) AS n FROM tickets t JOIN ticket_case_state c ON c.case_id=t.id"
            " WHERE NOT c.managed GROUP BY t.status"
        )
        result = {s: 0 for s in VALID_STATUSES}
        for row in rows:
            result[row["status"]] = row["n"]
        result["total"] = sum(result.values())
        return result

    async def close(self) -> None:
        """连接池归 Database 管。"""
