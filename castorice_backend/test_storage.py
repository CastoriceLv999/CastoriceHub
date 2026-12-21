"""Offline tests for SQLite storage (storage/): migrations and recorded agent turns."""
import asyncio
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from agent import events as ev
from agent.engine import ModelPrice, Turn, TurnLimits
from agent.tools import default_registry
from storage import MIGRATIONS, AgentLog, Database
from storage.agent_log import MAX_JSON
from test_agent_engine import answer, call, collect, order_tool, reply
from test_dashscope_responses import FakeDashScope, builtin_events, text_events


class MigrationTests(unittest.TestCase):
    def test_new_database_reopens_and_refuses_newer_schemas(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'data' / 'castorice.db'
            database = Database(path)
            self.assertEqual(database.version, len(MIGRATIONS))
            AgentLog(database).start_turn(conversation_id='conv_1', message_id='msg_1', prompt='Hi')
            database.close()

            database = Database(path)  # Migrations already applied: nothing runs twice.
            self.assertEqual(len(AgentLog(database).conversations()), 1)
            self.assertEqual(database.query('PRAGMA journal_mode')[0][0], 'wal')
            database.close()

            connection = sqlite3.connect(path)
            connection.execute(f'PRAGMA user_version = {len(MIGRATIONS) + 1}')
            connection.close()
            with self.assertRaises(RuntimeError):
                Database(path)


class CostRecordTests(unittest.TestCase):
    def setUp(self):
        database = Database(':memory:')
        self.addCleanup(database.close)
        self.now = 1000.0
        self.log = AgentLog(database, clock=lambda: self.now)

    def test_the_daily_total_counts_turns_and_other_costs(self):
        record = self.log.start_turn(conversation_id='conv_1', message_id='msg_1', prompt='Hi')
        record.record(ev.Usage(cost=1.5, currency='CNY'))
        record.record(ev.MessageEnd(message_id='msg_1', status='completed'))
        self.log.record_cost('chat', Decimal('0.033'), model='qwen4-35b-a3b')
        self.log.record_cost('embedding', Decimal('0.001'), model='text-embedding-v3')
        self.log.record_cost('video', Decimal('21.6'), model='wan3.0-video-prime', reference='task-1')
        self.log.record_cost('chat', Decimal('1'), currency='USD')
        self.assertEqual(self.log.spent_since(0), Decimal('23.134'))
        self.assertEqual(self.log.spent_since(1001), Decimal(0))  # Only what was spent since then.
        self.assertEqual(self.log.spent_since(0, currency='USD'), Decimal(1))

        # A video's estimate is settled with what it cost; an unknown reference changes nothing.
        self.assertTrue(self.log.settle_cost('task-1', Decimal('3.6')))
        self.assertFalse(self.log.settle_cost('task-2', Decimal(0)))
        self.assertEqual(self.log.spent_since(0), Decimal('5.134'))

    def test_deleting_a_conversation_keeps_its_costs(self):
        for number, cost in ((1, 2.0), (2, None)):
            record = self.log.start_turn(conversation_id='conv_1', message_id=f'msg_{number}', prompt='Hi')
            record.record(ev.Usage(cost=cost, currency='CNY' if cost else None))
            record.record(ev.MessageEnd(message_id=f'msg_{number}', status='completed'))
        self.now = 2000.0
        self.assertTrue(self.log.delete_conversation('conv_1'))
        self.assertEqual(self.log.conversations(), [])
        self.assertEqual(self.log.spent_since(1000), Decimal(2))
        self.assertEqual([tuple(row) for row in self.log.database.query('SELECT kind, amount, created_at FROM costs')],
                         [('agent', 2.0, 1000.0)])


class RecordedTurnTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        database = Database(':memory:')
        self.addCleanup(database.close)
        self.log = AgentLog(database)

    async def run_recorded(self, turn, on_event=None, stop_after=None):
        record = self.log.start_turn(conversation_id='conv_1', message_id=turn.message_id, prompt='Weather in Beijing?',
                                     files=['img1'], model='qwen4-35b-a3b')
        events, stream = [], turn.events()
        try:
            async for event in stream:
                record.record(event)
                events.append(event)
                if on_event:
                    on_event(event)
                if stop_after and event.type == stop_after:
                    break  # As when the window closes mid-turn.
        finally:
            record.close()
            turn.cancel()
            await stream.aclose()
        return events, self.log.conversation('conv_1')['messages']

    async def test_steps_citations_text_and_usage(self):
        started = {'id': 'ws_1', 'type': 'web_search_call', 'status': 'in_progress',
                   'action': {'type': 'search', 'queries': ['beijing weather']}}
        finished = {**started, 'status': 'completed',
                    'action': {**started['action'], 'sources': [{'type': 'url', 'url': 'https://a.example/x'}]}}
        fake = FakeDashScope(reply({'type': 'response.reasoning_text.delta', 'item_id': 'rs_1', 'delta': 'Searching.'},
                                   *builtin_events(started, finished), *text_events('msg_1', 'Cloudy, ', '12 °C.'),
                                   tool_usage={'web_search': {'num_requests': 1}}))
        price = ModelPrice(Decimal('1000'), Decimal('1000'), tool_request={'web_search': Decimal('0.004')})
        turn = Turn(fake.model(), 'Weather in Beijing?', tools=default_registry().select(['web_search']), price=price)
        events, (user, assistant) = await self.run_recorded(turn)

        self.assertEqual((user['role'], user['content'], user['files']), ('user', 'Weather in Beijing?', ['img1']))
        self.assertEqual((assistant['content'], assistant['reasoning'], assistant['status']), ('Cloudy, 12 °C.', 'Searching.', 'completed'))
        self.assertEqual((assistant['input_tokens'], assistant['output_tokens'], assistant['requests']), (12, 5, 1))
        self.assertEqual((assistant['cost'], assistant['currency'], assistant['tool_requests']), (0.021, 'CNY', {'web_search': 1}))
        self.assertIsNotNone(assistant['finished_at'])
        step = assistant['steps'][0]
        self.assertEqual((step['id'], step['tool'], step['label'], step['status']), ('ws_1', 'web_search', '正在联网搜索', 'completed'))
        self.assertEqual((step['summary'], step['citations'], step['progress']), ('找到 1 个来源', ['c1'], 1.0))
        self.assertEqual(step['input']['action']['queries'], ['beijing weather'])
        self.assertEqual(assistant['citations'][0]['url'], 'https://a.example/x')
        self.assertEqual(self.log.spent_since(0), Decimal('0.021'))
        self.assertEqual(self.log.spent_since(0, currency='USD'), Decimal(0))

    async def test_approvals_are_recorded(self):
        async def lookup(context, args):
            return 'shipped'
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), call('call_2', {'order_id': 'A-8'}), answer('One shipped.'))
        turn = Turn(fake.model(), 'Two orders', tools=[order_tool(lookup, approval='always')])
        answers = iter([True, False])

        def decide(event):
            if event.type == 'approval.required':
                approved = next(answers)
                self.log.approval_decided(turn.message_id, event.approval_id, approved)
                turn.decide(event.approval_id, approved)
        events, (_, assistant) = await asyncio.wait_for(self.run_recorded(turn, decide), 5)
        self.assertEqual([(item['step_id'], item['decision']) for item in assistant['approvals']],
                         [('call_1', 'approved'), ('call_2', 'declined')])
        self.assertEqual([step['status'] for step in assistant['steps']], ['completed', 'declined'])

    async def test_unanswered_approval_expires(self):
        async def lookup(context, args):
            return 'shipped'
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('Not looked up.'))
        turn = Turn(fake.model(), 'Where?', tools=[order_tool(lookup, approval='always')], limits=TurnLimits(approval_timeout=0.05))
        _, (_, assistant) = await self.run_recorded(turn)
        self.assertEqual(assistant['approvals'][0]['decision'], 'expired')

    async def test_a_stream_that_stops_early_is_stored_as_cancelled(self):
        async def lookup(context, args):
            await asyncio.Event().wait()
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('unused'))
        turn = Turn(fake.model(), 'Where?', tools=[order_tool(lookup)])
        _, (_, assistant) = await asyncio.wait_for(self.run_recorded(turn, stop_after='step.start'), 5)
        self.assertEqual(assistant['status'], 'cancelled')
        self.assertEqual(assistant['steps'][0]['status'], 'cancelled')

    def test_large_step_output_is_shortened_and_deleting_removes_everything(self):
        record = self.log.start_turn(conversation_id='conv_1', message_id='msg_1', prompt='x' * 200)
        record.record(ev.StepStart(step_id='s1', tool='run_code', label='Running code'))
        record.record(ev.Artifact(artifact_id='a1', kind='image', uri='/uploads/image_1.png'))
        record.record(ev.StepEnd(step_id='s1', status='completed', summary='Done', artifacts=['a1'], output='y' * (MAX_JSON + 10)))
        record.record(ev.MessageEnd(message_id='msg_1', status='completed'))
        self.log.save_task('task-1', 'video', 'RUNNING', message_id='msg_1', step_id='s2')
        conversation = self.log.conversation('conv_1')
        self.assertEqual(len(conversation['title']), 60)
        message = conversation['messages'][1]
        self.assertEqual(message['steps'][0]['output']['truncated'], True)
        self.assertEqual(message['artifacts'][0]['uri'], '/uploads/image_1.png')
        self.assertEqual(self.log.task('task-1')['message_id'], 'msg_1')

        self.assertTrue(self.log.delete_conversation('conv_1'))
        self.assertFalse(self.log.delete_conversation('conv_1'))
        for table in ('messages', 'steps', 'artifacts'):
            self.assertEqual(self.log.database.query(f'SELECT COUNT(*) FROM {table}')[0][0], 0)
        self.assertIsNone(self.log.task('task-1')['message_id'])  # The task record stays.


if __name__ == '__main__':
    unittest.main()
