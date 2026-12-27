"""Tests of the shared execution gate and authenticated experience controls."""

import asyncio
import unittest
from unittest.mock import patch
import test_shared_coding as fixtures
import test_team_work as work
from test_agent_engine import collect, call, answer, of
from agent.team_work import TeamSession
from agent.team import Roster
from agent.team_memory import TeamMemory
from agent.team_programming import _can_overlap

Q = "请写 Python 函数 inc(x)，把整数加一。只打印一行 inc(3) 的结果。"
TEST = '{"function":"inc","cases":[{"args":[1],"expected":2},{"args":[-1],"expected":0}],"review":false}'
SRC = "def inc(x): return x+1\nprint(inc(3))"


def program(steps, *, lanes=2, budget=2048):
    turn, fake = work.run_code(
        steps, work.options(concurrency=lanes, max_tokens=budget)
    )
    turn._prompt = Q
    turn.team_work = TeamSession(turn, turn.team_work.options, Roster(), False)
    return turn, fake


class Efficiency(unittest.IsolatedAsyncioTestCase):
    async def test_join_before_preview_and_execution(self):
        # Delay the independent worker. The developer must not wait to start generating.
        turn, fake = program([call("a", {"code": SRC}, "run_python")])
        saw_developer = False

        async def delayed(s):
            nonlocal saw_developer
            for i in range(100):
                if fake.requests:
                    break
                await asyncio.sleep(0.01)
            saw_developer = bool(fake.requests)
            await asyncio.sleep(0.06)
            return TEST

        with patch("agent.team_programming._paired_plan", delayed):
            events = await collect(turn)
        self.assertTrue(saw_developer)
        self.assertEqual(events[-1].status, "completed", events[-5:])
        a = next(e for e in of(events, "step.start") if e.tool == "run_python")
        b = next(e for e in of(events, "step.end") if e.step_id == a.step_id)
        self.assertEqual(a.input, b.input)
        self.assertIn("# Castorice: independent checks", a.input["code"])
        self.assertNotIn("expected", a.input["code"])
        self.assertEqual(b.output["stdout"].strip(), "4")
        self.assertNotIn("result", b.output)
        self.assertEqual(turn.team_work.probe["compared"], 2)
        self.assertEqual(len(turn.team_work.completed_agents), 2)
        self.assertEqual(turn.team_work.checks, 1)
        self.assertNotIn(TEST, str(fake.requests))

    async def test_mismatch_never_overrules_runner(self):
        turn, fake = program(
            [
                answer(TEST.replace('"expected":2', '"expected":10')),
                call("a", {"code": SRC}, "run_python"),
                answer(work.CHECK),
            ],
            lanes=1,
            budget=4096,
        )
        events = await collect(turn)
        self.assertEqual(turn.team_work.probe["conflicts"], 1, events[-6:])
        self.assertEqual(turn.coding.attempts, 1)
        self.assertEqual(turn.team_work.conflicts, 1)
        self.assertEqual(len(fake.requests), 3)
        self.assertEqual(len(turn.team_work.completed_agents), 3)
        self.assertEqual(turn.coding.last_run.output["exit_code"], 0)
        self.assertNotIn("expected", str(fake.requests[1]["body"]["input"]))
        self.assertNotRegex(turn.coding.last_run.input["code"], r"\b10\b")
        self.assertEqual(turn.team_work.peak, 1)

    async def test_reassign_malformed_independent_input(self):
        turn, fake = program(
            [
                answer("def inc(x): return 5"),
                call("a", {"code": SRC}, "run_python"),
                answer(work.CHECK),
            ],
            lanes=1,
            budget=4096,
        )
        events = await collect(turn)
        self.assertEqual(events[-1].status, "completed", events[-5:])
        self.assertEqual(len(turn.team_work.completed_agents), 2)
        self.assertEqual(len(turn.team_work.launched), 3)
        self.assertNotIn("return 5", str(fake.requests[1]["body"]))
        self.assertEqual(turn.team_work.checks, 0)

    def test_domain_order_is_not_a_workflow_dependency(self):
        turn, _ = program([])
        s = turn.team_work
        for clause in ("先锁定后支付。", "按输入先后排序。", "先检查日期再记录事件。"):
            s.question = Q + clause
            self.assertTrue(_can_overlap(s), clause)
        for clause in (
            "先设计用例，然后写代码。",
            "先分析需求再开发。",
            "write tests first",
        ):
            s.question = Q + clause
            self.assertFalse(_can_overlap(s), clause)

    async def test_finished_peer_does_not_shrink_repair_budget(self):
        from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
        from agent.team_work import RequestGate

        turn, _ = program([])
        session = turn.team_work
        session.spent = 5
        turn.coding.attempts = 1
        session.expected_peer = asyncio.get_running_loop().create_future()
        session.expected_peer.set_result("")
        ctx = ModelRequestContext(
            model=turn._model,
            messages=[],
            model_settings={},
            model_request_parameters=ModelRequestParameters(),
        )
        gate = RequestGate(session, 4096, leave_review=True, dynamic=True)
        self.assertEqual(gate.begin(ctx).model_settings["max_tokens"], 2048 - 5 - 256)
        self.assertEqual(session.remaining, 256)
        self.assertEqual(session.expansions, 1)

    async def test_numeric_disagreement_requires_independent_recheck(self):
        conflict = answer(
            '{"action":"accept","note":"Sample returns 9.","expected_output":9}'
        )
        turn, fake = program(
            [
                answer(TEST.replace('"expected":2', '"expected":10')),
                call("a", {"code": SRC}, "run_python"),
                conflict,
                answer("The program adds one."),
                conflict,
            ],
            lanes=1,
            budget=4096,
        )
        events = await collect(turn)
        self.assertEqual(len(fake.requests), 5)
        self.assertEqual(events[-1].status, "incomplete")
        self.assertEqual(turn.coding.attempts, 1)
        self.assertIn("untrusted_submission", str(fake.requests[3]["body"]))
        self.assertNotIn("stdout", str(fake.requests[3]["body"]))

    def test_numeric_scope(self):
        from agent.team_programming import _prediction_conflict

        self.assertTrue(_prediction_conflict("", "合计，返回18。", "12"))
        self.assertFalse(_prediction_conflict('{"expected_output":12.00}', "", "12"))
        self.assertFalse(
            _prediction_conflict('{"expected_output":12}', "", "trace output")
        )

    async def test_limited_roster_reuses_independent_reviewer(self):
        turn, fake = program(
            [
                answer(TEST.replace('"expected":2', '"expected":10')),
                call("a", {"code": SRC}, "run_python"),
                answer(work.CHECK),
            ],
            lanes=1,
        )
        events = await collect(turn)
        self.assertEqual(events[-1].status, "completed")
        roles = [r.input for r in of(events, "step.start") if r.tool == "subtask"]
        self.assertEqual(
            [r["kind"] for r in roles], ["tester", "developer", "reviewer"]
        )
        self.assertEqual(roles[0]["agent"], roles[2]["agent"])
        self.assertNotEqual(roles[1]["agent"], roles[2]["agent"])
        self.assertEqual(turn.team_work.max_tokens, 2048)

    async def test_denial_and_budget_do_not_expand_scope(self):
        turn, fake = program([])
        s = turn.team_work
        self.assertLessEqual(s.allowance("developer", 8192), 2048)
        self.assertEqual(s.expand("developer", 10000), s.max_tokens)
        self.assertGreater(s.expansions, 0)
        self.assertTrue(_can_overlap(s))
        for q in ("只运行 " + Q, "原样运行 " + Q, "先给出架构设计，再开始开发。" + Q):
            s.question = q
            self.assertFalse(_can_overlap(s))
        turn.cancel()
        self.assertEqual(len(fake.requests), 0)

    async def test_model_scoped_experience_is_advisory(self):
        turn, _ = program([])
        m = TeamMemory()
        route = dict(provider="modelbest", model="one", mode="cloud")
        owner = m.bind("lab", "app", route)
        for _ in range(3):
            owner.record(
                "sandbox",
                status="completed",
                calls=2,
                contributors=2,
                concurrency=2,
                output_tokens=100,
                elapsed_ms=50,
            )
        session = TeamSession(
            turn, turn.team_work.options, Roster(), True, memory=owner
        )
        self.assertEqual(session.memory_strategy, "compact")
        self.assertEqual(session.max_tokens, 2048)
        self.assertLess(session.initial_tokens, 1280)
        self.assertGreaterEqual(session.members, 2)
        other = TeamSession(
            turn,
            turn.team_work.options,
            Roster(),
            True,
            memory=m.bind("lab", "app", dict(route, model="two")),
        )
        self.assertEqual(other.memory_samples, 0)


class ScopedExperience(unittest.TestCase):
    setUp = fixtures.PairedCodingTests.setUp
    server = fixtures.PairedCodingTests.server
    start = fixtures.PairedCodingTests.start
    review = fixtures.PairedCodingTests.review
    discover = fixtures.PairedCodingTests.discover
    pair = fixtures.PairedCodingTests.pair
    caps = fixtures.PairedCodingTests.caps

    def test_paired_memory_no_scope_override(self):
        path = "/api/v1/host/team/memory"
        with self.server() as client:
            _, a = self.pair("castorice-md")
            _, b = self.pair("castorice-lab")
            self.assertEqual(self.caps(a)["dispatch"]["efficient_team"], 1)
            self.assertIn(client.get(path).status_code, (401, 403))
            self.assertTrue(client.get(path, headers=a).json()["enabled"])
            for invalid in [
                {"action": "disable", "owner": "another"},
                {"action": "bogus"},
            ]:
                self.assertEqual(
                    client.post(path, headers=a, json=invalid).status_code, 422
                )
            self.assertFalse(
                client.post(path, headers=a, json={"action": "disable"}).json()[
                    "enabled"
                ]
            )
            self.assertTrue(client.get(path, headers=b).json()["enabled"])
            self.assertEqual(
                client.post(path, headers=a, json={"action": "clear"}).json()[
                    "samples"
                ],
                0,
            )
            self.assertFalse(client.get(path, headers=a).json()["enabled"])
            self.assertTrue(
                client.post(path, headers=a, json={"action": "enable"}).json()[
                    "enabled"
                ]
            )
            self.assertEqual(len(self.fake.requests), 0)
