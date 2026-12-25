"""The environment has production's settings, holds no key of ours, and is only ever its own."""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from customer_eval import gateway, parity, stack
from customer_eval.truth import documents


class Parity(unittest.TestCase):
    def test_names_no_secret(self):
        parity.expected()
        for name in ("OPENAI_API_KEY", "POSTGRES_DSN", "OPENAI_BASE_URL", "staff_password"):
            values = {"support": {name: "x"}, "sql": {}, "knowledge": {}}
            with self.subTest(name), mock.patch.object(parity, "PARITY") as path:
                path.read_text.return_value = json.dumps(values)
                self.assertRaises(ValueError, parity.expected)

    def test_a_changed_setting_or_document_is_reported(self):
        want = parity.expected()
        got = {"support": dict(want["support"]), "sql": dict(want["sql"]), "documents": self.rows()}
        self.assertEqual(parity.differences(want, got), [])
        got["support"]["OPENAI_MODEL"] = "another"
        del got["sql"]["chat_model"]
        got["documents"][0]["md5"] = "0" * 32
        got["documents"][1]["policy"]["status"] = "draft"
        gone = got["documents"].pop()["title"]
        got["documents"].append({"title": "new", "md5": "", "category": "", "policy": {}})
        found = parity.differences(want, got)
        for part in ("support.OPENAI_MODEL", "sql.chat_model", "different content", "different status",
                     f"“{gone}”: not in the knowledge base", "“new”: not one of ours"):
            self.assertEqual(sum(part in line for line in found), 1, part)
        self.assertEqual(len(found), 6)

    def test_production_out_of_reach_is_not_a_match(self):
        with mock.patch.object(parity.subprocess, "run", side_effect=FileNotFoundError):
            result = parity.compare_with_production()
            self.assertFalse(result["checked"])
            with mock.patch("builtins.print"):
                self.assertEqual(parity.main(), 2)

    def test_a_failed_read_does_not_repeat_the_output(self):
        failed = mock.Mock(returncode=1, stdout="", stderr="KEY=abc123")
        with mock.patch.object(parity.subprocess, "run", return_value=failed):
            self.assertNotIn("abc123", json.dumps(parity.compare_with_production()))

    @staticmethod
    def rows():
        import hashlib
        return [{**d, "policy": dict(d["policy"]), "md5": hashlib.md5(d["content"].encode()).hexdigest()} for d in documents()]


class Environment(unittest.TestCase):
    def make(self, **kwargs):
        # No port is opened and no process started here
        with mock.patch("acceptance.stack.port", side_effect=range(20001, 20007)):
            made = stack.Stack({"chat": 1, "embeddings": 1}, **kwargs)
        self.addCleanup(shutil.rmtree, made.root, ignore_errors=True)
        return made

    def test_real_keys_need_a_ledger_that_stays(self):
        for kwargs in ({"keys": Path("/k")}, {"ledgers": Path("/l")}):
            self.assertRaises(ValueError, self.make, **kwargs)

    def test_a_second_round_goes_on_with_the_same_budget(self):
        with tempfile.TemporaryDirectory() as folder:
            books = Path(folder) / "pilot"
            first = self.make(keys=Path("/k"), ledgers=books)
            self.assertEqual(first.gateway_config["booked"], {"chat": 0, "embeddings": 0})
            gateway.ledgers(first.gateway_config)["chat"].reserve("support", "chat", {})
            second = self.make(keys=Path("/k"), ledgers=books)
            seen = gateway.usage(second.gateway_config)["chat"]
            self.assertEqual((seen["requests"], seen["spent"], seen["limit"]), (0, 1, 1))
            with mock.patch("acceptance.stack.port", side_effect=range(20001, 20007)):
                with mock.patch.object(stack.shutil, "rmtree", side_effect=shutil.rmtree) as removed:
                    self.assertRaises(ValueError, stack.Stack, {"chat": 9, "embeddings": 1}, Path("/k"), books)
            self.assertFalse(removed.call_args.args[0].exists())

    def test_only_the_gateway_is_told_where_the_keys_are(self):
        with tempfile.TemporaryDirectory() as folder:
            made = self.make(keys=Path("/somewhere/keys.env"), ledgers=Path(folder))
            self.assertEqual(made.gateway_config["keys"], "/somewhere/keys.env")
            for env in (made._backend_env(), made._sql_env()):
                self.assertNotIn("keys.env", json.dumps(env))

    def test_both_agents_reach_models_only_through_the_gateway_and_get_nothing_of_ours(self):
        ours = {"OPENAI_API_KEY": "real-key", "OPENAI_BASE_URL": "https://relay.example/v1", "AI_SQL_OPENAI_API_KEY": "real-key",
                "ANTHROPIC_API_KEY": "real-key", "EMBEDDING_API_KEY": "real-key", "POSTGRES_DSN": "postgresql://prod"}
        with mock.patch.dict(os.environ, ours):
            made = self.make()
            support, sql = made._backend_env(), made._sql_env()
        for env in (support, sql):
            self.assertFalse([name for name, value in env.items() if value in ours.values()])
        tokens = made.gateway_config["tokens"]
        self.assertEqual(len(set(tokens.values())), 3)
        self.assertEqual({support["OPENAI_API_KEY"], support["EMBEDDING_API_KEY"]}, {tokens["support"]})
        self.assertEqual(sql["AI_SQL_OPENAI_API_KEY"], tokens["sql"])
        for address in (support["OPENAI_BASE_URL"], support["EMBEDDING_BASE_URL"], sql["AI_SQL_OPENAI_BASE_URL"]):
            self.assertEqual(address, made.gateway + "/v1")

    def test_every_setting_in_parity_reaches_the_process(self):
        made, want = self.make(), parity.expected()
        support, sql = made._backend_env(), made._sql_env()
        for name, value in want["support"].items():
            self.assertEqual(support.get(name), value, name)
        for name, value in want["sql"].items():
            shown = str(value).lower() if isinstance(value, bool) else value if value is None else str(value)
            self.assertEqual(sql.get(f"AI_SQL_{name.upper()}"), shown, name)

    def test_another_model_replaces_both_agents_and_nothing_else(self):
        made = self.make(model="m")
        self.assertEqual({made.gateway_config["models"][f"{name}/chat"] for name in ("support", "sql")}, {"m"})
        self.assertEqual((made._backend_env()["OPENAI_MODEL"], made._sql_env()["AI_SQL_CODER_MODEL"]), ("m", "m"))
        self.assertEqual([line.split(":")[0] for line in parity.differences(parity.expected(), made.settings)],
                         ["support.OPENAI_MODEL", "sql.chat_model", "sql.coder_model"])

    def test_a_support_setting_changed_on_purpose_reaches_the_process_and_the_report(self):
        made = self.make(changed={"SQL_AGENT_A2A_SILENCE_S": "31"})
        self.assertEqual(made._backend_env()["SQL_AGENT_A2A_SILENCE_S"], "31")
        self.assertEqual([line.split(":")[0] for line in parity.differences(parity.expected(), made.settings)],
                         ["support.SQL_AGENT_A2A_SILENCE_S"])

    def test_the_models_are_the_ones_the_running_backend_reports(self):
        answer = {"chat": {"provider": "openai", "model": "saved-in-the-console", "api_mode": "chat"},
                  "embedding": {"backend": "remote", "model": "e", "dim": 1024, "query_prefix": ""}}
        want = {"support": {"OPENAI_MODEL": "gpt-6-luna", "EMBEDDING_MODEL": "e", "EMBEDDING_DIM": "1024"}, "sql": {}}
        self.assertEqual(parity.differences(want, {"support": stack.in_use(answer)}),
                         ["support.OPENAI_MODEL: parity.json has 'gpt-6-luna', found 'saved-in-the-console'"])
        answer["embedding"]["backend"] = "local"
        self.assertEqual(len(parity.differences(want, {"support": stack.in_use(answer)})), 3)

    def test_closing_deletes_it_and_keeps_the_logs(self):
        made = self.make()
        (made.root / "backend.log").write_text("why it stopped")
        logs = made.root.parent / (made.root.name + "-logs")
        self.addCleanup(shutil.rmtree, logs, ignore_errors=True)
        made.close(logs)
        self.assertFalse(made.root.exists())
        self.assertEqual((logs / "backend.log").read_text(), "why it stopped")

    def test_only_its_own_kind_of_environment_is_touched(self):
        cfg = self.make().cfg
        stack.owned(cfg)
        pg = cfg["ports"]["pg"]
        for name, change in {
            "another folder": {"root": str(Path.home())},
            "a folder that only looks right": {"root": "/private/tmp/aihd-stage6-x/../../../etc"},
            "another host": {"postgres_dsn": f"postgresql://acceptance:isolated@db.example:{pg}/acceptance"},
            "another database": {"postgres_dsn": f"postgresql://acceptance:isolated@127.0.0.1:{pg}/employee"},
            "production's port": {"ports": {**cfg["ports"], "pg": 5433},
                                  "postgres_dsn": "postgresql://acceptance:isolated@127.0.0.1:5433/acceptance"},
        }.items():
            with self.subTest(name):
                self.assertRaises(ValueError, stack.owned, {**cfg, **change})


if __name__ == "__main__":
    unittest.main()
