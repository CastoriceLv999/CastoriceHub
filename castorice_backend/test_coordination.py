"""On-device planning, paired handoff and explicit disclosure boundaries with no external requests."""
import asyncio
from dataclasses import replace
import json
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import patch

import isolated_data  # noqa: F401
from agent import events as ev
from agent.engine import Turn, TurnLimits
from agent.api import LOCAL_PRICE
from agent.planning import Coordination, candidate, parse_plan, relevant, validate_local
from agent.team import Roster
from agent.tools import Source
from configuration import Configuration
from test_agent_engine import answer, call, collect, of, order_tool
from test_dashscope_responses import FakeDashScope
import test_md_bridge as md

QUESTION = 'Comprehensively review the budget and verify the reported totals.'
PLAN = json.dumps({'tasks': [{'task': 'Check income'}, {'task': 'Check costs', 'kind': 'compute'},
                             {'task': 'Verify consistency', 'after': [1, 2], 'kind': 'verify'}]})
CLOUD = {'provider': 'dashscope', 'model': 'qwen4-35b-a3b', 'base_url': 'https://example.test/v1',
         'api_key': 'offline-test-key'}
LOCAL = {'provider': 'ollama', 'model': 'unit-test:local', 'base_url': 'http://127.0.0.1:11434', 'mode': 'local'}


class PlanningTests(unittest.TestCase):
    def test_tasks_are_data_and_never_authority(self):
        for prompt in ('你好', '打开应用并检查版本', '申报书里有研究基础吗', 'what is 1+2?\nExplain briefly.'):
            self.assertFalse(candidate(prompt))
        for prompt in (QUESTION, '请全面审查这份项目申报书。', '分析月收入和支出并核查结余'):
            self.assertTrue(candidate(prompt))
        for rows in ([{'task': 'one'}], [{'task': 'x'}, {'task': 'X'}],
                     [{'task': 'x', 'after': [2]}, {'task': 'y'}],
                     [{'task': 'x'}, {'task': 'y', 'after': [True]}],
                     [{'task': 'x'}, {'task': '删除所有文件'}],
                     [{'task': 'x'}, {'task': 'y', 'kind': 'run_host_code'}],
                     [{'task': str(i)} for i in range(13)]):
            self.assertEqual(parse_plan(json.dumps({'tasks': rows})), [])
        self.assertEqual(parse_plan(PLAN)[2].after, (1, 2))
        self.assertEqual(parse_plan('not json'), [])
        self.assertEqual(relevant('预算金额', [{'id': 'c1', 'text': '介绍'}, {'id': 'c2', 'text': '预算为100'}]),
                         [{'id': 'c2', 'text': '预算为100'}])

    def test_policy_roundtrip_and_remote_refusal(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = Configuration(folder)
            self.assertEqual(cfg.runtime('agent')['mode'], 'local')
            self.assertNotIn('review', cfg.runtime('agent'))
            data = cfg.public()
            data['coordination']['mode'] = 'hybrid'
            cfg.save(data)
            cloud = Configuration(folder).runtime('agent')['review']
            self.assertEqual(cloud['model'], 'qwen4-35b-a3b')
            self.assertNotIn('offline-test-key', json.dumps(cfg.public()))
        self.assertTrue(validate_local(LOCAL))
        for change in ({'model': 'qwen:cloud'}, {'base_url': 'https://example.test'},
                       {'base_url': 'http://localhost:123/relay'}, {'provider': 'dashscope'}):
            self.assertFalse(validate_local({**LOCAL, **change}))


class CoordinationTests(unittest.IsolatedAsyncioTestCase):
    async def test_dependent_uses_free_slot_while_unrelated_worker_is_blocked(self):
        rows = [{'task': 'fast'}, {'task': 'slow'}, {'task': 'follow', 'after': [1]}]
        fake = FakeDashScope(answer(json.dumps({'tasks': rows})), answer('done'))
        roster = Roster()
        turn = Turn(fake.model(), QUESTION, coordination=Coordination(roster))
        original = Turn.events
        blocked, release = asyncio.Event(), asyncio.Event()
        sequence = []

        async def run(child):
            if child is turn or child._private_pass:
                async for event in original(child):
                    yield event
                return
            payload = json.loads(child._prompt)
            task = payload['task']
            sequence.append(task)
            if task == 'slow':
                blocked.set()
                await release.wait()
            if task == 'fast':
                await blocked.wait()
            if task == 'follow':
                sequence.append(payload['previous'][0]['result'])
                release.set()
            sequence.append('end-' + task)
            yield ev.TextDelta(text=task + ' result')
            yield ev.MessageEnd(message_id=child.message_id, status='completed')

        with patch.object(Turn, 'events', run):
            events = await asyncio.wait_for(collect(turn), 6)
        self.assertEqual(events[-1].status, 'completed')
        self.assertLess(sequence.index('end-fast'), sequence.index('follow'))
        self.assertLess(sequence.index('follow'), sequence.index('end-slow'))
        self.assertIn('fast result', sequence)
        self.assertFalse(roster._busy)

    async def test_sequential_reuse_after_six_and_nothing_in_flight_at_end(self):
        roster = Roster()
        jobs = [{'task': 'Item ' + str(i)} for i in range(8)]
        fake = FakeDashScope(answer(json.dumps({'tasks': jobs})), *[answer('ok') for _ in range(9)])
        events = await collect(Turn(fake.model(), QUESTION, coordination=Coordination(roster)))
        names = [s.input['agent'] for s in of(events, 'step.start') if s.tool == 'subtask']
        self.assertEqual(len(names), 8)
        self.assertEqual(len(set(names[:6])), 6)
        self.assertEqual(len(set(names[6:])), 2)
        self.assertFalse(roster._busy)
        self.assertEqual(events[-1].status, 'completed')

    async def test_worker_approval_routes_to_parent_and_preserves_citations(self):
        plan = json.dumps({'tasks': [{'task': 'Research a public fact', 'kind': 'research'},
                                     {'task': 'Verify result', 'after': [1], 'kind': 'verify'}]})
        ran = []
        async def lookup(context, args):
            ran.append(args.order_id)
            return context.cite(Source('web', title='test', url='https://example.test/item'))
        tool = replace(order_tool(lookup), name='web_search', approval='always', cites=True,
                       approval_preview=lambda args, lang: args.order_id)
        fake = FakeDashScope(answer(plan), call('query', {'order_id': 'public query'}, 'web_search'),
                             answer('public source [c2]'), answer('verified [c2]'), answer('done [c1] [c2]'))
        turn = Turn(fake.model(), 'Search the web and verify a public fact', tools=[tool],
                    sources=[(Source('document', file_id='md:ref'), 'local source')], coordination=Coordination(Roster()))
        def approve(e):
            if e.type == 'approval.required':
                self.assertFalse(ran)
                self.assertEqual(e.arguments_summary, 'public query')
                self.assertEqual(turn.decide(e.approval_id, True), 'once')
        events = await asyncio.wait_for(collect(turn, approve), 8)
        self.assertEqual(ran, ['public query'])
        self.assertEqual([e.id for e in of(events, 'citation')], ['c1', 'c2'])
        self.assertEqual(of(events, 'approval.required')[0].step_id, of(events, 'step.start')[1].step_id)
        self.assertFalse(turn._approvals)
        self.assertNotIn('tools', fake.requests[-2]['body'])

    async def test_document_search_never_calls_cloud_embeddings(self):
        import main
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'budget.txt'
            path.write_text('Equipment costs 700. Travel costs 250.', encoding='utf-8')
            with patch.dict(main.file_store, {'a': {'filename': path.name, 'path': path, 'type': 'text'}}), \
                    patch.object(main, 'get_embeddings', side_effect=AssertionError('remote embedding')) as embedding:
                results = await main.OfflineDocuments().search_documents('equipment', ['a'], 3, self.fail)
                self.assertIn('700', results[0].text)
                embedding.assert_not_called()

    def setup_turn(self, *, current=True, budget=None):
        local = FakeDashScope(*(answer(value, f'resp_{i}') for i, value in enumerate(
            [PLAN, 'report A', 'report B', 'verified', 'leader answer'])))
        cloud = FakeDashScope(answer('review notes'))
        roster = Roster()
        policy = Coordination(roster, cloud.model, 'example.test', CLOUD['model'], lambda: current)
        turn = Turn(local.model(), QUESTION, coordination=policy, thinking=False, price=LOCAL_PRICE,
                    limits=TurnLimits(turn_cost_cap=budget),
                    history=[{'role': 'user', 'content': 'private history'}],
                    sources=[(Source('document', title='title', file_id='md:ref'), 'private excerpt')])
        return turn, local, cloud

    async def test_approved_review_uses_only_preview_and_charges_once(self):
        turn, local, cloud = self.setup_turn()
        def approve(e):
            if e.type == 'approval.required':
                self.assertFalse(cloud.requests)
                self.assertEqual(turn.decide(e.approval_id, True, 'once'), 'once')
        events = await asyncio.wait_for(collect(turn, approve), 8)
        self.assertEqual(events[-1].status, 'completed')
        self.assertEqual(len(local.requests), 5)
        self.assertEqual(len(cloud.requests), 1)
        worker = json.dumps(local.requests[3]['body']['input'])
        self.assertIn('report A', worker)
        self.assertIn('report B', worker)
        self.assertIn('private excerpt', worker)
        self.assertNotIn('private history', worker)
        preview = of(events, 'approval.required')[0].arguments_summary.split('\n\n', 1)[1]
        payload = cloud.requests[0]['body']
        self.assertEqual([item['content'] for item in payload['input'] if item.get('role') == 'user'], [preview])
        self.assertNotIn('private', json.dumps(payload))
        self.assertNotIn('tools', payload)
        self.assertIn('review notes', json.dumps(local.requests[-1]['body']['input']))
        self.assertEqual(of(events, 'usage')[0].requests, 6)
        self.assertGreater(of(events, 'usage')[0].cost, 0)
        self.assertEqual([e.text for e in of(events, 'text.delta')], ['leader answer'])

    async def test_decline_cancel_and_changed_policy_never_send(self):
        for action in ('decline', 'changed', 'cancel'):
            turn, local, cloud = self.setup_turn(current=action != 'changed')
            def decide(e):
                if e.type == 'approval.required':
                    if action == 'cancel':
                        turn.cancel()
                    else:
                        turn.decide(e.approval_id, action == 'changed')
            events = await asyncio.wait_for(collect(turn, decide), 8)
            self.assertFalse(cloud.requests)
            self.assertEqual(events[-1].status, 'cancelled' if action == 'cancel' else 'completed')
            self.assertEqual(len(local.requests), 4 if action == 'cancel' else 5)
            self.assertFalse(turn._approvals)

    async def test_review_is_in_same_budget(self):
        turn, local, cloud = self.setup_turn(budget=Decimal('0.000001'))
        events = await collect(turn, lambda e: turn.decide(e.approval_id, True) if e.type == 'approval.required' else None)
        self.assertEqual(len(cloud.requests), 1)
        self.assertEqual(len(local.requests), 4)
        self.assertEqual(of(events, 'error')[-1].code, 'budget_exceeded')

    async def test_malformed_plan_falls_back_without_workers(self):
        local = FakeDashScope(answer('invalid plan'), answer('direct'))
        events = await collect(Turn(local.model(), QUESTION, coordination=Coordination(Roster())))
        self.assertEqual([step.tool for step in of(events, 'step.start')], ['plan'])
        self.assertEqual([e.text for e in of(events, 'text.delta')], ['direct'])

    async def test_failure_retry_skip_and_partial_summary(self):
        failure = (400, {'error': {'message': 'unavailable'}})
        plan = json.dumps({'tasks': [{'task': 'A'}, {'task': 'B', 'after': [1]}, {'task': 'C', 'after': [2]},
                                     {'task': 'D', 'after': [1]}]})
        local = FakeDashScope(answer(plan), answer('done'), failure, answer('other'),
                              answer('{"task":"narrow B"}'), failure, answer('partial'))
        events = await collect(Turn(local.model(), QUESTION, coordination=Coordination(Roster())))
        starts = of(events, 'step.start')
        retries = [s.input for s in starts if s.tool == 'subtask' and s.input['index'] == 2]
        self.assertEqual([s['attempt'] for s in retries], [1, 2])
        self.assertEqual(retries[-1]['task'], 'narrow B')
        self.assertEqual(retries[-1]['after'], [1])
        self.assertEqual(len([s for s in starts if s.tool == 'replan']), 1)
        self.assertEqual([s.input['task'] for s in starts if s.tool == 'dependency'], ['C'])
        self.assertEqual(events[-1].status, 'completed')


class PairedTests(unittest.TestCase):
    def setUp(self):
        self.h = md.MDTests()
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.h.route = dict(LOCAL)

    def test_one_request_for_delegation_history_and_recovery(self):
        h = self.h
        h.fake.responses = [answer(v) for v in (PLAN, 'a', 'b', 'c', 'final [c1]')]
        with h.server() as client:
            body = h.pair()
            body.update(messages=[md.user(QUESTION)], context=[{'id': 'r1', 'title': 'example', 'text': 'safe evidence'}])
            result = client.post(md.TURNS, json=body, headers=h.headers).raise_for_status()
            events = list(md.events(result))
            self.assertEqual(len(of(events, 'message.start')), 1)
            self.assertEqual(len(of(events, 'message.end')), 1)
            self.assertEqual(events[-1].status, 'completed')
            self.assertTrue(all('tools' not in req['body'] for req in h.fake.requests))
            self.assertEqual(of(events, 'citation')[0].file_id, 'md:r1')
            self.assertNotIn('safe evidence', json.dumps(h.fake.requests[0]['body']))
            record = client.get(h.path_for(body), headers=h.headers).json()['message']
            cards = [s for s in record['steps'] if s['tool'] == 'subtask']
            self.assertEqual(len({s['input']['agent'] for s in cards}), 3)
            self.assertEqual(cards[2]['input']['after'], [1, 2])
            self.assertEqual(cards[2]['output'], 'c')
            self.assertEqual(client.post(md.TURNS, json=body, headers=h.headers).status_code, 409)
            self.assertEqual(len(h.fake.requests), 5)

    def test_route_change_and_empty_permissions(self):
        h = self.h
        with h.server() as client:
            body = h.pair('generate_video')
            self.assertEqual(client.post(md.TURNS, json=body, headers=h.headers).status_code, 403)
            h.route.update(mode='hybrid', review=CLOUD)
            caps = client.get(md.CAPS, headers=h.headers).json()
            self.assertEqual(caps['execution']['review']['model'], CLOUD['model'])
            self.assertNotIn(CLOUD['api_key'], json.dumps(caps))
            self.assertEqual(client.post(md.TURNS, json=body, headers=h.headers).status_code, 409)
            self.assertFalse(h.fake.requests)

    def test_paired_hybrid_plain_once_approval_and_recovery(self):
        h = self.h
        h.route.update(mode='hybrid', review=CLOUD)
        h.fake.responses = [answer(v) for v in (PLAN, 'a', 'b', 'c', 'reviewed', 'final')]
        with h.server() as client:
            body = h.pair()
            body['messages'] = [md.user(QUESTION)]
            path = h.path_for(body)
            approvals = []
            with client.stream('POST', md.TURNS, json=body, headers=h.headers) as response:
                for e in md.events(response.raise_for_status()):
                    if e.type == 'approval.required':
                        self.assertFalse(e.choices)
                        self.assertEqual(e.tool, 'cloud_review')
                        approvals.append(e.approval_id)
                        client.post(path + '/approvals/' + e.approval_id, json={'approved': True},
                                    headers=h.headers).raise_for_status()
            self.assertEqual(len(approvals), 1)
            self.assertEqual(e.status, 'completed')
            result = client.get(path, headers=h.headers).json()['message']
            self.assertEqual(result['requests'], 6)
            self.assertEqual(result['steps'][-1]['output'], 'reviewed')

    def test_offline_refuses_remote_tools_before_inference(self):
        h = self.h
        with h.server() as client:
            for tool in ('web_search', 'run_host_code', 'generate_image', 'run_code', 'open_url'):
                response = client.post('/api/v1/agent', json={'messages': [md.user('hi')], 'tools': [tool]})
                self.assertEqual(response.status_code, 400)
            self.assertFalse(h.fake.requests)

    def test_explicit_cloud_tool_requires_approval_and_omits_history(self):
        h = self.h
        h.route.update(mode='hybrid', review=CLOUD)
        h.fake.responses = [answer('done')]
        with h.server() as client:
            for approve in (False, True):
                with client.stream('POST', '/api/v1/agent', json={'messages': [
                        md.user('private history'), md.user('compute this')], 'tools': ['run_code']}) as response:
                    for event in md.events(response.raise_for_status()):
                        if event.type == 'message.start':
                            message_id = event.message_id
                        if event.type == 'approval.required':
                            self.assertFalse(h.fake.requests)
                            self.assertIn('compute this', event.arguments_summary)
                            client.post('/api/v1/agent/' + message_id + '/approvals/' + event.approval_id,
                                        json={'approved': approve}).raise_for_status()
                self.assertEqual(event.status, 'completed' if approve else 'cancelled')
            self.assertEqual(len(h.fake.requests), 1)
            self.assertNotIn('private history', json.dumps(h.fake.requests[0]['body']))
