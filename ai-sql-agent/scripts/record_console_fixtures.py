"""
录控制台（frontend/ 的数据页面）用的测试夹具：在进程内起 SQL Agent，按页面的调用顺序请求一遍，
把响应原样存进 frontend/src/test/fixtures/sql/。

为什么录而不是手写：数据浏览、运行记录这几组接口的响应在 OpenAPI 里只是 `object`（处理函数
返回 dict），手写的夹具会悄悄和服务端走样，页面和测试一起"通过"一个不存在的格式。

全程离线：
- 用内置的演示库和演示元数据（AI_SQL_SEMANTIC_DIR 清空），不碰任何真实业务库；
- 环境从空白开始：AI_SQL_ 开头的、设置里认的不带前缀的别名（对话、rerank、Embedding 的 Key 和地址）、
  OTEL_ 开头的一律先删掉，Embedding 固定本地哈希、页面保存的模型连接关掉。shell 里导出过哪个服务的 Key
  都不会出网；启动后再核对一遍，还有凭据就不录；
- 审计、运行记录、对话记忆都写进临时目录，跑完就删；
- 不读 ai-sql-agent/.env（关掉 pydantic-settings 的 env_file）；
- 循环模式那一问（query-loop.json、run-loop*.json）不调模型：工具循环换上按脚本出牌的 transport，
  和 benchmark/golden_loop.py 的金标轨迹回放是同一个东西。服务端默认仍是 pipeline；控制台的 Key 到
  录这一问时才加进按请求切模式的名单（AI_SQL_AGENT_MODE_CALLERS=console），前面录的 whoami、catalog
  是默认部署的样子（identity.can_choose_mode 为 false），history.json 里也没有这一问。
- 句柄回填那一问（run-backfill*.json）也不调模型：流水线的规划和 SQL 生成按脚本出（同
  tests/test_backfill_handles.py 的 HandlePipelineTest），展开、检查、执行和回填记录都照真的走。
  history.json 里同样没有这一问。

    PYTHONPATH=src:. .venv/bin/python scripts/record_console_fixtures.py   # 在 ai-sql-agent/ 下

时间戳、trace_id、run_id 每次录都不一样，夹具重录后测试应当照样通过——测试只认形状和关系
（比如历史里的 run_id 能在运行记录里找到），不认具体的值。
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "frontend" / "src" / "test" / "fixtures" / "sql"
KEY = "console-fixture-key"

# 循环模式的一问：运行页要画的几种工具卡片都走到——查表结构、执行 SQL、final 交付被空结果检查退回
# （带探查结果）、改好再交。问题明说要合计，GROUP BY 也不会触发"没要求的聚合"
LOOP_QUESTION = "超出预算的项目，各自已到货的采购总金额是多少"
_RECEIVED = (
    "SELECT job_no, SUM(po_amt) AS received_amt FROM purchase_order "
    "WHERE job_no IN ({{{{r1.project_code}}}}) AND po_status = '{status}' GROUP BY job_no"
)
LOOP_SCRIPT = [
    [("search_schema", {"query": "采购单 到货状态 金额", "database": "erp_db"})],
    [("run_sql", {"database": "pm_db", "sql": "SELECT project_code FROM project WHERE actual_cost > budget_amt",
                  "purpose": "超出预算的项目"})],
    [("run_sql", {"database": "erp_db", "sql": _RECEIVED.format(status="已到货"),
                  "purpose": "这些项目已到货的采购金额", "final": True})],
    [("run_sql", {"database": "erp_db", "sql": _RECEIVED.format(status="received"),
                  "purpose": "这些项目已到货的采购金额（状态按库里的取值写）", "final": True})],
]

# 流水线跨库两步：第 1 步交出 80 个 job_key（订单和付款记录的组合，8 个真的工程号加 72 个查不到的变体），
# 超过 50 个、不写字面量；句柄回填默认开着，第 2 步拿到 `job_key IN ({{r1.job_key}})` 并照着写。
# 运行页据第 2 步的 pipeline.backfill 事件写「回填：句柄展开 80 个 job_key（来自第 1 步）」
BACKFILL_QUESTION = "查询这些订单和付款组合对应的工单所在车间"
BACKFILL_PLAN = [
    ("erp_db", "sales_order.job_no，payment.payment_id", "列出订单和付款记录的组合，输出job_no", "sales_order.job_no"),
    ("mes_db", "work_order.job_no，work_order.workshop",
     "先读取上一步结果中的job_no列表；再筛选这些job_no的工单；最后输出workshop", "work_order.workshop"),
]
BACKFILL_SQL = [
    "SELECT o.job_no, CASE WHEN p.rowid = 1 THEN o.job_no ELSE o.job_no || '-' || p.rowid END AS job_key "
    "FROM sales_order o, payment p ORDER BY o.job_no, p.rowid;",
    "SELECT job_no, workshop FROM work_order WHERE job_no IN ({{r1.job_key}}) ORDER BY job_no;",
]


# 设置里认的不带前缀的别名（ai_sql_agent/core/settings.py 的 AliasChoices）：服务商、Key、地址
_ALIASES = (
    "MODEL_PROVIDER", "OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
    "EMBEDDING_API_KEY", "DASHSCOPE_API_KEY", "DASHSCOPE_WORKSPACE_ID", "DASHSCOPE_RERANK_URL",
    "MODEL_CHAT_URL", "MODEL_EMBEDDING_URL",
)


def _isolate(tmp: Path) -> None:
    (tmp / "keys.json").write_text(json.dumps({
        "keys": [{"key": KEY, "caller": "console", "user_id": "console",
                  "roles": ["admin"], "is_admin": True}],
        "policies": {"admin": {"allow_tables": ["*"]}},
    }), encoding="utf-8")
    for name in list(os.environ):
        if name.startswith(("AI_SQL_", "OTEL_")) or name in _ALIASES:
            del os.environ[name]
    os.environ.update({
        "AI_SQL_EMBEDDING_BACKEND": "local",
        "AI_SQL_MODEL_SETTINGS_ENABLED": "false",
        "AI_SQL_AUTH_MODE": "api_key",
        "AI_SQL_API_KEYS_FILE": str(tmp / "keys.json"),
        "AI_SQL_AUDIT_DB_PATH": str(tmp / "audit.db"),
        "AI_SQL_MEMORY_DB_PATH": str(tmp / "memory.db"),
        "AI_SQL_RUNS_DB_PATH": str(tmp / "runs.db"),
        "AI_SQL_SEMANTIC_DIR": "",
    })
    from ai_sql_agent.core.settings import SqlAgentSettings

    SqlAgentSettings.model_config["env_file"] = None
    from ai_sql_agent.core import get_settings, reload_settings

    reload_settings()
    settings = get_settings()
    leftover = [name for name, value in (
        ("chat", settings.resolved_chat_api_key()), ("embedding", settings.resolved_embedding_api_key()),
        ("rerank", settings.resolved_rerank_api_key()), ("rerank_url", settings.resolved_rerank_url()),
    ) if value]
    if leftover or settings.embedding_backend != "local":
        raise SystemExit(f"还有能出网的模型配置（{', '.join(leftover) or 'embedding_backend'}），不录")


def _save(name: str, payload) -> None:
    path = OUT / name
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"  {path.relative_to(ROOT)}")


def _ok(response, status: int = 200):
    if response.status_code != status:
        raise SystemExit(f"{response.request.method} {response.request.url} → {response.status_code}: "
                         f"{response.text[:300]}")
    return response


def _stream(client, question: str, headers: dict) -> str:
    body = {
        "jsonrpc": "2.0", "id": "fixture-1", "method": "message/stream",
        "params": {"message": {
            "kind": "message", "role": "user", "messageId": "fixture-message-1",
            "contextId": "s-fixture", "parts": [{"kind": "text", "text": question}],
            "metadata": {"user_id": "console"},
        }},
    }
    with client.stream("POST", "/a2a", json=body,
                       headers={**headers, "Accept": "text/event-stream"}) as response:
        _ok(response)
        return "".join(response.iter_text())


def _script_the_loop(app):
    """工具循环换上按脚本出牌的 transport：不调模型，循环里别的环节都照真的走。"""
    from benchmark.golden_loop import GOLDEN_MODEL, GoldenTransport

    from ai_sql_agent.pipeline.agent_loop import AgentLoop, AgentLoopModelClient, AgentLoopModelConfig
    from ai_sql_agent.pipeline.loop_tools import LoopBudget

    transport = GoldenTransport("console-fixture-loop", LOOP_SCRIPT)
    pipeline = app.state.pipeline
    pipeline.agent_loop = AgentLoop(
        pipeline,
        budget=LoopBudget.from_settings(),
        client=AgentLoopModelClient(AgentLoopModelConfig(model=GOLDEN_MODEL), transport=transport),
    )
    return transport


def _script_the_pipeline(stack) -> list:
    """流水线的规划和 SQL 生成按脚本出：不调模型，句柄展开、单库守卫、执行、回填记录都照真的走。"""
    from unittest import mock

    from ai_sql_agent.generation.coder_client import CoderModelClient
    from ai_sql_agent.pipeline import Text2SQLPipeline
    from ai_sql_agent.planning.objects import CotPlanningResult, CotPlanningStep

    replies = list(BACKFILL_SQL)

    def fixed_plan(pipeline_self, prepared):
        steps = [
            CotPlanningStep(step_no=index, database=database, processing_objects=objects,
                            operation_instruction=instruction, output_target=target, expected_cardinality="")
            for index, (database, objects, instruction, target) in enumerate(BACKFILL_PLAN, start=1)
        ]
        return CotPlanningResult(user_query=BACKFILL_QUESTION, prompt="", raw_output="", steps=steps)

    def generate_sql(client_self, prompt):
        if not replies:
            raise SystemExit("句柄回填那一问多要了一条 SQL：脚本对不上流水线了，不录")
        return replies.pop(0)

    stack.enter_context(mock.patch.object(Text2SQLPipeline, "_plan", fixed_plan))
    stack.enter_context(mock.patch.object(CoderModelClient, "generate_sql", generate_sql))
    return replies


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sql-console-fixtures-"))
    try:
        _isolate(tmp)
        from fastapi.testclient import TestClient

        from ai_sql_agent.api.app import app

        OUT.mkdir(parents=True, exist_ok=True)
        auth = {"X-API-Key": KEY}
        with TestClient(app) as client:
            print("录制到", OUT.relative_to(ROOT))
            _save("health.json", _ok(client.get("/health")).json())
            _save("readyz.json", _ok(client.get("/readyz")).json())
            _save("whoami.json", _ok(client.get("/whoami", headers=auth)).json())
            _save("catalog.json", _ok(client.get("/catalog", headers=auth)).json())
            _save("table.json", _ok(client.get("/catalog/erp_db/sales_order", headers=auth)).json())
            _save("rows.json", _ok(client.post("/catalog/erp_db/sales_order/rows", headers=auth,
                                               json={"page": 1, "page_size": 25})).json())
            _save("rows-filtered.json", _ok(client.post(
                "/catalog/erp_db/sales_order/rows", headers=auth,
                json={"page": 1, "page_size": 25, "search": "",
                      "filters": [{"column": "order_amt", "op": "gt", "value": 100000}],
                      "sort": {"column": "order_amt", "direction": "desc"}})).json())
            _save("profile.json", _ok(client.post("/catalog/erp_db/sales_order/profile",
                                                  headers=auth, json={})).json())
            _save("rows-error.json", client.post(
                "/catalog/erp_db/sales_order/rows", headers=auth,
                json={"page": 1, "page_size": 25,
                      "filters": [{"column": "no_such_column", "op": "eq", "value": "x"}]}).json())

            # 两次提问：一次走 /query（拿 X-Run-Id），一次走 A2A 流（taskId 就是 run_id）
            query = _ok(client.post("/query", headers=auth, json={
                "query": "查询准时率低于0.9的供应商名称", "user_id": "console", "session_id": "s-fixture"}))
            _save("query.json", {"run_id": query.headers.get("X-Run-Id", ""), "response": query.json()})
            run_id = query.headers.get("X-Run-Id", "")
            _save("run.json", _ok(client.get(f"/runs/{run_id}", headers=auth)).json())
            _save("run-events.json", _ok(client.get(f"/runs/{run_id}/events", headers=auth)).json())
            _save("a2a-stream.sse", _stream(client, "List the sales orders signed this year", auth))

            _save("history.json", _ok(client.get("/history", headers=auth,
                                                 params={"limit": 50})).json())
            _save("feedback-stats.json", _ok(client.get("/feedback/stats", headers=auth)).json())
            _save("schema-status.json", _ok(client.get("/admin/schema/status", headers=auth)).json())
            _save("unauthorized.json", client.get("/history").json())
            _save("run-not-found.json", client.get("/runs/0000000000000000", headers=auth).json())

            # 句柄回填（默认开着）：流水线跨库两步，第 2 步展开第 1 步的 80 个 job_key
            with contextlib.ExitStack() as stack:
                left = _script_the_pipeline(stack)
                backfilled = _ok(client.post("/query", headers=auth, json={
                    "query": BACKFILL_QUESTION, "user_id": "console", "session_id": "s-fixture-backfill"}))
            if left:
                raise SystemExit(f"句柄回填那一问还剩 {len(left)} 条 SQL 没用上：脚本对不上流水线了，不录")
            backfill_run = backfilled.headers.get("X-Run-Id", "")
            backfill_events = _ok(client.get(f"/runs/{backfill_run}/events", headers=auth)).json()
            paths = [event["attrs"].get("path") for event in backfill_events["events"]
                     if event["type"] == "pipeline.backfill"]
            if paths != ["handle"]:
                raise SystemExit(f"句柄回填那一问的回填路径是 {paths}，不是一次 handle：不录")
            _save("run-backfill.json", _ok(client.get(f"/runs/{backfill_run}", headers=auth)).json())
            _save("run-backfill-events.json", backfill_events)

            # 循环模式（试用）：控制台的 Key 这时才进按请求切模式的名单（上面录的都是默认部署的样子），
            # 按请求切到 loop。实际跑的模式在运行记录的 outcome.mode 里，/query 的响应体不变
            from ai_sql_agent.core import reload_settings

            os.environ["AI_SQL_AGENT_MODE_CALLERS"] = "console"
            reload_settings()
            transport = _script_the_loop(app)
            looped = _ok(client.post("/query", headers=auth, json={
                "query": LOOP_QUESTION, "user_id": "console", "session_id": "s-fixture-loop", "mode": "loop"}))
            transport.check_finished()
            loop_run = looped.headers.get("X-Run-Id", "")
            _save("query-loop.json", {"run_id": loop_run, "response": looped.json()})
            _save("run-loop.json", _ok(client.get(f"/runs/{loop_run}", headers=auth)).json())
            _save("run-loop-events.json", _ok(client.get(f"/runs/{loop_run}/events", headers=auth)).json())

            # 模型连接的现状（只 GET，不碰 /test、/models：那两个会去连模型服务）。上面几次提问时
            # 页面保存关着；这里打开、指到临时目录里一个还不存在的文件，才是"能改、用的是服务端配置"
            # 的样子。模型凭据仍然是空的
            os.environ.update({
                "AI_SQL_MODEL_SETTINGS_ENABLED": "true",
                "AI_SQL_MODEL_SETTINGS_PATH": str(tmp / "model_settings.json"),
            })
            reload_settings()
            _save("model-status.json", _ok(client.get("/admin/model", headers=auth)).json())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
