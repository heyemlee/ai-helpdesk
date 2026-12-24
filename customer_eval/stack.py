"""
A throwaway copy of the staff side of production: its own Postgres and Redis, the
fixed-seed business databases, the SQL agent, the backend, and the gateway in front of
the models. Started from parity.json; close() deletes all of it and keeps only the logs.

The plumbing (source copy without any .env, random ports, containers it owns, process
groups) is acceptance.stack.Stack. What differs is the configuration: acceptance departs
from production on purpose, to be repeatable; this one may not.
"""
from __future__ import annotations

import json
import secrets
import shutil
import time
from pathlib import Path

from acceptance.common import ROOT, write
from acceptance.runner import Employee
from acceptance.stack import Stack as Plumbing
from acceptance.stack import run
from customer_eval import customer, gateway, parity
from customer_eval.truth import documents

ADMIN = "sim-admin"


def _env(values: dict) -> dict[str, str]:
    return {name: str(value).lower() if isinstance(value, bool) else str(value)
            for name, value in values.items() if value is not None}


class Stack(Plumbing):
    """
    keys and ledgers belong together: without them the gateway answers from a stand-in model
    and its books are deleted with the rest. Nothing else in here knows the difference.
    model replaces the chat model of both agents, changed replaces settings of the support
    agent; everything else stays production's.
    """

    def __init__(self, limits: dict[str, int], keys: Path | None = None, ledgers: Path | None = None,
                 model: str | None = None, changed: dict[str, str] | None = None):
        if (keys is None) != (ledgers is None):
            raise ValueError("Real keys need a ledger that outlives the round, and the other way round")
        super().__init__()
        self.settings = parity.expected()
        support, sql = self.settings["support"], self.settings["sql"]
        if model:
            support["OPENAI_MODEL"] = sql["chat_model"] = sql["coder_model"] = model
        support.update(changed or {})
        self.gateway_config = {
            "port": self.ports["gateway"], "limits": limits, "keys": keys and str(keys), "ledgers": str(ledgers or self.root),
            "tokens": {source: secrets.token_urlsafe(32) for source in ("support", "sql", "customer")},
            "models": {"support/chat": support["OPENAI_MODEL"], "sql/chat": sql["chat_model"], "customer/chat": customer.MODEL,
                       "support/embeddings": support["EMBEDDING_MODEL"], "sql/embeddings": sql["embedding_model"]}}
        try:
            self.gateway_config["booked"] = {kind: ledger.report()["reserved_requests"]
                                             for kind, ledger in gateway.ledgers(self.gateway_config).items()}
        except Exception:       # this budget was approved with another limit
            shutil.rmtree(self.root)
            raise
        write(self.root / "gateway.json", self.gateway_config, private=True)

    def start(self):
        self.copy()
        self._databases()
        self.start_process("gateway", [self.py, "-m", "customer_eval.gateway", "--config", self.root / "gateway.json"],
                           {**self.env, "PYTHONPATH": str(ROOT)}, self.root)
        self.wait_http(self.gateway + "/health")
        self._sql_keys()
        self.start_process("sql", [self.sqlpy, "-m", "uvicorn", "ai_sql_agent.api.app:app", "--host", "127.0.0.1",
                                   "--port", self.ports["sql"]], self._sql_env(), self.root)
        self.wait_http(self.sql + "/readyz")
        self.start_process("backend", [self.py, "-m", "uvicorn", "app.api.main:app", "--host", "127.0.0.1",
                                       "--port", self.ports["api"]], self._backend_env(), self.source / "backend")
        self.wait_http(self.api + "/readyz")
        self._knowledge()
        return self

    def close(self, logs: Path | None = None):
        super().close()
        if logs and (written := [*self.root.glob("*.log"), *self.source.glob("*/acceptance-command-error.log")]):
            logs.mkdir(parents=True, exist_ok=True)
            for log in written:
                shutil.copyfile(log, logs / log.name)
                (logs / log.name).chmod(0o600)
        shutil.rmtree(self.root)

    def measured(self) -> dict:
        """
        What the environment really has, in the shape parity compares. Settings are read the
        way they are read in production's containers. The models are the ones the running
        backend says it uses: a saved connection or a default could differ from what it was
        started with.
        """
        support = run([self.py, "-c", parity.SUPPORT_SETTINGS], env=self._backend_env(), cwd=self.source / "backend",
                      input=json.dumps(list(self.settings["support"])))
        sql = run([self.sqlpy, "-c", parity.SQL_SETTINGS], env=self._sql_env(), cwd=self.root,
                  input=json.dumps(list(self.settings["sql"])))
        admin = Employee(self.cfg, ADMIN).login()
        try:
            live = in_use(admin.request("GET", "/admin/model"))
        finally:
            admin.close()
        docs = run(["docker", "exec", "-i", f"{self.name}-pg", "psql", "-q", "-At", "-U", "acceptance", "-d", "acceptance"],
                   input=parity.DOCUMENTS)
        return {"support": {**json.loads(support)["settings"], **live}, "sql": json.loads(sql)["settings"],
                "documents": json.loads(docs)}

    def _databases(self):
        for kind, image, port, options in (
                ("pg", "pgvector/pgvector:pg16", 5432, [
                    "-e", "POSTGRES_USER=acceptance", "-e", "POSTGRES_PASSWORD=isolated", "-e", "POSTGRES_DB=acceptance",
                    "--tmpfs", "/var/lib/postgresql/data"]),
                ("redis", "redis:7-alpine", 6379, [])):
            name = f"{self.name}-{kind}"
            run(["docker", "run", "-d", "--rm", "--name", name, "--label", f"ai-helpdesk.acceptance={self.name}",
                 "-p", f"127.0.0.1:{self.ports[kind]}:{port}", *options, image])
            self.containers.append(name)
        # The image starts Postgres once for its own setup, on the socket only. Asking over
        # TCP waits for the second start, the one that stays
        for attempt in range(100):
            try:
                run(["docker", "exec", f"{self.name}-pg", "pg_isready", "-h", "127.0.0.1", "-U", "acceptance"])
                break
            except RuntimeError:
                if attempt == 99:
                    raise
                time.sleep(0.3)
        run([self.sqlpy, "-c", "import sys; from pathlib import Path; from benchmark.customer import build_simple_erp;"
             " build_simple_erp(Path(sys.argv[1]))", self.root / "business"],
            env=self._sql_path(), cwd=self.source / "ai-sql-agent")

    def _sql_path(self) -> dict[str, str]:
        agent = self.source / "ai-sql-agent"
        return {**self.env, "PYTHONPATH": f"{agent / 'src'}:{agent}"}

    def _sql_keys(self):
        every_table = [f"{db}.*" for db in ("erp_db", "prod_db", "svc_db", "wms_db")]
        (self.root / "sql-state").mkdir()
        write(self.root / "sql-keys.json", {
            "keys": [{"key": self.sqlkey, "caller": "ai-helpdesk", "user_id": "ai-helpdesk", "roles": ["support"]}],
            "policies": {"support": {"allow_tables": every_table}}}, private=True)

    def _sql_env(self) -> dict[str, str]:
        state = self.root / "sql-state"
        return {**self._sql_path(), **{f"AI_SQL_{k.upper()}": v for k, v in _env(self.settings["sql"]).items()},
                "AI_SQL_OPENAI_API_KEY": self.gateway_config["tokens"]["sql"], "AI_SQL_OPENAI_BASE_URL": self.gateway + "/v1",
                "AI_SQL_API_KEYS_FILE": str(self.root / "sql-keys.json"), "AI_SQL_PGVECTOR_DSN": "",
                "AI_SQL_SEMANTIC_DIR": str(self.root / "business/semantic"),
                **{f"AI_SQL_{name}_PATH": str(state / file) for name, file in (
                    ("AUDIT_DB", "audit.db"), ("RUNS_DB", "runs.db"), ("MEMORY_DB", "memory.db"),
                    ("MODEL_SETTINGS", "model_settings.json"))}}

    def _backend_env(self) -> dict[str, str]:
        token = self.gateway_config["tokens"]["support"]
        return {**self.env, **_env(self.settings["support"]),
                "OPENAI_API_KEY": token, "OPENAI_BASE_URL": self.gateway + "/v1",
                "EMBEDDING_API_KEY": token, "EMBEDDING_BASE_URL": self.gateway + "/v1",
                "POSTGRES_DSN": self.cfg["postgres_dsn"], "REDIS_URL": self.cfg["redis_url"],
                "SQL_AGENT_URL": self.sql, "SQL_AGENT_API_KEY": self.sqlkey,
                "AI_HELPDESK_PUBLIC_ORIGIN": self.origin, "CORS_ALLOW_ORIGINS": "",
                "AI_HELPDESK_ALLOWED_HOSTS": "localhost,127.0.0.1,::1",
                "AI_HELPDESK_DEMO_ADMIN_LOGIN": ADMIN, "AI_HELPDESK_DEMO_ADMIN_PASSWORD": self.password}

    def _knowledge(self):
        """The backend has seeded its own documents by now, as unpublished drafts."""
        admin = Employee(self.cfg, ADMIN).login()
        try:
            seeded = {d["title"]: d for d in admin.request("GET", "/knowledge/documents")["documents"]}
            wanted = documents()
            admin.request("POST", "/knowledge/add", json={"documents": [d for d in wanted if d["title"] not in seeded]})
            for doc in (d for d in wanted if d["title"] in seeded):
                current = seeded[doc["title"]]
                admin.request("PATCH", f"/knowledge/documents/{current['id']}", json={
                    "policy": doc["policy"], "expected_revision": current["policy_revision"]})
        finally:
            admin.close()


def in_use(answer: dict) -> dict:
    """GET /admin/model of the running backend, under the names parity.json uses."""
    chat, vectors = answer["chat"], answer["embedding"]
    remote = vectors["backend"] == "remote"
    return {"LLM_PROVIDER": chat["provider"], "OPENAI_MODEL": chat["model"], "OPENAI_API_MODE": chat["api_mode"],
            "EMBEDDING_MODEL": vectors["model"] if remote else None, "EMBEDDING_DIM": str(vectors["dim"]) if remote else None,
            "EMBEDDING_QUERY_PREFIX": (vectors["query_prefix"] or None) if remote else None}


def owned(config: dict) -> None:
    """Refuse to read or write anything but an environment made here."""
    root, dsn = Path(config["root"]).resolve(), config["postgres_dsn"]
    if (root.parent not in {Path("/private/tmp"), Path("/tmp")} or not root.name.startswith("aihd-stage6-")
            or f"@127.0.0.1:{config['ports']['pg']}/acceptance" not in dsn or config["ports"]["pg"] == 5433):
        raise ValueError("Only an environment started by this suite may be used")
