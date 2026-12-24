"""Holding a conversation, putting a round together, and what the report owns up to."""
import contextlib
import copy
import io
import json
import unittest
from pathlib import Path
from unittest import mock

import httpx

from acceptance.runner import Employee
from customer_eval import check, report, run, truth
from customer_eval.driver import Trial, converse, frames
from customer_eval.models import EXAMPLES, Customer, Transcript, load_tasks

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


class Lines:
    """A customer who says these lines, and the last one for ever."""
    def __init__(self, *lines):
        self.lines = [line if isinstance(line, Customer) else Customer(message=line) for line in lines]

    def opening(self):
        return self.lines.pop(0)

    def reply(self, agent):
        return self.lines.pop(0) if len(self.lines) > 1 else self.lines[0]


def patient():
    return Lines(TASKS["A01"].opening, Customer(message="J26-00038", disclosed=["order_no"]), Customer(message="好", state="satisfied"))


class Conversation(unittest.TestCase):
    def hold(self, *answers, player=None, stopped=lambda: ""):
        return converse(staff(*answers), TASKS["A01"], player or patient(), 1, stopped)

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
        done = self.hold(*[stream()] * (limit + 1), player=Lines("你好", "然后呢"))
        self.assertEqual((done.run.ended, len(done.run.turns), done.run.closing), ("max_turns", limit, None))

    def test_what_breaks_is_aborted_and_keeps_its_reason(self):
        error = 'event: error\ndata: {"detail": "model down"}\n\n'
        for name, answers, reason in (("http", (stream(), 500), "HTTP 500"), ("error event", (stream(), error), "model down"),
                                      ("cut off", (stream(), 'event: meta\ndata: {"turn_id": "t"}\n\n'), "without a result")):
            with self.subTest(name):
                done = self.hold(*answers)
                self.assertEqual((done.run.ended, len(done.run.turns)), ("aborted", 1))
                self.assertIn(reason, done.error)

    def test_a_turn_answered_after_the_gateway_closed_does_not_count(self):
        done = self.hold(stream(), stopped=lambda: "the budget is spent")
        self.assertEqual((done.run.ended, done.error), ("aborted", "Stopped: the budget is spent"))


class Round(unittest.TestCase):
    def hold(self, tasks, trials=1, stopped=lambda: "", ended=("customer",), valid=(True,)):
        """hold() with every conversation replaced. ended and valid go by attempt; the last one repeats."""
        logins, kept = [], []

        def conversation(staff, task, player, trial, stop):
            attempt = int(staff.login_name[-1])
            result = Transcript(task_id=task.id, trial=trial, conv_id="c", turns=[], ended=ended[min(attempt, len(ended) - 1)])
            return Trial(result, staff.login_name)

        def employee(config, login):
            made = mock.MagicMock(login_name=login)
            made.request.side_effect = lambda *args, json, **rest: logins.append(json["login"])
            made.login.return_value = made
            return made

        def judged(task, result):
            attempt = sum(k.run.task_id == task.id and k.run.trial == result.trial for k in kept) - 1
            return valid[min(attempt, len(valid) - 1)], []

        with mock.patch.object(run, "Employee", side_effect=employee), mock.patch.object(run, "PARALLEL", 1), \
                mock.patch.object(run, "converse", side_effect=conversation), \
                mock.patch.object(run.validity, "check", side_effect=judged):
            done = run.hold({"password": "p"}, [TASKS[t] for t in tasks], trials, lambda task: None, stopped, kept.append)
        self.assertEqual(done, kept)        # each one is saved as it ends
        return [(t.run.task_id, t.run.trial, t.attempt) for t in done], done, logins

    def test_no_conversation_starts_once_the_gateway_has_closed(self):
        answers = iter(["", "", "closed", "closed"])
        self.assertEqual(self.hold(["A01", "A02", "B01", "B02"], stopped=lambda: next(answers))[0], [("A01", 1, 0), ("A02", 1, 0)])

    def test_every_conversation_has_an_account_of_its_own(self):
        _, done, logins = self.hold(["A01", "B02"], trials=2, valid=(False, True))
        used = [t.login for t in done]
        self.assertEqual((len(used), len(set(used)), set(used) <= set(logins)), (8, 8, True))
        self.assertEqual(len(logins), len(set(logins)))

    def test_an_invalid_customer_is_replaced_at_most_twice(self):
        self.assertEqual(self.hold(["A01"], valid=(True,))[0], [("A01", 1, 0)])
        self.assertEqual(self.hold(["A01"], valid=(False, True))[0], [("A01", 1, 0), ("A01", 1, 1)])
        self.assertEqual(len(self.hold(["A01"], valid=(False,))[0]), 3)
        # What broke is reported, not tried until it works
        self.assertEqual(len(self.hold(["A01"], ended=("aborted",), valid=(False,))[0]), 1)


class Starting(unittest.TestCase):
    """A round that costs money doesn't start by accident."""

    def refused(self, *argv):
        with contextlib.redirect_stderr(io.StringIO()) as said, self.assertRaises(SystemExit):
            run.arguments(list(argv))
        return said.getvalue()

    def test_the_command_line(self):
        self.assertIn("required", self.refused())
        self.assertIn("not allowed with", self.refused("--offline", "--real", "k"))
        for missing in ([], ["--budget", "pilot"], ["--requests", "700"], ["--budget", "../x", "--requests", "700"]):
            self.assertIn("approved budget", self.refused("--real", "k", *missing))
        self.assertIn("no such task", self.refused("--offline", "--task", "Z99"))
        self.assertEqual(run.arguments(["--real", "k", "--budget", "pilot", "--requests", "700"]).requests, 700)

    def test_only_a_known_support_setting_can_be_changed_on_purpose(self):
        changed = run.arguments(["--offline", "--support", "SQL_AGENT_A2A_SILENCE_S=30"]).support
        self.assertEqual(changed, {"SQL_AGENT_A2A_SILENCE_S": "30"})
        for pair in ("NOT_THERE=1", "OPENAI_API_KEY=x", "OPENAI_MODEL=m", "SQL_AGENT_A2A_SILENCE_S"):
            with self.subTest(pair), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                run.arguments(["--offline", "--support", pair])

    def test_the_holdout_tasks_run_only_when_asked_for(self):
        def splits(*argv):
            return {task.split for task in run.chosen(run.arguments(["--offline", *argv]))}
        self.assertEqual(splits(), {"dev"})
        self.assertEqual(splits("--split", "holdout"), {"holdout"})
        self.assertEqual(len(run.chosen(run.arguments(["--offline", "--split", "all"]))), len(TASKS))
        held_out = next(task.id for task in TASKS.values() if task.split == "holdout")
        self.assertEqual([task.id for task in run.chosen(run.arguments(["--offline", "--task", held_out]))], [held_out])

    def test_nothing_starts_when_the_result_could_not_be_used(self):
        good = {"uncommitted_changes": False, "production": {"checked": True, "differences": []}}
        self.assertEqual(run.not_ready(good, Path(__file__)), [])
        for name, header, keys in (
                ("uncommitted changes", {**good, "uncommitted_changes": True}, Path(__file__)),
                ("could not be read", {**good, "production": {"checked": False, "why": "x", "differences": []}}, Path(__file__)),
                ("production has changed", {**good, "production": {"checked": True, "differences": ["m"]}}, Path(__file__)),
                ("no key file", good, Path("/nowhere"))):
            self.assertIn(name, " ".join(run.not_ready(header, keys)))
        with mock.patch.object(run, "revision", return_value={"commit": "x", "uncommitted_changes": True}), \
                mock.patch.object(run.parity, "compare_with_production", return_value=good["production"]), \
                mock.patch.object(run, "Stack") as started, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run.main(["--real", "k", "--budget", "pilot", "--requests", "700"]), 2)
            started.assert_not_called()


class Reports(unittest.TestCase):
    """Built from the reference conversations, which pass."""

    def trial(self, task_id, number=1, attempt=0, **change):
        raw = json.loads((EXAMPLES / f"{task_id}.json").read_text(encoding="utf-8"))["reference"]
        done = check.transcript(TASKS[task_id], raw).model_copy(update={"trial": number, **change})
        kinds = [("model_call", {}), ("loop_ended", {}), ("tool_call", {"tool": "order_data_query", "outcome": "evidence"}),
                 ("turn_completed", {})]
        return Trial(done, f"sim-{task_id}-{number}", attempt, [{"first_ms": 1, "total_ms": 2}] * len(done.turns),
                     [{"turn_id": t.turn_id, "type": kind, "data": data} for t in done.turns for kind, data in kinds])

    def build(self, trials, tasks=("A01", "E01"), each=1, **header):
        def caller(n):
            return {"requests": n, "failed": 0, "input_tokens": 0, "output_tokens": 0, "no_usage": 0}
        base = {"mode": "offline", "commit": "abc", "uncommitted_changes": False, "environment": [], "on_purpose": [], "stopped": "",
                "models": {}, "production": {"checked": True, "releases": {}, "differences": []},
                "requests": {kind: {"limit": 200, "requests": 109, "spent": 109, "callers": {
                    "support": caller(99), "sql": caller(1), "customer": caller(9)}} for kind in ("chat", "embeddings")}}
        return report.build({**base, **header}, [TASKS[t] for t in tasks], each, trials, truth.load())

    def test_a_connected_round(self):
        trials = [self.trial("A01"), self.trial("E01")]
        result = self.build(trials)
        self.assertEqual((result["summary"]["passed_of_valid"], result["summary"]["tasks_passed_every_time"]), ([2, 2], [2, 2]))
        self.assertEqual(report.unfinished(result) + report.disconnected(result, trials), [])
        shown = report.markdown(result)
        self.assertIn("the scores below mean nothing", shown)
        for warning in ("Not production's configuration", "Not compared", "was stopped"):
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

    def test_a_re_run_replaces_the_invalid_one_in_one_number_and_not_in_the_other(self):
        bad, again = self.trial("E01"), self.trial("E01", attempt=1)
        bad.run.closing = None
        result = self.build([self.trial("A01"), bad, again], mode="real")
        summary = result["summary"]
        self.assertEqual((summary["passed_of_valid"], summary["passed_counting_invalid_as_failed"]), ([2, 2], [2, 3]))
        self.assertEqual((summary["tasks_passed_every_time"], summary["tasks_passed_counting_invalid_as_failed"]), ([2, 2], [1, 2]))
        self.assertEqual(report.unfinished(result), [])
        shown = report.markdown(result)
        self.assertIn("1 of 3 conversations had an invalid customer. Use this round", shown)
        self.assertIn("| E01 | 1 re-run 1 | pass |", shown)

    def test_the_file_to_read_has_both_sides_the_expectation_and_the_grades(self):
        trials = [self.trial("A01"), self.trial("E01")]
        trials[0].run.turns[-1].agent = "计划日期是 2026-08-09。"
        shown = report.reading(self.build(trials), trials, [TASKS["A01"], TASKS["E01"]])
        for part in (TASKS["A01"].goal, TASKS["A01"].opening, "> 计划日期是 2026-08-09。", "Should learn delivered_date: 2026-08-11",
                     "G2_facts: FAIL", "whole conversation: delivered_date: 2026-08-11 never reached the customer\n", "Handoff required", "Customer: valid"):
            self.assertIn(part, shown)
        self.assertEqual(shown.count("- [ ] Read."), 2)

    def test_the_report_says_what_was_not_like_production(self):
        shown = report.markdown(self.build([self.trial("E01")], environment=["sql.x: differs"], stopped="the budget is spent",
                                           production={"checked": False, "why": "no docker", "differences": []}))
        for warning in ("Not compared with production** (no docker)", "Not production's configuration", "sql.x: differs",
                        "The round was stopped: the budget is spent"):
            self.assertIn(warning, shown)

    def test_another_model_is_named_and_breaks_nothing(self):
        trials = [self.trial("A01"), self.trial("E01")]
        result = self.build(trials, on_purpose=["sql.chat_model: differs"],
                            models={"support/chat": "m", "sql/chat": "other", "customer/chat": "m"})
        shown = report.markdown(result)
        self.assertIn("- on purpose: sql.chat_model: differs", shown)
        self.assertIn("played by the same model as support.**", shown)
        self.assertEqual(report.disconnected(result, trials), [])

    def test_a_later_handoff_may_name_the_ticket_the_first_one_filed(self):
        trials = [self.trial("A01"), self.trial("E01")]
        run = trials[1].run
        first = next(turn for turn in run.turns if turn.handoff)
        again = copy.deepcopy(first)
        again.turn_id = "turn_again"
        run.turns.append(again)
        trials[1].events.append({**next(e for e in trials[1].events if e["type"] == "turn_completed"), "turn_id": "turn_again"})
        named = "aren't the ones the replies named"
        self.assertNotIn(named, " / ".join(report.disconnected(self.build(trials), trials)))
        again.ticket_id = "tk_never_filed"
        self.assertIn(named, " / ".join(report.disconnected(self.build(trials), trials)))

    def test_each_broken_pipe_is_named(self):
        def broken(change, **header):
            trials = [self.trial("A01"), self.trial("E01")]
            trials = change(trials) or trials
            result = self.build(trials, **header)
            return " / ".join(report.unfinished(result) + report.disconnected(result, trials))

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
        self.assertIn("environment: sql.x differs", broken(lambda ts: None, environment=["sql.x differs"]))
        self.assertIn("the round was stopped: spent", broken(lambda ts: None, stopped="spent"))
        silent = self.build([self.trial("A01")])["header"]["requests"]
        for kind, name in (("chat", "customer"), ("embeddings", "sql")):
            silent[kind]["callers"][name]["requests"] = 0
        said = broken(lambda ts: None, requests=silent)
        self.assertIn("the ledger has 0 requests", said)
        self.assertIn("no embedding request from sql", said)


if __name__ == "__main__":
    unittest.main()
