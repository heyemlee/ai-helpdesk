"""Who may ask for what, and that every request is on the books before it leaves."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from customer_eval import gateway, offline_model

TOKENS = {source: f"{source}-token" for source in gateway.SOURCES}
MODELS = {"support/chat": "m1", "sql/chat": "m2", "support/embeddings": "e1"}


class Gateway(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.config = {"ledgers": folder.name, "limits": {"chat": 2, "embeddings": 5}, "booked": {"chat": 0, "embeddings": 0}}
        self.arrived, self.answer = [], JSONResponse({"model": "m1", "usage": {"prompt_tokens": 7, "completion_tokens": 3}})
        upstream = FastAPI()

        @upstream.post("/v1/{path:path}")
        async def take(path: str, request: Request):
            self.arrived.append((path, request.headers["authorization"], self.books()["requests"]))
            return self.answer

        self.start(httpx.ASGITransport(app=upstream))

    def start(self, transport):
        upstream = {"base_url": "http://supplier/v1", "api_key": "supplier-key"}
        app = gateway.create_app(gateway.ledgers(self.config), TOKENS, MODELS, dict.fromkeys(MODELS, upstream), transport)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway")

    def books(self, kind="chat"):
        return gateway.usage(self.config)[kind]

    async def ask(self, source="support", model="m1", path="chat/completions", **body):
        return await self.client.post(f"/v1/{path}", json={"model": model, **body},
                                      headers={"Authorization": f"Bearer {TOKENS.get(source, source)}"})

    async def test_a_request_is_booked_under_its_caller_before_it_is_sent(self):
        self.assertEqual((await self.ask()).status_code, 200)
        # The caller's own token stays here; the supplier sees the supplier's key
        self.assertEqual(self.arrived, [("chat/completions", "Bearer supplier-key", 1)])
        self.assertEqual(self.books()["callers"]["support"],
                         {"requests": 1, "failed": 0, "input_tokens": 7, "output_tokens": 3, "no_usage": 0})
        self.assertEqual(self.books()["callers"]["sql"]["requests"], 0)

    async def test_what_is_turned_away_costs_nothing(self):
        for name, status, request in (("unknown caller", 401, {"source": "someone"}), ("no token", 401, {"source": ""}),
                                      ("another caller's model", 400, {"source": "sql"}),
                                      ("no model for this caller", 400, {"source": "customer", "model": None}),
                                      ("another endpoint", 404, {"path": "files"})):
            with self.subTest(name):
                self.assertEqual((await self.ask(**request)).status_code, status)
        self.assertEqual((self.arrived, self.books()["requests"]), ([], 0))

    async def test_a_spent_budget_stops_chat_and_says_so(self):
        self.assertEqual([(await self.ask()).status_code for _ in range(4)], [200, 200, 402, 402])
        self.assertEqual((len(self.arrived), self.books()["requests"]), (2, 2))
        self.assertEqual((await self.client.get("/health")).json(), {"closed": "the budget for chat requests is spent"})
        # The round is over, so nothing else is paid for either
        self.assertEqual((await self.ask(model="e1", path="embeddings")).status_code, 402)
        self.assertEqual(self.books("embeddings")["requests"], 0)
        # A restart doesn't refill it
        self.start(None)
        self.assertEqual((await self.ask()).status_code, 402)

    async def test_an_upstream_error_is_passed_on_and_counted(self):
        self.answer = JSONResponse({"error": "busy"}, 429, {"retry-after": "3", "x-internal": "1"})
        got = await self.ask()
        self.assertEqual((got.status_code, got.headers["retry-after"], got.json()), (429, "3", {"error": "busy"}))
        self.assertNotIn("x-internal", got.headers)
        self.assertEqual(self.books()["callers"]["support"]["failed"], 1)

    async def test_a_supplier_out_of_reach_is_a_502_and_still_counted(self):
        def down(request):
            raise httpx.ConnectError("no route to supplier-key")
        self.start(httpx.MockTransport(down))
        got = await self.ask()
        self.assertEqual(got.status_code, 502)
        self.assertNotIn("supplier-key", got.text)
        self.assertEqual((self.books()["requests"], self.books()["callers"]["support"]["failed"]), (1, 1))

    async def test_an_outage_closes_the_gateway_and_a_hiccup_does_not(self):
        self.config["limits"]["chat"] = 100
        for path in self.folder.glob("ledger-*"):
            path.unlink()
        answers = [503] * 9 + [200] + [503] * 10
        left = iter(answers)
        self.start(httpx.MockTransport(lambda request: httpx.Response(next(left), json={})))
        for _ in range(len(answers) - 1):
            await self.ask()
        self.assertEqual((await self.client.get("/health")).json(), {"closed": ""})
        await self.ask()
        self.assertIn("failed 10 times in a row", (await self.client.get("/health")).json()["closed"])
        self.assertEqual((await self.ask()).status_code, 402)
        self.assertEqual(self.books()["requests"], len(answers))

    async def test_one_service_answering_does_not_hide_that_the_other_is_down(self):
        for down, up in (("chat", "embeddings"), ("embeddings", "chat")):
            with self.subTest(down=down):
                self.config["limits"] = {"chat": 100, "embeddings": 100}
                for path in self.folder.glob("ledger-*"):
                    path.unlink()
                self.start(httpx.MockTransport(lambda request, down=down: httpx.Response(
                    503 if ("embeddings" in request.url.path) == (down == "embeddings") else 200, json={})))
                calls = {"chat": {}, "embeddings": {"model": "e1", "path": "embeddings"}}
                for _ in range(10):
                    self.assertEqual((await self.client.get("/health")).json(), {"closed": ""})
                    self.assertEqual((await self.ask(**calls[up])).status_code, 200)
                    self.assertEqual((await self.ask(**calls[down])).status_code, 503)
                self.assertEqual((await self.client.get("/health")).json(),
                                 {"closed": f"the service for {down} requests failed 10 times in a row"})
                self.assertEqual((await self.ask()).status_code, 402)

    async def test_a_streamed_answer_arrives_whole_and_its_usage_is_booked(self):
        self.start(httpx.ASGITransport(app=offline_model.app))
        got = await self.ask(stream=True, messages=[{"role": "user", "content": "我要找真人"}])
        frames = [json.loads(line[6:]) for line in got.text.splitlines() if line.startswith("data: {")]
        self.assertIn("[[handoff:yes]]", "".join(f["choices"][0]["delta"].get("content", "") for f in frames if f["choices"]))
        row = self.books()["callers"]["support"]
        self.assertEqual((row["requests"], row["no_usage"]), (1, 0))
        self.assertGreater(row["output_tokens"], 0)


class Keys(unittest.TestCase):
    GOOD = {"CHAT_BASE_URL": "https://chat.example/v1", "CHAT_API_KEY": "chat-secret",
            "EMBEDDING_BASE_URL": "https://vectors.example/v1", "EMBEDDING_API_KEY": "vector-secret"}

    def file(self, mode=0o600, **change):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "keys.env"
        path.write_text("\n".join(f"{k}={v}" for k, v in {**self.GOOD, **change}.items() if v is not None))
        path.chmod(mode)
        return path

    def test_every_caller_gets_the_supplier_of_its_kind(self):
        keys = self.file()
        config = {"keys": str(keys), "ledgers": str(keys.parent), "limits": {"chat": 1, "embeddings": 1}, "tokens": TOKENS,
                  "models": {"support/chat": "m1", "customer/chat": "m3", "sql/embeddings": "e1"}}
        with mock.patch.object(gateway, "create_app") as made:
            gateway.assemble(config)
            upstreams, transport = made.call_args.args[3:]
            self.assertEqual({name: up["api_key"] for name, up in upstreams.items()},
                             {"support/chat": "chat-secret", "customer/chat": "chat-secret", "sql/embeddings": "vector-secret"})
            self.assertIsNone(transport)
            # Without keys nothing can reach the network
            gateway.assemble({**config, "keys": None})
            self.assertIsInstance(made.call_args.args[4], httpx.ASGITransport)

    def test_a_host_alone_means_its_v1(self):
        for given, used in (("https://chat.example", "https://chat.example/v1"), ("https://chat.example/", "https://chat.example/v1"),
                            ("https://chat.example/api/v3", "https://chat.example/api/v3")):
            self.assertEqual(gateway.suppliers(self.file(CHAT_BASE_URL=given))["chat"]["base_url"], used)

    def test_a_bad_file_is_refused_without_repeating_it(self):
        for name, said, path in (("readable by others", "chmod 600", self.file(mode=0o644)),
                                 ("a key missing", "CHAT_API_KEY", self.file(CHAT_API_KEY=None)),
                                 ("not https", "EMBEDDING_BASE_URL", self.file(EMBEDDING_BASE_URL="http://vectors.example/v1"))):
            with self.subTest(name), self.assertRaises(ValueError) as raised:
                gateway.suppliers(path)
            self.assertIn(said, str(raised.exception))
            self.assertNotRegex(str(raised.exception), "secret|example")


if __name__ == "__main__":
    unittest.main()
