"""Who may ask for what, and that every request is on the books before it leaves."""
import json
import tempfile
import unittest
from pathlib import Path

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
        self.config = {"root": str(Path(folder.name)), "limits": {"chat": 2, "embeddings": 5}}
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
        self.assertEqual((await self.client.get("/health")).json(), {"refused": 2})
        self.assertEqual((await self.ask(model="e1", path="embeddings")).status_code, 200)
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

    async def test_a_streamed_answer_arrives_whole_and_its_usage_is_booked(self):
        self.start(httpx.ASGITransport(app=offline_model.app))
        got = await self.ask(stream=True, messages=[{"role": "user", "content": "我要找真人"}])
        frames = [json.loads(line[6:]) for line in got.text.splitlines() if line.startswith("data: {")]
        self.assertIn("[[handoff:yes]]", "".join(f["choices"][0]["delta"].get("content", "") for f in frames if f["choices"]))
        row = self.books()["callers"]["support"]
        self.assertEqual((row["requests"], row["no_usage"]), (1, 0))
        self.assertGreater(row["output_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
