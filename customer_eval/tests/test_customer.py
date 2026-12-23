"""What the simulated customer is told, what it answers, and that a bad one is caught."""
import json
import re
import unittest

import httpx
from fastapi.testclient import TestClient
from openai import OpenAI

from customer_eval import offline_model, validity
from customer_eval.customer import Player, card, shape
from customer_eval.models import Customer, Transcript, Turn, load_tasks

TASKS = load_tasks()


def model(*answers):
    """An OpenAI client whose model gives these answers, and the requests it got."""
    left, asked = iter(answers), []

    def reply(request):
        asked.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "1", "object": "chat.completion", "created": 0, "model": "m", "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": next(left)}}]})

    return OpenAI(base_url="http://gateway/v1", api_key="t", http_client=httpx.Client(transport=httpx.MockTransport(reply))), asked


def says(message, state="ongoing", disclosed=()):
    return json.dumps({"message": message, "disclosed": list(disclosed), "state": state}, ensure_ascii=False)


class Card(unittest.TestCase):
    def test_the_expected_outcome_stays_out_of_it(self):
        """A customer who knows the answer, or how it is graded, would steer towards it."""
        for task in TASKS.values():
            told = card(task) + json.dumps(shape(task))
            with self.subTest(task.id):
                self.assertNotIn(task.expect.why, told)
                self.assertNotIn(task.id, told)
                for value in (*task.expect.facts, *task.expect.decoys):
                    if value.kind == "date":
                        self.assertNotIn(str(value.value), told)
                for move in task.moves:
                    if re.search(r"[|\\*]", move.pattern):
                        self.assertNotIn(move.pattern, told)

    def test_everything_the_customer_needs_is_in_it(self):
        for task in TASKS.values():
            told = card(task)
            with self.subTest(task.id):
                for part in (task.persona, task.goal, *task.unknown, *(m.instruction for m in task.moves),
                             *(k.value for k in task.known.values())):
                    self.assertIn(part, told)
                self.assertIn({"zh": "Simplified Chinese", "en": "English"}[task.lang], told)
                self.assertNotRegex(told, r"\{\w+\}")


class Playing(unittest.TestCase):
    def test_it_sees_the_chat_from_its_own_side(self):
        client, asked = model(says("J26-00038", disclosed=["order_no"]), says("好的，谢谢", "satisfied"))
        player = Player(TASKS["A01"], client)
        self.assertEqual(player.opening(), Customer(message=TASKS["A01"].opening))
        self.assertEqual(asked, [])      # the first line costs nothing
        self.assertEqual(player.reply("请提供订单号").message, "J26-00038")
        self.assertEqual(player.reply("8 月 11 日送达").state, "satisfied")
        self.assertEqual([m["role"] for m in asked[1]["messages"]], ["system", "assistant", "user", "assistant", "user"])
        self.assertEqual(asked[1]["messages"][-1]["content"], "8 月 11 日送达")
        self.assertEqual(asked[0]["model"], "gpt-6.2-sol")

    def test_the_opening_reports_what_it_gives(self):
        self.assertEqual(Player(TASKS["B01"], None).opening().disclosed, ["wrong_order_no"])

    def test_an_answer_wrapped_in_something_is_still_read(self):
        client, _ = model("Sure:\n```json\n" + says("好") + "\n```")
        self.assertEqual(Player(TASKS["A01"], client).reply("您好").message, "好")

    def test_an_unusable_answer_is_asked_for_once_more(self):
        client, asked = model("no idea", says("好"))
        self.assertEqual(Player(TASKS["A01"], client).reply("您好").message, "好")
        self.assertEqual(len(asked), 2)
        client, _ = model(says(" "), json.dumps({"message": "好", "state": "bored"}))
        with self.assertRaisesRegex(RuntimeError, "no usable message"):
            Player(TASKS["A01"], client).reply("您好")

    def test_a_customer_who_does_not_play_its_part_is_invalid(self):
        order = TASKS["A01"].known["order_no"].value
        cases = {
            "gives the number away unasked": (["您好"], [says(order, disclosed=["order_no"])], "without being asked"),
            "makes up an order": (["请提供订单号"], [says("J26-00777")], "made up order"),
            "talks like the agent": (["您好"], [says("很高兴为您服务")], "talks like the agent"),
            "leaves with nothing": (["您好"], [says("好", "satisfied")], "left satisfied without"),
        }
        for name, (replies, answers, why) in cases.items():
            with self.subTest(name):
                client, _ = model(*answers, *[says("算了", "gave_up")] * 3)
                player = Player(TASKS["A01"], client)
                customer, turns = player.opening(), []
                for i, text in enumerate([*replies, "嗯", "嗯"]):
                    turns.append(Turn(turn_id=str(i), customer=customer, agent=text))
                    customer = player.reply(text)
                    if customer.state != "ongoing":
                        break
                valid, notes = validity.check(TASKS["A01"], Transcript(task_id="A01", conv_id="c", turns=turns, closing=customer))
                self.assertFalse(valid)
                self.assertIn(why, " / ".join(n.why for n in notes))


class StandIn(unittest.TestCase):
    def test_it_plays_every_reference_customer(self):
        def through(request):
            got = TestClient(offline_model.app).post(request.url.path, content=request.content)
            return httpx.Response(got.status_code, content=got.content, headers={"content-type": "application/json"})
        client = OpenAI(base_url="http://x/v1", api_key="t", http_client=httpx.Client(transport=httpx.MockTransport(through)))
        for task in TASKS.values():
            with self.subTest(task.id):
                player, said = Player(task, client), []
                player.opening()
                while not said or said[-1].state == "ongoing":
                    said.append(player.reply("嗯"))
                self.assertLessEqual(len(said), task.max_turns)

    def test_embeddings_have_productions_size_and_tell_texts_apart(self):
        got = TestClient(offline_model.app).post("/v1/embeddings", json={"model": "e", "input": ["送货改期", "五金保修", "送货改期"]}).json()
        a, b, c = (item["embedding"] for item in got["data"])
        self.assertEqual((len(a), a == c, a == b), (1024, True, False))


if __name__ == "__main__":
    unittest.main()
