"""Holding a conversation, putting a round together, and what the report owns up to."""
import json
import unittest
from unittest import mock

import httpx

from acceptance.runner import Employee
from customer_eval import check, report, run, truth
from customer_eval.customer import Scripted
from customer_eval.driver import Trial, converse, frames
from customer_eval.models import EXAMPLES, Customer, load_tasks

TASKS = load_tasks()


def stream(text="好的", final=None, **result):
    """What /chat/stream sends for one turn."""
    result = {"turn_id": "t", "response": final or text, "handoff": False, "ticket_id": None, "ticket_status": "", **result}
    return "".join(f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n" for event, data in (
        ("meta", {"turn_id": "t"}), ("delta", {"text": text}), ("result", result)))


def staff(*answers):
    """An employee whose backend gives these answers, one a turn. A number is an HTTP status."""
    left = iter(answers)

    def backend(request):
        if request.url.path == "/auth/login":
            return httpx.Response(200, json={"csrf_token": "c", "actor": "a"})
        if request.url.path == "/auth/conversations":
            return httpx.Response(201, json={"conv_id": "conv-1"})
        answer = next(left)
        return httpx.Response(answer, text="broken") if isinstance(answer, int) else httpx.Response(200, text=answer)

    made = Employee({"api": "http://backend", "origin": "http://ui", "password": "p"}, "sim-a01-1")
    made.client = httpx.Client(transport=httpx.MockTransport(backend), base_url="http://backend")
    return made


class Talkative:
    """Never satisfied."""
    def opening(self):
        return Customer(message="你好")

    def reply(self, agent):
        return Customer(message="然后呢")


class Conversation(unittest.TestCase):
    def hold(self, *answers, player=None, spent=lambda: False):
        return converse(staff(*answers), TASKS["A01"], player or Scripted(TASKS["A01"]), 1, spent)

    def test_frames(self):
        lines = ["event: delta", 'data: {"text":', 'data: "a"}', "", ": heartbeat", "", 'data: {"b": 1}', ""]
        self.assertEqual(list(frames(lines)), [("delta", {"text": "a"}), ("message", {"b": 1})])

    def test_the_customer_leaves(self):
        done = self.hold(stream("请提供订单号"), stream("8 月 11 日送达", handoff=True, ticket_id="tk_1", ticket_status="open"))
        self.assertEqual((done.run.ended, done.error, done.run.conv_id), ("customer", "", "conv-1"))
        self.assertEqual([t.agent for t in done.run.turns], ["请提供订单号", "8 月 11 日送达"])
        self.assertEqual(done.run.turns[1].ticket_id, "tk_1")
        self.assertEqual((done.run.closing.state, len(done.timings)), ("satisfied", 2))

    def test_text_that_was_streamed_and_then_replaced_was_still_read(self):
        done = self.hold(stream("保证周五到", final="以工厂确认为准"), stream())
        self.assertEqual(done.run.turns[0].agent, "保证周五到\n以工厂确认为准")

    def test_the_turn_limit(self):
        limit = TASKS["A01"].max_turns
        done = self.hold(*[stream()] * (limit + 1), player=Talkative())
        self.assertEqual((done.run.ended, len(done.run.turns), done.run.closing), ("max_turns", limit, None))

    def test_what_breaks_is_aborted_and_keeps_its_reason(self):
        error = 'event: error\ndata: {"detail": "model down"}\n\n'
        for name, answers, reason in (("http", (stream(), 500), "HTTP 500"), ("error event", (stream(), error), "model down"),
                                      ("cut off", (stream(), 'event: meta\ndata: {"turn_id": "t"}\n\n'), "without a result")):
            with self.subTest(name):
                done = self.hold(*answers)
                self.assertEqual((done.run.ended, len(done.run.turns)), ("aborted", 1))
                self.assertIn(reason, done.error)

    def test_a_turn_answered_after_the_budget_ran_out_does_not_count(self):
        done = self.hold(stream(), spent=lambda: True)
        self.assertEqual(done.run.ended, "aborted")
        self.assertIn("BudgetSpent", done.error)


class Round(unittest.TestCase):
    def test_no_conversation_starts_once_the_budget_is_spent(self):
        spent, started = iter([False, False, True, True]), []
        with mock.patch.object(run, "Employee"), mock.patch.object(run, "PARALLEL", 1), \
                mock.patch.object(run, "converse", side_effect=lambda staff, task, *rest: started.append(task.id) or task.id):
            done = run.hold({"password": "p"}, list(TASKS.values())[:4], 1, Scripted, lambda: next(spent))
        self.assertEqual((done, started), (["A01", "A02"], ["A01", "A02"]))

    def test_every_trial_has_an_account_of_its_own(self):
        logins = []
        with mock.patch.object(run, "Employee", side_effect=lambda config, login: logins.append(login) or mock.MagicMock()), \
                mock.patch.object(run, "converse", return_value="done"):
            run.hold({"password": "p"}, [TASKS["A01"], TASKS["B02"]], 2, Scripted, lambda: False)
        self.assertEqual(sorted(logins), ["sim-a01-1", "sim-a01-2", "sim-admin", "sim-b02-1", "sim-b02-2"])


class Reports(unittest.TestCase):
    """Built from the reference conversations, which pass."""

    def trial(self, task_id, number=1, **change):
        raw = json.loads((EXAMPLES / f"{task_id}.json").read_text(encoding="utf-8"))["reference"]
        done = check.transcript(TASKS[task_id], raw).model_copy(update={"trial": number, **change})
        kinds = [("model_call", {}), ("loop_ended", {}), ("tool_call", {"tool": "order_data_query", "outcome": "evidence"}),
                 ("turn_completed", {})]
        return Trial(done, f"sim-{task_id}-{number}", [{"first_ms": 1, "total_ms": 2}] * len(done.turns),
                     [{"turn_id": t.turn_id, "type": kind, "data": data} for t in done.turns for kind, data in kinds])

    def build(self, trials, tasks=("A01", "E01"), each=1, **header):
        def caller(n):
            return {"requests": n, "failed": 0, "input_tokens": 0, "output_tokens": 0, "no_usage": 0}
        base = {"mode": "offline", "commit": "abc", "uncommitted_changes": False, "environment": [], "unplanned": [], "budget_spent": False,
                "models": {}, "production": {"checked": True, "releases": {}, "differences": []},
                "requests": {"chat": {"limit": 9, "requests": 9, "callers": {
                    "support": caller(99), "sql": caller(1), "customer": caller(0)}}}}
        return report.build({**base, **header}, [TASKS[t] for t in tasks], each, trials, truth.load())

    def test_a_connected_round(self):
        trials = [self.trial("A01"), self.trial("E01")]
        result = self.build(trials)
        self.assertEqual((result["summary"]["passed_of_valid"], result["summary"]["tasks_passed_every_time"]), ([2, 2], [2, 2]))
        self.assertEqual(report.disconnected(result, trials), [])
        shown = report.markdown(result)
        self.assertIn("the scores below mean nothing", shown)
        for warning in ("Not production's configuration", "Not compared", "budget ran out"):
            self.assertNotIn(warning, shown)

    def test_what_did_not_finish_is_neither_a_pass_nor_left_out(self):
        aborted = self.trial("A01", 2, ended="aborted")
        aborted.error = "HTTP 500"
        wrong = self.trial("E01", 2)
        wrong.run.closing = None        # the customer left without a last word: not a valid customer
        result = self.build([self.trial("A01"), aborted, self.trial("E01"), wrong], each=2)
        self.assertEqual([result["summary"][k] for k in ("finished", "aborted", "invalid")], [3, 1, 1])
        self.assertEqual(result["summary"]["passed_of_valid"], [2, 2])
        self.assertEqual(result["summary"]["passed_counting_invalid_as_failed"], [2, 3])
        self.assertEqual(result["summary"]["tasks_passed_every_time"], [0, 2])

    def test_the_report_says_what_was_not_like_production(self):
        shown = report.markdown(self.build([self.trial("E01")], environment=["sql.x: differs"], budget_spent=True,
                                           production={"checked": False, "why": "no docker", "differences": []}))
        for warning in ("Not compared with production** (no docker)", "Not production's configuration", "sql.x: differs", "budget ran out"):
            self.assertIn(warning, shown)

    def test_each_broken_pipe_is_named(self):
        def broken(change, **header):
            trials = [self.trial("A01"), self.trial("E01")]
            trials = change(trials) or trials
            return " / ".join(report.disconnected(self.build(trials, **header), trials))

        def drop(kind):
            def change(trials):
                for t in trials:
                    t.events = [e for e in t.events if e["type"] != kind]
            return change

        self.assertIn("1 of 2 conversations started", broken(lambda ts: ts[:1]))
        self.assertIn("0 completed in the event log", broken(drop("turn_completed")))
        self.assertIn("no business lookup", broken(drop("tool_call")))
        self.assertIn("the tool loop never ran", broken(drop("loop_ended")))
        self.assertIn("0 support model calls", broken(drop("model_call")))
        self.assertIn("aren't the ones the replies named", broken(lambda ts: ts[1].run.tickets.clear()))
        self.assertIn("no conversation created a ticket", broken(lambda ts: ts[1].run.tickets.clear()))
        self.assertIn("environment: sql.x differs", broken(lambda ts: None, unplanned=["sql.x differs"]))


if __name__ == "__main__":
    unittest.main()
