"""
按请求切查询模式（设计稿 sql-agent-loop.md §5.3 灰度）：谁能切，请求里的 `mode` 认不认。

规则取最保守的一条，三项都满足才认：

1. 调用方（API Key 的 caller）在 `AI_SQL_AGENT_MODE_CALLERS` 里。默认空：谁都不能切。
2. 是管理员 Key（`is_admin`）。
3. 不是匿名。没开鉴权时每个请求都是匿名管理员，不能凭这个切。

客服的委派也走 `/query`，用它自己的 Key（caller 是 ai-helpdesk，不是管理员），切不了；就算有人把它
误加进名单，第 2 条也挡住。A2A 入口从来不看这个字段（`a2a.server` 调 service 时不传 mode）。

不认的 `mode` 不报错，照服务端默认跑，记一条 `api.mode_ignored` 日志。响应里不加提示：`/query` 的
响应体是契约 §4.4.1 数据部分的载体，不加字段。这一次实际跑的模式在运行记录的 `outcome.mode` 里，
控制台从那里取；页面要不要显示模式下拉框看 `/whoami` 的 `identity.can_choose_mode`。
"""
from __future__ import annotations

import logging
from typing import FrozenSet, Optional

from ai_sql_agent.auth import Principal
from ai_sql_agent.core import get_logger, get_settings, log_event

_logger = get_logger("api.query_mode")


def mode_callers() -> FrozenSet[str]:
    """`AI_SQL_AGENT_MODE_CALLERS` 里的 caller 名。"""
    raw = get_settings().agent_mode_callers or ""
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


def can_choose_mode(principal: Principal) -> bool:
    """这个身份发来的 `/query` 能不能按请求切查询模式。"""
    return bool(not principal.anonymous and principal.is_admin and principal.caller in mode_callers())


def requested_mode(principal: Principal, mode: Optional[str]) -> Optional[str]:
    """
    请求里的 `mode` 认不认：认就原样返回；没带、或者这个身份不能切，返回 None，用服务端默认。
    """
    if mode is None:
        return None
    if can_choose_mode(principal):
        return mode
    log_event(
        _logger,
        logging.WARNING,
        "api.mode_ignored",
        caller=principal.caller,
        user_id=principal.user_id,
        requested=mode,
    )
    return None
