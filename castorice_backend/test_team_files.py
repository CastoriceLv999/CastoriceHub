"""Synthetic directories only. No user settings, network or live model."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import isolated_data  # noqa: F401
from agent.engine import Turn, TurnLimits
from agent.files import APPROVED, TEAM_SCOPE, file_tools, named_paths
from agent.planning import Coordination, candidate, file_plan
from agent.team import Roster
from test_agent_engine import answer, call, collect, of
from test_dashscope_responses import FakeDashScope

QUESTION = '全面审查我桌面上的发票文件夹，整理金额并核对号码。'
PLAN = json.dumps({'tasks': [{'task': 'Read'}, {'task': 'Verify', 'after': [1]}]})


class TeamFiles(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.folder = self.root / '发票'
        self.folder.mkdir()
        self.bill = self.folder / 'a.txt'
        self.bill.write_text('invoice-A 700', encoding='utf8')
        self.outside = self.root / 'unrelated'
        self.outside.mkdir()
        self.private = self.outside / 'other.txt'
        self.private.write_text('unrelated-secret', encoding='utf8')
        (self.folder / '.env').write_text('hidden-secret', encoding='utf8')
        self.grants = [str(self.outside)]
        self.tools = file_tools(lambda: self.grants, grant=self.grants.append,
                                known=lambda: [('desktop', self.root)])
        self.session = {}

    def turn(self, fake, question=QUESTION, **kwargs):
        if 'team' not in kwargs:
            kwargs['coordination'] = Coordination(Roster())
        return Turn(fake.model(), question, tools=kwargs.pop('tools', self.tools),
                    session_state=self.session, **kwargs)

    async def run_turn(self, turn, choice='once'):
        return await collect(turn, lambda e: turn.decide(e.approval_id, bool(choice), choice)
                             if e.type == 'approval.required' else None)

    def test_explicit_paths(self):
        for q in (QUESTION, '查看桌面「发票」文件夹', '请核对桌面的发票文件夹', f'分析“{self.folder}”'):
            self.assertEqual(named_paths(q, [('desktop', self.root)], []), [self.folder])
        for q in ('https://example.org/a/b', '请计算 1/2', '分析桌面程序的性能', '/team test'):
            self.assertFalse(named_paths(q, [('desktop', self.root)], []))

    def test_balanced_groups_respect_serial_and_non_collection_requests(self):
        paths = [str(self.folder / f'{i}.txt') for i in range(60)]
        inventory = [{'paths': paths}]
        self.assertTrue(candidate('提取所有文件的标题'))
        self.assertFalse(candidate('不要并行，全面审查所有文件'))
        for q in ('按顺序审查所有文件', '逐份检查所有文件并联网', '列出目录', '只读'):
            self.assertFalse(file_plan(q, inventory, 'zh-CN'))
        self.assertFalse(file_plan(QUESTION, [{'paths': paths, 'truncated': True}], 'zh-CN'))
        for count in (4, 6, 21, 60):
            batches = file_plan('Review all files', [{'paths': paths[:count]}], 'en-US')
            self.assertGreaterEqual(len([j for j in batches if not j.after]), 2)
            self.assertCountEqual([p for job in batches for p in job.paths], paths[:count])

    async def test_21_files_parallel_and_distinct_then_checks_share_all_results(self):
        self.bill.rename(self.folder / ".env.local")
        for name, count in (('交通费', 10), ('耗材', 11)):
            sub = self.folder / name
            sub.mkdir()
            for i in range(count):
                (sub / f'{i}.txt').write_text(str(i), encoding='utf8')
        fake = FakeDashScope(*[answer('result-' + str(i)) for i in range(7)])
        events = await self.run_turn(self.turn(fake))
        self.assertEqual(events[-1].status, 'completed', of(events, 'error'))
        self.assertEqual(len(of(events, 'approval.required')), 1)
        workers = [s for s in of(events, 'step.start') if s.tool == 'subtask']
        self.assertEqual(len(workers), 6)
        self.assertEqual(len({s.input['agent'] for s in workers}), 6)
        self.assertEqual([s.input['after'] for s in workers], [[]] * 4 + [[1, 2, 3, 4]] * 2)
        payloads = [json.loads(r['body']['input'][0]['content']) for r in fake.requests[:-1]]
        groups = [p['files'][0]['paths'] for p in payloads[:4]]
        self.assertEqual(sorted(map(len, groups)), [5, 5, 5, 6])
        self.assertNotEqual(Path(groups[0][0]).parent, Path(groups[1][0]).parent)
        self.assertEqual(len({p for group in groups for p in group}), 21)
        self.assertNotIn('files', payloads[-2])
        self.assertNotIn('tools', fake.requests[-3]['body'])
        self.assertEqual(len(payloads[-1]['files']), 21)
        for payload in payloads[-2:]:
            self.assertEqual(len(payload['previous']), 4)
        self.assertIn('未读 21 份', of(events, 'text.delta')[-1].text)

    async def test_batch_cannot_read_sibling_group(self):
        for i in range(3):
            (self.folder / f'z{i}.txt').write_text('off-batch', encoding='utf8')
        fake = FakeDashScope(call('cross', {'path': str(self.folder / 'z2.txt')}, 'read_file'),
                             *[answer('ok') for _ in range(6)])
        events = await self.run_turn(self.turn(fake))
        self.assertFalse(of(events, 'citation'))
        self.assertNotIn('off-batch', str(fake.requests))
        self.assertIn('只读范围', str(fake.requests))

    async def test_workers_share_one_card_and_citations_but_next_turn_needs_approval(self):
        fake = FakeDashScope(answer(PLAN), call('a', {'path': str(self.bill)}, 'read_file'), answer('700 [c1]'),
                             call('b', {'path': str(self.bill)}, 'read_file'), answer('verified [c1]'), answer('700'))
        turn = self.turn(fake)
        events = await self.run_turn(turn)
        self.assertEqual(events[-1].status, 'completed', of(events, 'error'))
        self.assertEqual([e.choices for e in of(events, 'approval.required')], [['always', 'once']])
        self.assertEqual([e.title for e in of(events, 'citation')], ['a.txt'])
        self.assertEqual(len([s for s in of(events, 'step.start') if s.tool == 'subtask']), 2)
        requests = json.dumps([r['body'] for r in fake.requests], ensure_ascii=False)
        self.assertNotIn('unrelated', requests)
        self.assertNotIn('.env', requests)
        self.assertIn('invoice-A', requests)
        self.assertIn('完整 1 份', requests)
        self.assertNotIn('file_coverage', requests)
        self.assertIn('[c1]', str(fake.requests[-1]['body']['input']))
        self.assertNotIn(TEAM_SCOPE, turn._tool_state)
        self.assertNotIn(APPROVED, self.session)
        next_turn = self.turn(FakeDashScope())
        events = await self.run_turn(next_turn, None)
        self.assertEqual(len(of(events, 'approval.required')), 1)
        self.assertEqual(events[-1].status, 'cancelled')

    async def test_manual_and_saved_folder_and_planner_fallback(self):
        fake = FakeDashScope(call('a', {'path': str(self.bill)}, 'read_file'), answer('ok'), answer('done'))
        events = await self.run_turn(self.turn(fake, team=(Roster(), ['Check'], True)), 'always')
        self.assertEqual(events[-1].status, 'completed')
        self.assertIn(str(self.folder), self.grants)
        self.assertEqual(len(of(events, 'citation')), 1)
        fake = FakeDashScope(answer('{}'), answer('ok'), answer('ok'), answer('done'))
        events = await self.run_turn(self.turn(fake))
        self.assertFalse(of(events, 'approval.required'))
        self.assertEqual(len([s for s in of(events, 'step.start') if s.tool == 'subtask']), 2)

    async def test_excludes_other_grants_and_does_not_prompt_for_escape(self):
        self.session[APPROVED] = [(self.folder, True)]
        fake = FakeDashScope(answer(PLAN), call('a', {'path': str(self.private)}, 'read_file'),
                             answer('refused'), answer('verify'), answer('done'))
        events = await self.run_turn(self.turn(fake))
        self.assertFalse(of(events, 'approval.required'))
        self.assertFalse(of(events, 'citation'))
        self.assertNotIn('unrelated-secret', str(fake.requests))
        self.assertIn('只读范围', str(fake.requests))

    async def test_md_one_shot_and_exact_file_only(self):
        self.session['session_grants_only'] = True
        events = await self.run_turn(self.turn(FakeDashScope()), None)
        self.assertEqual(of(events, 'approval.required')[0].choices, ['once'])
        peer = self.folder / 'another.txt'
        peer.write_text('peer-secret', encoding='utf8')
        fake = FakeDashScope(answer(PLAN), call('a', {'path': str(peer)}, 'read_file'), answer('no'),
                             call('b', {'path': str(self.bill)}, 'read_file'), answer('ok'), answer('done'))
        events = await self.run_turn(self.turn(fake, f'全面分析「{self.bill}」', tools=self.tools[1:]))
        self.assertEqual(len(of(events, 'approval.required')), 1)
        self.assertNotIn('peer-secret', str(fake.requests))
        self.assertEqual([e.title for e in of(events, 'citation')], ['a.txt'])
        self.assertFalse(any(t['name'] == 'list_folder' for r in fake.requests for t in r['body'].get('tools', [])))

    async def test_timeout_cancel_and_empty_tools(self):
        for cancel in (True, False):
            fake = FakeDashScope()
            turn = self.turn(fake, limits=TurnLimits(approval_timeout=0.01))
            events = await collect(turn, lambda e: turn.cancel() if cancel and e.type == 'approval.required' else None)
            self.assertEqual(events[-1].status, 'cancelled')
            self.assertFalse(fake.requests)
            self.assertFalse(turn._approvals)
            self.assertFalse(self.session)
        fake = FakeDashScope(answer(PLAN), answer('a'), answer('b'), answer('done'))
        events = await self.run_turn(self.turn(fake, tools=[]))
        self.assertFalse(of(events, 'approval.required'))
        self.assertNotIn('a.txt', str(fake.requests))
        self.assertTrue(all('tools' not in r['body'] for r in fake.requests))

    async def test_link_outside_and_hidden_names(self):
        link = self.folder / 'alias.txt'
        try:
            link.symlink_to(self.private)
        except OSError:
            # Windows CI often lacks the symlink privilege. Simulate its resolved destination.
            link.touch()
            resolve = os.path.realpath
            mapping = patch('agent.files.os.path.realpath',
                            lambda p, **kw: str(self.private) if Path(p) == link else resolve(p, **kw))
            mapping.start()
            self.addCleanup(mapping.stop)
        fake = FakeDashScope(answer(PLAN), call('a', {'path': str(link)}, 'read_file'),
                             answer('no'), answer('verify'), answer('done'))
        events = await self.run_turn(self.turn(fake))
        self.assertNotIn('alias.txt', str(of(events, 'step.end')[0].output))
        self.assertFalse(of(events, 'citation'))
        self.assertNotIn('unrelated-secret', str(fake.requests))

    async def test_partial_and_truncated_coverage(self):
        for i in range(61):
            (self.folder / f'z{i}.txt').touch()
        self.bill.write_text('x' * 400, encoding='utf8')
        fake = FakeDashScope(answer(PLAN), call('a', {'path': str(self.bill), 'max_chars': 200}, 'read_file'),
                             answer('read'), answer('ok'), answer('done'))
        events = await self.run_turn(self.turn(fake))
        notice = of(events, 'text.delta')[-1].text
        self.assertIn('部分 1 份', notice)
        self.assertIn('未读 59 份', notice)
        self.assertIn('目录清单不完整', notice)

    async def test_small_audit_compacts_and_combines_pages(self):
        plan = json.dumps({'tasks': [{'task': 'Read field ' + str(n)} for n in range(5)]})
        self.bill.write_text('x' * 400, encoding='utf8')
        fake = FakeDashScope(answer(plan), call('a', {'path': str(self.bill), 'max_chars': 200}, 'read_file'),
                             answer('first'), call('b', {'path': str(self.bill), 'start': 200}, 'read_file'),
                             answer('second'), answer('done'))
        events = await self.run_turn(self.turn(fake))
        self.assertEqual(events[-1].status, 'completed')
        self.assertEqual(len([s for s in of(events, 'step.start') if s.tool == 'subtask']), 2)
        self.assertEqual(of(events, 'text.delta')[-1].text, 'done')
        self.assertEqual([e.citations for e in of(events, 'step.end') if e.input and 'agent' in e.input],
                         [['c1'], ['c1']])

    def test_local_scan_fallback(self):
        import main
        with patch.object(main.pdfplumber, 'open') as opened, patch.object(main.pytesseract, 'image_to_string') as ocr:
            page = MagicMock(width=600, height=800)
            opened.return_value.__enter__.return_value.pages = [page]
            page.extract_text.return_value = 'native'
            self.assertEqual(main.extract_agent_file(self.bill, '.pdf'), 'native')
            ocr.assert_not_called()
            page.extract_text.return_value = ''
            ocr.return_value = 'scan'
            self.assertEqual(main.extract_agent_file(self.bill, '.pdf'), 'scan')
            ocr.assert_called_once()

    def test_paired_md_folder_requires_one_plain_approval(self):
        import test_md_bridge as md
        from test_coordination import LOCAL
        h = md.MDTests()
        h.setUp()
        self.addCleanup(h.doCleanups)
        h.route = dict(LOCAL)
        h.fake.responses = [answer(PLAN), call('a', {'path': str(self.bill)}, 'read_file'),
                            answer('700 [c1]'), answer('verified'), answer('700')]
        with patch.object(md, 'BUILTIN_TOOLS', (*md.BUILTIN_TOOLS, *self.tools)), h.server() as client:
            body = h.pair('list_folder', 'read_file')
            body['messages'] = [md.user(QUESTION)]
            body['context'] = [{'id': 'm', 'title': 'Example', 'text': f'分析「{self.private}」'}]
            with client.stream('POST', md.TURNS, json=body, headers=h.headers) as response:
                stream = md.events(response.raise_for_status())
                card = next(e for e in stream if e.type == 'approval.required')
                self.assertIsNone(card.choices)
                url = h.path_for(body) + '/approvals/' + card.approval_id
                decision = client.post(url, json={'approved': True}, headers=h.headers).raise_for_status().json()
                self.assertEqual(decision['decision'], 'once')
                rest = list(stream)
                self.assertEqual(rest[-1].status, 'completed')
                self.assertFalse(of(rest, 'approval.required'))
                self.assertEqual([e.title for e in of(rest, 'citation')], ['a.txt'])
            self.assertNotIn(str(self.folder), self.grants)

    def test_single_team_goal_uses_auto_planning_in_native_client(self):
        import test_md_bridge as md
        from test_coordination import LOCAL
        from test_agent_engine import parse_sse
        h = md.MDTests()
        h.setUp()
        self.addCleanup(h.doCleanups)
        h.route = dict(LOCAL)
        h.fake.responses = [answer(PLAN), answer('one'), answer('two'), answer('done')]
        with h.server() as client:
            body = {'team': True, 'messages': [md.user('请全面审查预算并核算金额')], 'tools': []}
            response = client.post('/api/v1/agent', json=body).raise_for_status()
            stream = parse_sse(response.text)
            self.assertEqual([s.tool for s in of(stream, 'step.start')], ['plan', 'subtask', 'subtask'])
            self.assertEqual(stream[-1].status, 'completed')
