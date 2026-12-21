"""Offline checks for the shared team pool, independent workers and native API."""
import asyncio
import json
import unittest
from contextlib import AsyncExitStack
from decimal import Decimal

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent import events as ev
from agent.api import agent_router
from agent.engine import ModelPrice, Turn, TurnLimits
from agent.local_code import sandbox_tool
from agent.team import MEMBERS, Roster, requested, split_tasks
from agent.tools import ToolRegistry
from test_agent_engine import answer, collect, of, parse_sse
from test_dashscope_responses import FakeDashScope


class PoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_release_does_not_reset_draws(self):
        roster = Roster()
        for _ in range(20):
            names = []
            for _ in range(6):
                async with roster.assign() as name:
                    names.append(name)
            self.assertCountEqual(names, MEMBERS)

    async def test_seventh_waits_for_a_free_role_and_cancelled_waiter_does_not_leak(self):
        roster = Roster()
        async with AsyncExitStack() as stack:
            held = [await stack.enter_async_context(roster.assign()) for _ in range(5)]
            async with roster.assign() as last:
                self.assertCountEqual([*held, last], MEMBERS)
                first = asyncio.create_task(stack.enter_async_context(roster.assign()))
                second = asyncio.create_task(stack.enter_async_context(roster.assign()))
                await asyncio.sleep(0)
                self.assertFalse(first.done())
                self.assertFalse(second.done())
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
            self.assertEqual(await asyncio.wait_for(second, 1), last)
        # The five other roles had priority in the new pool but were busy. They are now eligible.
        for _ in range(5):
            async with roster.assign() as name:
                held.remove(name)
        self.assertFalse(held)

    async def test_six_workers_have_distinct_cards_and_bounded_model_access(self):
        for local, expected in ((True, 2), (False, 1)):
            active = set()
            peak = 0

            class Worker:
                def __init__(self, name, task):
                    self.name, self.task = name, task

                async def events(self):
                    nonlocal peak
                    active.add(self.name)
                    peak = max(peak, len(active))
                    await asyncio.sleep(0)
                    active.remove(self.name)
                    if self.task == 'bad':
                        raise RuntimeError('private trace')
                    yield ev.TextDelta(text=self.task)
                    yield ev.MessageEnd(message_id='msg_test', status='completed')

            tasks = ['a', 'bad', 'c', 'd', 'e', 'f']
            events = [event async for event in Roster().run(tasks, Worker, 'en-US', local=local)]
            self.assertEqual(peak, expected)
            starts, ends = of(events, 'step.start'), of(events, 'step.end')
            self.assertCountEqual([step.input['agent'] for step in starts], MEMBERS)
            self.assertCountEqual([step.step_id for step in starts], [step.step_id for step in ends])
            self.assertCountEqual([step.output for step in ends], ['a', '', 'c', 'd', 'e', 'f'])
            self.assertEqual([step.summary for step in ends if step.status == 'failed'], ['Subtask failed'])

    async def test_cancel_while_all_roles_are_busy(self):
        roster = Roster()
        fake = FakeDashScope()
        turn = Turn(fake.model(), 'waiting', team=(roster, ['waiting'], True))
        async with AsyncExitStack() as stack:
            for _ in MEMBERS:
                await stack.enter_async_context(roster.assign())
            started = asyncio.Event()
            pending = asyncio.create_task(collect(turn, lambda event: started.set()))
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.sleep(0)
            turn.cancel()
            events = await asyncio.wait_for(pending, 1)
            self.assertEqual(events[-1].status, 'cancelled')
            self.assertFalse(of(events, 'step.start'))
            self.assertFalse(fake.requests)

    async def test_shared_budget_stops_remaining_cloud_calls_and_summary(self):
        fake = FakeDashScope(answer('first result'), answer('unused'))
        turn = Turn(fake.model(), 'cost', team=(Roster(), ['first', 'second'], False),
                    price=ModelPrice(input=Decimal('1000'), output=Decimal('1000')),
                    limits=TurnLimits(turn_cost_cap=Decimal('0.01')))
        events = await collect(turn)
        self.assertEqual(len(fake.requests), 1)
        self.assertEqual(of(events, 'error')[0].code, 'budget_exceeded')
        self.assertEqual(events[-1].status, 'incomplete')
        self.assertEqual([step.status for step in of(events, 'step.end')], ['completed', 'failed'])

    async def test_stop_closes_open_cards_and_returns_roles(self):
        roster = Roster()
        turn = Turn(FakeDashScope(*[answer('report') for _ in MEMBERS]).model(), 'team',
                    team=(roster, list(MEMBERS), True))
        events = await collect(turn, lambda event: turn.cancel() if event.type == 'step.start' else None)
        self.assertEqual(events[-1].status, 'cancelled')
        self.assertEqual([event.status for event in of(events, 'step.end')], ['cancelled'])
        async with asyncio.timeout(1), AsyncExitStack() as stack:
            names = [await stack.enter_async_context(roster.assign()) for _ in MEMBERS]
            self.assertCountEqual(names, MEMBERS)


class TeamApiTests(unittest.TestCase):
    def client(self, fake):
        app = FastAPI()
        app.include_router(agent_router(lambda _: {'api_key': 'offline-test-key', 'model': 'qwen4-35b-a3b'},
                                        {}, registry=ToolRegistry([sandbox_tool()]),
                                        model_factory=lambda _: fake.model()))
        return TestClient(app)

    def test_team_calls_and_tool_free_summary(self):
        fake = FakeDashScope(answer('first result', 'resp_1'), answer('second result', 'resp_2'), answer('summary'))
        with self.client(fake) as client:
            roster = client.get('/api/v1/agent/protocol').json()['team']
            self.assertEqual(roster, {'leader': 'Castorice', 'members': list(MEMBERS), 'limit': 6})
            response = client.post('/api/v1/agent', json={'team': True, 'tools': ['run_python'], 'messages': [
                {'role': 'user', 'content': 'private history'}, {'role': 'assistant', 'content': 'private reply'},
                {'role': 'user', 'content': 'alpha\n\nbeta'}]})
            self.assertEqual(response.status_code, 200)
            events = parse_sse(response.text)
        self.assertEqual(events[-1].status, 'completed')
        self.assertEqual(of(events, 'usage')[0].requests, 3)
        self.assertEqual([e.text for e in of(events, 'text.delta')], ['summary'])
        steps = of(events, 'step.start')
        self.assertEqual(len({e.input['agent'] for e in steps}), 2)
        self.assertEqual([e.input['task'] for e in steps], ['alpha', 'beta'])
        first, second, final = [item['body'] for item in fake.requests]
        for child in first, second:
            self.assertNotIn('private', json.dumps(child['input']))
            self.assertEqual([tool['name'] for tool in child['tools']], ['run_python'])
        self.assertNotIn('beta', json.dumps(first['input']))
        self.assertNotIn('alpha', json.dumps(second['input']))
        self.assertNotIn('tools', final)
        for term in 'private history', 'first result', 'second result':
            self.assertIn(term, json.dumps(final['input']))

    def test_explicit_prefix_and_request_limits(self):
        self.assertFalse(requested('团队协作是什么？'))
        self.assertFalse(requested('子Agent如何使用？'))
        self.assertTrue(requested('团队协作：任务一\n任务二'))
        self.assertEqual(split_tasks('团队协作：任务一\n任务二', False), ['任务一', '任务二'])
        fake = FakeDashScope()
        with self.client(fake) as client:
            for payload in ({'team': True, 'tools': ['run_host_code']}, {'team': True}, {}):
                prompt = '团队协作：' + '\n'.join('task' for _ in range(7))
                response = client.post('/api/v1/agent', json={
                    **payload, 'messages': [{'role': 'user', 'content': prompt}]})
                self.assertEqual(response.status_code, 400)
        self.assertFalse(fake.requests)
