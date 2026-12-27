"""Team analysis and coding through the actual paired API. Only synthetic data is used."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_shared_coding as fixtures
from agent.coding import CodingRequest, CodingSession
from agent.engine import Turn, TurnStopped
from agent.local_code import sandbox_tool
from agent.team import Roster
from agent.team_feed import Timeline
from agent.team_checks import contract, with_tests
from agent.team_request import TeamOptions, member_count
from agent.team_work import TeamSession, RequestGate
from test_agent_engine import answer, call, collect, of
from test_dashscope_responses import FakeDashScope
from test_host_protocol import stream

QUESTION = "请测试 Python 函数 total_amount(values)，把字符串金额转整数求和并实际运行。"
CASES = '{"function":"total_amount","cases":[{"args":[["2","8"]],"expected":10},{"args":[[]],"expected":0}]}'
BAD = "def total_amount(values):\n    return sum(values)\nprint(total_amount(['12','15','8']))"
OK = BAD.replace("sum(values)", "sum(int(x) for x in values)")


def options(mode="on", **kw):
    return TeamOptions(version=1, mode=mode, **kw)


def run_code(steps, opts=None, cloud=False):
    fake = FakeDashScope(*steps)
    turn = Turn(
        fake.model(),
        QUESTION,
        tools=[sandbox_tool()],
        cloud_results=cloud,
        cloud_guard=lambda: True,
    )
    turn.coding = CodingSession(CodingRequest(**fixtures.options()))
    turn.team_work = TeamSession(turn, opts or options(), Roster(), cloud)
    return turn, fake


PAIR = '{"developer":"implement","reviewer":"check input boundary","support":[]}'
CHECK = '{"action":"accept","note":"The implementation handles empty input."}'
VERIFY = '{"developer":"implement","reviewer":"check boundaries","support":[{"role":"tester","task":"edge inputs","when":"before"}]}'
FULL = '{"developer":"implement","reviewer":"check boundaries","support":[{"role":"architect","task":"specify input shape","when":"before"},{"role":"tester","task":"edge inputs","when":"before"}]}'


class ProgramTeam(unittest.IsolatedAsyncioTestCase):
    async def test_fix_actual_error_and_verify_independently(self):
        turn, fake = run_code(
            [
                answer(FULL),
                answer("convert integers"),
                answer(CASES),
                call("a", {"code": BAD}, "run_python"),
                call("b", {"code": OK}, "run_python"),
                answer(CHECK),
            ],
            options(concurrency=1),
        )
        events = await collect(turn)
        self.assertEqual(events[-1].status, "completed", events[-5:])
        timeline = Timeline("test", turn.message_id)
        for e in events:
            timeline.observe(e)
        rows = timeline.snapshot()["nodes"]
        self.assertEqual(
            [n["kind"] for n in rows], ["architect", "tester", "developer", "reviewer"]
        )
        self.assertEqual(len({n["agent_id"] for n in rows}), 4)
        self.assertEqual(rows[-1]["after"], [1, 2, 3])
        self.assertTrue(all(n["status"] == "completed" for n in rows))
        self.assertEqual(
            [bool(r["body"].get("tools")) for r in fake.requests],
            [False, False, False, True, True, False],
        )
        ends = of(events, "step.end")
        receipts = [
            e for e in ends if isinstance(e.output, dict) and "exit_code" in e.output
        ]
        self.assertEqual(len(receipts), 2)
        self.assertIn("TypeError", receipts[0].output["stderr"])
        self.assertIn("TypeError", str(fake.requests[4]["body"]))
        self.assertNotIn("expected", str(fake.requests[3]["body"]["input"]))
        self.assertNotIn("TypeError", str(fake.requests[-1]["body"]))
        self.assertIn("earlier_submissions", str(fake.requests[-1]["body"]))
        self.assertIn("sum(values)", str(fake.requests[-1]["body"]))
        self.assertIn("total_amount(*_castorice_args)", receipts[-1].input["code"])
        self.assertEqual(receipts[-1].output["stdout"].strip(), "35")
        self.assertEqual(ends[-1].output["calls"], 6)
        self.assertEqual(ends[-1].output["contributors"], 4)
        self.assertTrue(all(r["body"]["max_output_tokens"] > 0 for r in fake.requests))

    async def test_decline_does_not_replan_or_forward_output(self):
        turn, fake = run_code(
            [answer(PAIR), call("a", {"code": BAD}, "run_python")],
            options(concurrency=1),
            True,
        )

        def decline(e):
            if e.type == "approval.required":
                turn.decide(e.approval_id, False)

        events = await collect(turn, decline)
        self.assertEqual(len(fake.requests), 2)
        self.assertEqual(of(events, "step.end")[-1].output["status"], "declined")
        self.assertEqual(events[-1].status, "cancelled")
        self.assertNotIn(
            "reviewer",
            [e.input.get("kind") for e in of(events, "step.start") if e.input],
        )

    async def test_preserve_budget_for_repair(self):
        turn, fake = run_code(
            [
                answer(FULL),
                call("a", {"code": BAD}, "run_python"),
                call("b", {"code": OK}, "run_python"),
                answer(CHECK),
            ],
            options(max_calls=4, concurrency=1),
        )
        events = await collect(turn)
        self.assertEqual(len(fake.requests), 4)
        self.assertEqual(events[-1].status, "completed", events[-5:])
        self.assertEqual(of(events, "step.end")[-1].output["members"], 2)
        turn, fake = run_code(
            [
                answer(FULL),
                call("a", {"code": BAD}, "run_python"),
                call("b", {"code": BAD + "\n# retry"}, "run_python"),
            ],
            options(max_calls=4),
        )
        events = await collect(turn)
        self.assertLessEqual(len(fake.requests), 4)
        self.assertEqual(events[-1].status, "incomplete")
        self.assertEqual(of(events, "error")[0].code, "budget_exceeded")

    async def test_validation_preserves_process_exit(self):
        turn, fake = run_code(
            [
                answer(VERIFY),
                answer(CASES),
                call("a", {"code": OK + "\nprint(8)"}, "run_python"),
                call("b", {"code": OK}, "run_python"),
                answer(CHECK),
            ],
            options(max_calls=5),
        )
        turn.team_work.question = turn._prompt = QUESTION + "只打印示例的总数。"
        events = await collect(turn)
        steps = [
            e
            for e in of(events, "step.end")
            if isinstance(e.output, dict) and "exit_code" in e.output
        ]
        self.assertEqual(len(steps), 2, events[-4:])
        self.assertEqual(steps[0].status, "failed")
        self.assertEqual(steps[0].output["exit_code"], 0)
        self.assertIn("validation_error", str(fake.requests[3]["body"]))
        self.assertEqual(steps[1].output["stdout"].strip(), "35")

    async def test_invalid_assignee_reassigned_not_counted(self):
        turn, fake = run_code(
            [
                answer(VERIFY),
                answer("def demo(): return 2"),
                call("run", {"code": OK}, "run_python"),
                answer("2"),
                answer(CHECK),
            ],
            options(max_members=3, concurrency=1),
        )
        events = await collect(turn)
        self.assertEqual(len(fake.requests), 5)
        self.assertNotIn("def demo", str(fake.requests[2]["body"]))
        self.assertEqual(events[-1].status, "completed")
        self.assertEqual(of(events, "step.end")[-1].output["contributors"], 2)
        turn, fake = run_code(
            [
                answer(PAIR),
                call("run", {"code": OK}, "run_python"),
                answer("2"),
                answer("3"),
            ],
            options(max_calls=4),
        )
        events = await collect(turn)
        self.assertEqual(events[-1].status, "incomplete")
        self.assertEqual(
            [
                r.status
                for r in of(events, "step.end")
                if r.input and r.input.get("kind") == "reviewer"
            ],
            ["failed"],
        )

    def test_static_review_cannot_invent_local_results(self):
        from agent.team_programming import _grounded_review

        for text in ("测试用例输出结果为 7。", "计算结果为38元。", "The output is 53."):
            self.assertEqual(
                _grounded_review("accept", text, "8", "zh-CN")[0], "invalid"
            )
            action, report = _grounded_review(
                "accept", "空输入和重复值都经过检查。" + text, "8", "zh-CN"
            )
            self.assertEqual(action, "accept")
            self.assertNotIn(text, report)
            self.assertIn("不一致", report)
        neutral = "空列表返回0，重复值按规则处理。"
        self.assertEqual(
            _grounded_review("accept", neutral, "8", "zh-CN"), ("accept", neutral)
        )

    def test_no_credit_for_empty_or_contradictory_review(self):
        from agent.team_programming import _decision

        for note in ("1234", "....", "code failed, do not accept this"):
            self.assertEqual(
                _decision('{"action":"accept","note":"' + note + '"}')[0], "invalid"
            )
        self.assertEqual(
            _decision(
                '{"action":"repair","note":"style","counterexample":"prefer different formatting"}'
            )[0],
            "consult",
        )

    async def test_forced_invalid_or_solo_plan_remains_multi(self):
        for raw in ('{"solo":true}', "Oops"):
            turn, fake = run_code(
                [answer(raw), call("a", {"code": OK}, "run_python"), answer(CHECK)],
                options(max_members=2),
            )
            events = await collect(turn)
            self.assertEqual(events[-1].status, "completed")
            self.assertEqual(len(turn.team_work.completed_agents), 2)
            self.assertEqual(len(fake.requests), 3)

    async def test_review_can_initiate_a_second_submission(self):
        repair = '{"action":"repair","note":"Fails for empty arrays","counterexample":"total_amount([]) returns 35"}'
        turn, fake = run_code(
            [
                answer(PAIR),
                call(
                    "first",
                    {"code": "def total_amount(values): return 35\nprint(35)"},
                    "run_python",
                ),
                answer(repair),
                call("second", {"code": OK}, "run_python"),
                answer(CHECK),
            ]
        )
        events = await collect(turn)
        self.assertEqual(events[-1].status, "completed", events[-6:])
        self.assertIn("Fails for empty arrays", str(fake.requests[3]["body"]))
        self.assertEqual(turn.coding.attempts, 2)
        self.assertEqual(len(turn.team_work.completed_agents), 2)
        self.assertEqual(
            len([s for s in of(events, "step.start") if s.tool == "team_revision"]), 2
        )

    async def test_short_recheck_is_validated(self):
        turn, fake = run_code(
            [
                answer(PAIR),
                call("run", {"code": OK}, "run_python"),
                answer("5"),
                answer("accept | input conversion precedes summing"),
            ]
        )
        events = await collect(turn)
        self.assertEqual(events[-1].status, "completed")
        self.assertIn("input conversion precedes", of(events, "text.delta")[-1].text)
        self.assertEqual(len(turn.team_work.completed_agents), 2)

    async def test_conflict_consult_and_no_false_success(self):
        consult = '{"action":"consult","note":"Check the exact signature"}'
        turn, fake = run_code(
            [
                answer(PAIR),
                call("run", {"code": OK}, "run_python"),
                answer(consult),
                answer("The signature matches."),
                answer(CHECK),
            ]
        )
        events = await collect(turn)
        self.assertEqual(events[-1].status, "completed", events[-6:])
        self.assertIn("The signature matches", str(fake.requests[4]["body"]))
        self.assertEqual(len(turn.team_work.completed_agents), 3)
        turn, fake = run_code([answer(PAIR), call("run", {"code": BAD}, "run_python")])
        turn.coding = CodingSession(CodingRequest(**fixtures.options(repairs=0)))
        events = await collect(turn)
        self.assertEqual(events[-1].status, "incomplete")
        self.assertEqual(len(fake.requests), 2)
        self.assertEqual(of(events, "step.end")[-1].output["status"], "incomplete")

    async def test_forced_no_room_never_enters_single_turn(self):
        turn, fake = run_code([])
        turn.team_work.members = 0
        turn.coding = None
        events = await collect(turn)
        self.assertFalse(fake.requests)
        self.assertEqual(events[-1].status, "incomplete")
        self.assertEqual(of(events, "error")[0].code, "budget_exceeded")

    async def test_only_run_never_rewrites_after_review(self):
        review = '{"action":"repair","note":"rewrite","counterexample":"incorrect input handling on []"}'
        turn, fake = run_code(
            [answer(PAIR), call("first", {"code": OK}, "run_python"), answer(review)]
        )
        turn.team_work.question = turn._prompt = "Only run this code: " + OK
        events = await collect(turn)
        self.assertEqual(events[-1].status, "incomplete")
        self.assertEqual(len(fake.requests), 3)
        self.assertEqual(turn.coding.attempts, 1)

    async def test_stop_and_cancel_all_workers(self):
        turn, _ = run_code([answer(FULL)])
        started = asyncio.Event()

        async def block(*args, **kw):
            started.set()
            await asyncio.sleep(10)

        with patch("agent.team_programming._design", block):
            task = asyncio.create_task(collect(turn))
            await asyncio.wait_for(started.wait(), 3)
            turn.cancel()
            events = await asyncio.wait_for(task, 2)
        self.assertEqual(events[-1].status, "cancelled")
        self.assertFalse(turn._steps)

    def test_concurrent_reservations_and_wrong_usage(self):
        turn, _ = run_code([], options(max_tokens=2048))
        session = turn.team_work
        first, second = RequestGate(session, 1400), RequestGate(session, 2000)
        from pydantic_ai.models import ModelRequestContext
        from pydantic_ai.models import ModelRequestParameters

        ctx = ModelRequestContext(
            model=turn._model,
            messages=[],
            model_settings=None,
            model_request_parameters=ModelRequestParameters(),
        )
        self.assertEqual(first.begin(ctx).model_settings["max_tokens"], 1400)
        self.assertEqual(second.begin(ctx).model_settings["max_tokens"], 648)
        self.assertEqual(session.remaining, 0)
        with self.assertRaises(TurnStopped):
            RequestGate(session, 32).begin(ctx)
        self.assertEqual(session.calls, 2)
        first.complete(SimpleNamespace(usage=SimpleNamespace(output_tokens=1000)))
        self.assertEqual(session.remaining, 400)
        with self.assertRaises(TurnStopped):
            second.complete(SimpleNamespace(usage=SimpleNamespace(output_tokens=650)))

    def test_no_executable_test_strings_or_unsafe_fields(self):
        for raw in (
            "null",
            '{"function":"exec","cases":[{"args":[],"expected":0}]}',
            CASES.replace("total_amount", "other"),
        ):
            self.assertIsNone(contract(raw, QUESTION))
        partial = contract(CASES.replace("10", "1e500"), QUESTION)
        self.assertIsNotNone(partial)
        self.assertEqual(len(partial.cases), 1)
        self.assertEqual(partial.cases[0].args, [[]])
        self.assertNotIn("inf", with_tests(partial, {"code": OK})["code"])
        self.assertEqual(with_tests(None, {"code": "print(3)"}), {"code": "print(3)"})
        self.assertEqual(member_count(options("auto"), "你好", False, 8), 0)
        self.assertEqual(
            member_count(options("on", max_members=3), QUESTION, True, 6), 3
        )


class PairedTeam(unittest.TestCase):
    setUp = fixtures.PairedCodingTests.setUp
    server = fixtures.PairedCodingTests.server
    start = fixtures.PairedCodingTests.start
    review = fixtures.PairedCodingTests.review
    discover = fixtures.PairedCodingTests.discover
    pair = fixtures.PairedCodingTests.pair
    body = fixtures.PairedCodingTests.body
    caps = fixtures.PairedCodingTests.caps

    def test_direct_cloud_requires_owner_even_with_chat_grant(self):
        self.route = dict(
            provider="modelbest",
            mode="cloud",
            base_url="https://api.modelbest.cn/v1",
            model="MiniCPM-V-4.7-35B-A3B",
            api_key="synthetic",
            tools_verified=True,
        )
        with self.server() as c:
            _, auth = self.pair("castorice-lab")
            body = dict(self.body(auth, "团队分析示例"), team=options().model_dump())
            seen = []

            def reject(row, url):
                seen.append(row["summary"])
                return dict(approved=False)

            events = fixtures.PairedCodingTests.send(self, auth, body, reject)
            self.assertEqual(len(seen), 1)
            self.assertIn("8192", seen[0])
            self.assertFalse(self.fake.requests)
            self.assertEqual(events[-1]["status"], "cancelled")
            self.assertFalse([e for e in events if e.get("tool") == "subtask"])
            self.assertEqual(
                c.post("/api/v1/host/turns", headers=auth, json=body).status_code, 409
            )

    def test_application_isolation_and_modes(self):
        path = "/api/v1/host/turns"
        with self.server() as c:
            _, auth = self.pair("castorice-lab", "run_python")
            self.assertEqual(self.caps(auth)["dispatch"]["team_work"], 1)
            body = dict(self.body(auth, QUESTION), team=options().model_dump())
            for extra in [
                dict(tools=["run_python"]),
                dict(dispatch="auto"),
                dict(history_rounds=3),
                dict(team=dict(version=1, mode="on", concurrency=3)),
                dict(team=dict(version=1, mode="on", max_members=True)),
                dict(team=dict(version=1, mode="on", max_calls=20)),
            ]:
                self.assertEqual(
                    c.post(path, headers=auth, json=body | extra).status_code, 422
                )
            self.assertEqual(
                c.post("/api/v1/md/turns", headers=auth, json=body).status_code, 403
            )
            for mode in ("off", "auto"):
                self.fake.responses = [answer("hi")]
                body = dict(self.body(auth, "你好"), team=options(mode).model_dump())
                with c.stream("POST", path, headers=auth, json=body) as r:
                    events = list(stream(r))
                self.assertFalse(any(e.get("tool") == "subtask" for e in events))
                self.assertEqual(
                    sum(e.get("tool") == "team_budget" for e in events),
                    int(mode == "auto"),
                )
                self.assertEqual(events[-1]["status"], "completed")
