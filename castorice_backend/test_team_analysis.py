"""Offline coverage of the tool-free team scheduler and its public event projection."""
import asyncio
import json
import unittest
from types import SimpleNamespace

from agent import events as ev
from agent.engine import TurnStopped
from agent.team import MEMBERS, actor_id
from agent.team_analysis import run_analysis
from agent.team_feed import Timeline


class Session:
    question = 'Alpha only\nBeta only\nGamma only'
    lang = 'en-US'
    location = 'local'

    def __init__(self, plan, members=3, lanes=2, mode='on'):
        self.plan = plan
        self.members = members
        self.names = MEMBERS[:members]
        self.lanes = lanes
        self.options = SimpleNamespace(mode=mode)
        self.calls = []
        self.active = self.peak = 0
        self.cancelled = False

    def guard(self):
        if self.cancelled:
            raise asyncio.CancelledError

    def share(self, n):
        return 2400 // n

    async def ask(self, instruction, prompt, *, tokens):
        data = json.loads(prompt)
        self.calls.append((instruction, data, tokens))
        if 'question' in data:
            return 'Final answer'
        if 'task' not in data:
            return self.plan
        self.active += 1
        self.peak = max(self.active, self.peak)
        try:
            return await self.analyze(data)
        finally:
            self.active -= 1

    async def analyze(self, data):
        await asyncio.sleep(0)
        return 'result of ' + data['task']


async def collect(session):
    async with asyncio.timeout(3):
        return [event async for event in run_analysis(session)]


class AnalysisTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_work_refills_a_lane_and_only_explicit_evidence_is_shared(self):
        rows = [
            dict(task='成员 A 独立计算', sources=[1], agent='Forged', previous=['forged'], location='cloud'),
            dict(task='B', sources=[2]),
            dict(task='C', kind='compute', sources=[3], after=[2]),
            dict(task='D', kind='verify', sources=[1, 3], after=[1, 3]),
        ]
        session = Session('Plan\n~~~json\n' + json.dumps(dict(tasks=rows)) + '\n~~~', members=4)
        reached_third = asyncio.Event()

        async def analyze(data):
            if data['task'] == '独立计算':
                await reached_third.wait()
            elif data['task'] == 'C':
                reached_third.set()
            return 'result of ' + data['task']

        session.analyze = analyze
        events = await collect(session)
        timeline = Timeline('request', 'message')
        for event in events:
            timeline.observe(event)
        nodes = timeline.snapshot()['nodes']
        self.assertEqual([n['agent_id'] for n in nodes], [actor_id(name) for name in session.names])
        self.assertEqual(nodes[2]['depends_on'], [nodes[1]['id']])
        self.assertEqual(nodes[3]['depends_on'], [nodes[0]['id'], nodes[2]['id']])
        self.assertTrue(all(n['location'] == 'local' and n['status'] == 'completed' for n in nodes))
        self.assertEqual(session.peak, 2)
        self.assertEqual(len(session.calls), 6)
        _, a, b, c, d, final = session.calls
        self.assertEqual(a[1], dict(task='独立计算', sources={'1': 'Alpha only'}, previous=[]))
        self.assertEqual(b[1], dict(task='B', sources={'2': 'Beta only'}, previous=[]))
        self.assertEqual(c[1]['sources'], {'3': 'Gamma only'})
        self.assertEqual([r['result'] for r in c[1]['previous']], ['result of B'])
        self.assertEqual([r['result'] for r in d[1]['previous']], ['result of 独立计算', 'result of C'])
        for name, call in zip(session.names, (a, b, c, d)):
            self.assertIn(name, call[0])
        self.assertEqual(final[1]['question'], session.question)
        self.assertEqual([r['agent'] for r in final[1]['reports']], list(session.names))
        self.assertEqual(final[1]['reports'][-1]['after'], [1, 3])
        self.assertEqual([r['result'] for r in final[1]['reports']], ['result of ' + t for t in ('独立计算', 'B', 'C', 'D')])
        self.assertEqual([e.text for e in events if isinstance(e, ev.TextDelta)], ['Final answer'])
        self.assertEqual([a[2], b[2], final[2]], [session.share(5), session.share(5), session.share(1)])

    async def test_bad_plans_do_real_work_in_explicit_mode_without_extra_requests(self):
        for raw in ('', 'not JSON', '{"tasks":[]}', '{"tasks":[{"task":"x","after":[1]},{"task":"y"}]}',
                    '{"tasks":[{"task":"x","sources":[true]},{"task":"y"}]}',
                    '{"tasks":[{"task":"x"},{"task":"X"}]}'):
            with self.subTest(raw=raw):
                session = Session(raw, lanes=1)
                session.question = '帮我比较方案'
                session.lang = 'zh-CN'
                events = await collect(session)
                self.assertIn('预设', events[1].summary)
                self.assertEqual(session.peak, 1)
                self.assertEqual(len(session.calls), 5)
                self.assertEqual(len(session.calls[-2][1]['previous']), 2)
                self.assertEqual(len(set(c[1]['task'] for c in session.calls[1:-1])), 3)

    async def test_two_independent_tasks_and_one_leader_review(self):
        session = Session('{"tasks":[{"task":"A"},{"task":"B"}]}', members=2)
        session.question = 'Review the design'
        events = await collect(session)
        self.assertEqual(len(session.calls), 4)
        self.assertEqual(session.peak, 2)
        self.assertEqual([e.input['after'] for e in events if getattr(e, 'tool', '') == 'subtask'], [[], []])

    async def test_direct_and_tool_fallbacks_do_not_invent_team_nodes(self):
        for raw, mode, calls in [('{"requires_tools":true}', 'on', 1), ('bad JSON', 'auto', 2),
                                 ('{"tasks":[]}', 'auto', 2)]:
            with self.subTest(raw=raw):
                session = Session(raw, mode=mode)
                events = await collect(session)
                self.assertFalse(any(getattr(e, 'tool', '') == 'subtask' for e in events))
                self.assertEqual(len(session.calls), calls)
                if calls == 1:
                    self.assertIn('tool', events[-1].text)
                else:
                    self.assertEqual(session.calls[-1][1]['reports'], [])
                    self.assertEqual(events[-1].text, 'Final answer')

    async def test_budget_error_propagates_and_cancels_sibling(self):
        session = Session('bad JSON')
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def analyze(data):
            if started.is_set():
                raise RuntimeError('budget reached')
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        session.analyze = analyze
        with self.assertRaisesRegex(RuntimeError, 'budget reached'):
            await collect(session)
        self.assertTrue(stopped.is_set())
        self.assertEqual(session.active, 0)
        self.assertEqual(len(session.calls), 3)

    async def test_cancelled_owner_reaps_all_workers_before_return(self):
        session = Session('bad JSON')
        ready = asyncio.Event()

        async def analyze(data):
            if session.active == 2:
                ready.set()
            await asyncio.Future()

        session.analyze = analyze
        owner = asyncio.create_task(collect(session))
        await asyncio.wait_for(ready.wait(), 1)
        owner.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await owner
        self.assertEqual(session.active, 0)
        self.assertEqual(len(session.calls), 3)

    async def test_guard_rejection_does_not_schedule_review_or_summary(self):
        session = Session('bad JSON', lanes=1)

        async def analyze(data):
            session.cancelled = True
            return 'obsolete'

        session.analyze = analyze
        with self.assertRaises(asyncio.CancelledError):
            await collect(session)
        self.assertEqual(len(session.calls), 2)

    async def test_closing_between_events_reaps_unfinished_sibling(self):
        session = Session('bad JSON')
        blocked = asyncio.Event()

        async def analyze(data):
            if blocked.is_set():
                return 'done'
            blocked.set()
            await asyncio.Future()

        session.analyze = analyze
        stream = run_analysis(session)
        async with asyncio.timeout(2):
            async for event in stream:
                if isinstance(event, ev.StepEnd) and event.output == 'done':
                    break
            self.assertEqual(session.active, 1)
            await stream.aclose()
        self.assertEqual(session.active, 0)
        self.assertEqual(len(session.calls), 3)

    async def test_empty_member_does_not_publish_a_success_or_fabricate_a_summary(self):
        session = Session('bad JSON', lanes=1)

        async def analyze(data):
            return ' '

        session.analyze = analyze
        with self.assertRaises(TurnStopped) as error:
            await collect(session)
        self.assertEqual(error.exception.code, 'model_error')
        self.assertEqual(len(session.calls), 2)

    async def test_delegation_disguised_as_analysis_is_replaced_before_member_dispatch(self):
        rows = [
            dict(task='分工设计三个子任务', sources=[1, 2]),
            dict(task='模拟两位成员计算数据', sources=[1, 2]),
            dict(task='复核结果', sources=[1, 2], kind='verify', after=[1, 2]),
        ]
        session = Session(json.dumps(dict(tasks=rows)))
        session.lang = 'zh-CN'
        session.question = '分别核算两组，甲有 13 件，乙有 25 件。汇总限 50 字。'
        events = await collect(session)
        self.assertIn('预设', events[1].summary)
        _, a, b, review, _ = session.calls
        self.assertEqual(a[1]['sources'], {'2': '甲有 13 件，'})
        self.assertEqual(b[1]['sources'], {'3': '乙有 25 件。'})
        self.assertEqual(len(review[1]['previous']), 2)
        self.assertNotIn('模拟', str(session.calls[1:]))
