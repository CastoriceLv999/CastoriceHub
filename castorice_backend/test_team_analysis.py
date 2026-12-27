"""Offline coverage of the tool-free team scheduler and its public event projection."""
import asyncio
import json
import unittest
from types import SimpleNamespace

from agent import events as ev
from agent.engine import TurnStopped
from agent.team import MEMBERS, actor_id
from agent.team_analysis import _equation, _evidence, run_analysis
from agent.team_feed import Timeline
from agent.team_work import TeamSession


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
        self.requests = []
        self.category = 'analysis'
        self.memory_strategy = 'default'
        self.completed_agents = set(self.names)
        self.checks = self.conflicts = 0
        self.expansions = 0
        self.max_calls = max(5, members + 2)
        self.remaining = 2400
        self.revisions = 0
        self.answers = []
        self.active = self.peak = 0
        self.cancelled = False

    revise = TeamSession.revise
    validation = TeamSession.validation

    def allowance(self,role,desired):
        return desired

    def expand(self,role,desired):
        self.expansions += 1
        return desired

    def assign(self, role, occupied=()):
        return next((name for name in self.names if name not in occupied), self.names[0])

    @property
    def calls(self):
        return len(self.requests)

    def guard(self):
        if self.cancelled:
            raise asyncio.CancelledError

    def share(self, n):
        return 2400 // n

    async def ask(self, instruction, prompt, *, tokens):
        data = json.loads(prompt)
        self.requests.append((instruction, data, tokens))
        if 'question' in data:
            return self.answers.pop(0) if self.answers else 'Final answer'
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


def checked(answer, *lines):
    return json.dumps(dict(facts=['Provided values'], equations=list(lines), answer=answer))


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
        self.assertEqual(len(session.requests), 6)
        _, a, b, c, d, final = session.requests
        self.assertEqual(a[1], dict(task='独立计算', sources={'1': 'Alpha only'}, previous=[]))
        self.assertEqual(b[1], dict(task='B', sources={'2': 'Beta only'}, previous=[]))
        self.assertEqual(c[1]['sources'], {'3': 'Gamma only'})
        self.assertEqual([r['result'] for r in c[1]['previous']], ['result of B'])
        self.assertEqual([r['result'] for r in d[1]['previous']], ['result of 独立计算', 'result of C'])
        self.assertEqual(d[1]['sources'], {'1': 'Alpha only', '2': 'Beta only', '3': 'Gamma only'})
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
                self.assertIn('未得到有效分工', events[1].summary)
                self.assertEqual(session.peak, 1)
                self.assertEqual(len(session.requests), 5)
                self.assertTrue(session.requests[-2][1]['blind_review'])
                self.assertEqual(session.requests[-2][1]['previous'], [])
                self.assertEqual(len(set(c[1]['task'] for c in session.requests[1:-1])), 3)

    async def test_two_independent_tasks_and_one_leader_review(self):
        session = Session('{"tasks":[{"task":"A"},{"task":"B"}]}', members=2)
        session.question = 'Review the design'
        events = await collect(session)
        self.assertEqual(len(session.requests), 4)
        self.assertEqual(session.peak, 2)
        self.assertEqual([e.input['after'] for e in events if getattr(e, 'tool', '') == 'subtask'], [[], []])

    async def test_direct_and_tool_fallbacks_do_not_invent_team_nodes(self):
        for raw, mode, calls in [('{"requires_tools":true}', 'on', 1), ('bad JSON', 'auto', 2),
                                 ('{"tasks":[]}', 'auto', 2)]:
            with self.subTest(raw=raw):
                session = Session(raw, mode=mode)
                events = await collect(session)
                self.assertFalse(any(getattr(e, 'tool', '') == 'subtask' for e in events))
                self.assertEqual(len(session.requests), calls)
                if calls == 1:
                    self.assertIn('tool', events[-1].text)
                else:
                    self.assertEqual(session.requests[-1][1]['reports'], [])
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
        self.assertEqual(len(session.requests), 3)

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
        self.assertEqual(len(session.requests), 3)

    async def test_guard_rejection_does_not_schedule_review_or_summary(self):
        session = Session('bad JSON', lanes=1)

        async def analyze(data):
            session.cancelled = True
            return 'obsolete'

        session.analyze = analyze
        with self.assertRaises(asyncio.CancelledError):
            await collect(session)
        self.assertEqual(len(session.requests), 2)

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
        self.assertEqual(len(session.requests), 3)

    async def test_empty_member_does_not_publish_a_success_or_fabricate_a_summary(self):
        session = Session('bad JSON', lanes=1)

        async def analyze(data):
            return ' '

        session.analyze = analyze
        with self.assertRaises(TurnStopped) as error:
            await collect(session)
        self.assertEqual(error.exception.code, 'model_error')
        self.assertEqual(len(session.requests), 2)

    async def test_delegation_disguised_as_analysis_is_replaced_before_member_dispatch(self):
        rows = [
            dict(task='分工设计三个子任务', sources=[1]),
            dict(task='模拟两位成员计算数据', sources=[1]),
            dict(task='复核结果', sources=[1], kind='verify', after=[1, 2]),
        ]
        session = Session(json.dumps(dict(tasks=rows)))
        session.lang = 'zh-CN'
        session.question = '分别核算两组，甲有 13 件，乙有 25 件。汇总限 50 字。'
        events = await collect(session)
        self.assertIn('未得到有效分工', events[1].summary)
        _, a, b, review, _ = session.requests
        self.assertEqual(a[1]['sources'], {'1': session.question})
        self.assertEqual(b[1]['sources'], {'1': session.question})
        self.assertEqual(review[1]['previous'], [])
        self.assertTrue(review[1]['blind_review'])
        self.assertNotIn('模拟', str(session.requests[1:]))

    async def test_agreement_uses_two_full_isolated_answers_and_no_third_or_summary_call(self):
        for plan in ('{"independent":["Calculate directly","Invert the relation"]}', 'invalid'):
            with self.subTest(plan=plan):
                session = Session(plan)
                session.question = 'Opening stock 10, one returned; three damaged.\nGive only the remaining quantity.'
                session.assign = TeamSession.assign.__get__(session)
                async def analyze(data):
                    await asyncio.sleep(0)
                    return checked('8','10+1-3=8')
                session.analyze = analyze
                events = await collect(session)
                self.assertEqual(session.calls, 3)
                self.assertEqual(session.peak, 2)
                labels = [e.input['agent'] for e in events if getattr(e, 'tool', '') == 'subtask']
                self.assertEqual(len(set(labels)), 2)
                self.assertEqual([e.text for e in events if isinstance(e, ev.TextDelta)], ['8'])
                self.assertNotIn('team_summary', [getattr(e, 'tool', '') for e in events])
                self.assertEqual(session.revisions, 2)
                for _, data, _ in session.requests[1:]:
                    self.assertEqual(list(data['sources'].values()), session.question.splitlines())
                    self.assertEqual(data['previous'], [])

    async def test_disagreement_review_reserves_the_last_request_for_synthesis(self):
        for cap, budget, count in ((4, 2400, 4), (5, 2400, 5), (5, 360, 4)):
            with self.subTest(cap=cap, budget=budget):
                session = Session('{"independent":["Calculate directly","Invert the relation"]}', members=2)
                session.max_calls = cap
                session.remaining = budget
                events = await collect(session)
                self.assertEqual(session.calls, count)
                tasks = [e.input for e in events if getattr(e, 'tool', '') == 'subtask']
                self.assertEqual(len({t['agent'] for t in tasks}), 2)
                if count == 5:
                    self.assertEqual(tasks[-1]['after'], [1, 2])
                    self.assertEqual(tasks[-1]['kind'], 'verify')
                    self.assertTrue(session.requests[-2][1]['blind_review'])
                self.assertEqual(session.requests[-2][1]['previous'], [])
                self.assertEqual(len(session.requests[-1][1]['reports']), count-2)

    async def test_leader_requests_one_targeted_recheck_using_the_original_record(self):
        session = Session('{"tasks":[{"task":"A","sources":[1]},{"task":"B","sources":[2]}]}')
        session.max_calls = 6
        session.answers = ['{"recheck":[2]}', 'Corrected result']
        events = await collect(session)
        self.assertEqual(session.calls, 6)
        self.assertEqual([e.text for e in events if isinstance(e, ev.TextDelta)], ['Corrected result'])
        self.assertEqual(session.requests[-2][1]['previous'], [dict(index=2, task='B', kind='read', result='result of B')])
        self.assertEqual(session.requests[-1][1]['reports'][-1]['after'], [2])
        self.assertEqual(session.revisions, 2)
        self.assertNotIn('recheck', session.requests[-1][0])
        self.assertEqual(session.requests[-1][2], session.share(1))

    async def test_untrusted_recheck_cannot_start_nonexistent_work(self):
        session = Session('{"tasks":[{"task":"A","sources":[1]},{"task":"B","sources":[2]}]}')
        session.max_calls = 6
        session.answers = ['{"recheck":[0,3]}']
        with self.assertRaises(TurnStopped):
            await collect(session)
        self.assertEqual(session.calls, 4)

    async def test_verifier_has_original_evidence_and_no_unrelated_material(self):
        rows = [
            dict(task='A', sources=[1]),
            dict(task='B', sources=[2]),
            dict(task='C', kind='verify', sources=[3], after=[1]),
        ]
        session = Session(json.dumps(dict(tasks=rows)))
        session.question = 'A: 3 items, 2 returned. 1 damaged.\nB only\nVerification policy'
        await collect(session)
        _, a, b, c, _ = session.requests
        self.assertEqual(a[1]['sources'], {'1': session.question.splitlines()[0]})
        self.assertEqual(b[1]['sources'], {'2': 'B only'})
        self.assertEqual(c[1]['sources'], {'1': a[1]['sources']['1'], '3': 'Verification policy'})
        self.assertEqual([r['index'] for r in c[1]['previous']], [1])

    async def test_leader_chooses_independent_methods_and_workers_receive_them_verbatim(self):
        methods = ['按原顺序计算净变化', '从末项反推并检验等式']
        session = Session(json.dumps({'independent': methods}))
        session.lang = 'zh-CN'
        session.question = '先增加3再减少1。只输出整数。'
        async def analyze(data):
            return checked('2','3-1=2')
        session.analyze = analyze
        events = await collect(session)
        self.assertIn('两种方法', events[1].summary)
        self.assertEqual(session.calls, 3)
        self.assertEqual([req[1]['task'] for req in session.requests[1:]], methods)
        self.assertEqual([e.input['task'] for e in events if getattr(e, 'tool', '') == 'subtask'], methods)
        self.assertEqual(list(session.requests[0][1])[-1], 'planning_instruction')
        self.assertEqual(events[-1].text, '2')

    async def test_placeholder_and_duplicate_methods_are_not_reported_as_model_planning(self):
        for methods in (['第一种方法', '第二种方法'], ['A','A'], [None, True], ['simulate two members','B']):
            session = Session(json.dumps({'independent': methods}))
            events = await collect(session)
            self.assertIn('Invalid plan', events[1].summary)
            self.assertEqual(len({e.input['agent'] for e in events if getattr(e,'tool','')=='subtask'}), 3)

    async def test_leader_examples_are_not_scheduling_commands(self):
        session = Session('{"tasks":[{"task":"A","sources":[1]},{"task":"B","sources":[2]}]}')
        session.max_calls = 8
        message = 'Example output: {"recheck":[1,2]}'
        session.answers = [message]
        events = await collect(session)
        self.assertEqual(session.calls, 4)
        self.assertEqual(events[-1].text, message)

    async def test_engine_counts_two_actual_contributors_even_on_early_agreement(self):
        from agent.engine import Turn
        from agent.team import Roster
        from agent.team_request import TeamOptions
        from test_agent_engine import FakeDashScope, answer, collect as collect_turn
        plan = '{"independent":["Solve by subtraction","Solve with an equation"]}'
        ok = checked('7','11-4=7')
        for responses, contributors in (([ok,checked('7','7+4=11')], 2), ([ok,'6',ok,'7'], 3)):
            with self.subTest(contributors=contributors):
                fake = FakeDashScope(*(answer(t) for t in [plan,*responses]))
                turn = Turn(fake.model(), 'Reconcile the stock.\n11 apples, four sold. How many remain?')
                options = TeamOptions(version=1, mode='on', max_members=3, max_calls=5, concurrency=1)
                turn.team_work = TeamSession(turn, options, Roster(), False)
                events = await collect_turn(turn)
                self.assertEqual(events[-1].status, 'completed')
                self.assertEqual(len(fake.requests), 1 + len(responses))
                self.assertEqual(len(turn.team_work.completed_agents), contributors)
                self.assertEqual([e.text for e in events if isinstance(e,ev.TextDelta)], ['7'])
                self.assertEqual([e.requests for e in events if isinstance(e,ev.Usage)], [len(fake.requests)])
                self.assertFalse(any(r['body'].get('tools') for r in fake.requests))
                self.assertEqual(turn.team_work.revisions, 2)

    def test_equations_are_bounded_exact_arithmetic_only(self):
        for valid in ('(12-8)*3=12','0.1+0.2=0.3','6÷3×4＝8','9-11=-2','17+2=20-1'):
            self.assertIs(_equation(valid), True, valid)
        self.assertIs(_equation('2*7=15'), False)
        for unsupported in (None, '2**99=3', '15//2=7', '1/0=0', 'a+2=3', '1+1=2=2', 'f(2)=3',
                            '1e309+2=0', '9'*40+'+1=0', '1+'*79+'1=1', '1+'*12+'1=13',
                            '('*9 + '1+1' + ')'*9 + '=2', '__import__("sys").exit()'):
            self.assertIsNone(_equation(unsupported), str(unsupported))
        self.assertEqual(_evidence(checked('x=9,y=3','6+3=9'))['evidence'], 'unverified')
        self.assertEqual(_evidence(checked('x=8','6+3=9'))['evidence'], 'unverified')
        self.assertEqual(_evidence(checked('x=8','6+3=8'))['evidence'], 'false_equation')

    async def test_matching_invalid_equations_trigger_a_blind_recheck(self):
        for unsupported in ('17', checked('17','7+9=17'), checked('17','16+1=17','9+7=17')):
            with self.subTest(raw=unsupported):
                session = Session('{"independent":["Sum items","Reconstruct original sum"]}')
                session.question = '7 red, 9 blue. Total?'
                session.answers = ['16']

                async def analyze(data):
                    if data.get('blind_review'):
                        self.assertFalse(data['previous'])
                        self.assertNotIn('17', str(data))
                        return checked('16','7+9=16')
                    return unsupported

                session.analyze = analyze
                events = await collect(session)
                self.assertEqual(session.calls, 5)
                self.assertEqual(events[-1].text, '16')
                review = [e for e in events if getattr(e, 'tool', None)=='subtask'][-1]
                self.assertTrue(review.input['blind_review'])
                self.assertEqual(review.input['after'], [1,2])
                self.assertEqual(session.requests[-2][1]['sources'], {'1':session.question})
                reports = session.requests[-1][1]['reports']
                self.assertEqual(reports[2]['evidence'], 'provided')
                self.assertIn('7+9=16',reports[2]['result'])
                self.assertNotEqual(reports[0]['evidence'], 'provided')
                self.assertNotIn('equations', events[-1].text)

    async def test_engine_reserves_the_fourth_call_and_never_completes_without_two_contributors(self):
        from agent.engine import Turn
        from agent.team import Roster
        from agent.team_request import TeamOptions
        from test_agent_engine import FakeDashScope, answer, collect as collect_turn
        plan = '{"independent":["Calculate","Cross-check"]}'
        for responses, contributors, status in (
            ([plan, checked('4','2+2=4'), checked('5','2+2=5'), '4'], 2, 'completed'),
            (['{"requires_tools":true}'], 0, 'incomplete'),
            ([plan, checked('4','2+2=4'), '{}'], 1, 'failed'),
            ([plan, '{"facts":[],"answer":" "}'], 0, 'failed'),
        ):
            with self.subTest(responses=responses):
                fake = FakeDashScope(*(answer(t) for t in responses))
                turn = Turn(fake.model(), 'Audit the figures.\nAdd 2 and 2.')
                opt = TeamOptions(version=1, mode='on', max_calls=4, concurrency=1)
                turn.team_work = TeamSession(turn, opt, Roster(), False)
                events = await collect_turn(turn)
                self.assertEqual(events[-1].status, status)
                self.assertEqual(len(fake.requests), len(responses))
                self.assertEqual(len(turn.team_work.completed_agents), contributors)
                self.assertEqual(turn.team_work.calls, len(responses))
                if status == 'completed':
                    self.assertEqual([e.text for e in events if isinstance(e, ev.TextDelta)], ['4'])

    async def test_fast_math_two_real_workers_correct_mistakes_without_a_planner(self):
        from agent.engine import Turn
        from agent.team import Roster
        from agent.team_request import TeamOptions
        from test_agent_engine import FakeDashScope, answer, collect as collect_turn
        fake=FakeDashScope(answer("132"),answer("133"))
        turn=Turn(fake.model(), "12 × 11")
        turn.team_work=TeamSession(turn,TeamOptions(version=1,mode="on"),Roster(),False)
        events=await collect_turn(turn)
        self.assertEqual(events[-1].status,'completed',events[-4:])
        self.assertEqual(len(fake.requests),2)
        self.assertEqual(len(turn.team_work.completed_agents),2)
        self.assertEqual([e.text for e in events if isinstance(e,ev.TextDelta)],['132'])
        self.assertEqual(turn.team_work.checks,1)
        self.assertEqual(turn.team_work.conflicts,1)

    async def test_math_quick_path_uses_low_caps_and_no_shared_reports(self):
        for category,question,answer,cap in (('math','32+45','77',96),('quick','Capital of France?','Paris',256)):
            session=Session('not needed')
            session.category=category
            session.question=question
            async def solve(data):
                await asyncio.sleep(0)
                self.assertEqual(data['previous'],[])
                return answer
            session.analyze=solve
            events=await collect(session)
            self.assertEqual(session.calls,2)
            self.assertTrue(all(r[2]<=cap for r in session.requests))
            self.assertEqual(session.peak,2)
            self.assertEqual(events[-1].text,answer)

    async def test_table_originals_are_not_supplied_by_planner_and_worker_errors_are_visible(self):
        rows=[dict(task="Compare east",sources=[2]),dict(task="Compare west",sources=[3])]
        session=Session(json.dumps(dict(tasks=rows,check="table",values={"A":"forged"})))
        session.category='reconcile'
        session.question=('只列差异键，数值不同或只在一侧的键都要列出。\n'
                          '东部。计划:青=1 绿=2。实际:青=1 蓝=2。\n'
                          '西部。前:红=9。后:红=10。\n'
                          '以“修订=”开头，按键名升序，用半角逗号分隔。')
        async def solve(data):
            return '青,绿' if data['task']=='Compare east' else '红'
        session.analyze=solve
        events=await collect(session)
        self.assertEqual(session.calls,3)
        self.assertEqual(len({e.input['agent'] for e in events if getattr(e,'tool',None)=='subtask'}),2)
        self.assertNotIn('青=1',str(session.requests[0]))
        self.assertEqual([list(req[1]['sources']) for req in session.requests[1:]],[['2'],['3']])
        self.assertNotIn('forged',str(session.requests[1:]))
        self.assertEqual(session.requests[1][1]['aligned'][0]['rows'],
                         [['绿','2',None],['蓝',None,'2'],['青','1','1']])
        self.assertEqual(session.requests[2][1]['aligned'][0]['rows'],[['红','9','10']])
        for _,payload,_ in session.requests[1:]:
            self.assertNotIn('修订=',str(payload))
            self.assertNotIn('answer',payload)
            self.assertEqual(payload['previous'],[])
        self.assertEqual(session.checks,1)
        self.assertEqual(session.conflicts,1)
        self.assertEqual(events[-1].text,'修订=红,绿,蓝')

    async def test_planner_can_request_checks_only_on_current_originals(self):
        for kind,question,answer,status in (
            ('json','输出JSON','{"a":1}','passed'),
            ('text','核对差异\nA: cat\nB: cot','second character','passed'),
            ('table','说明如何整理明细数据','description','unknown'),
        ):
            rows=[dict(task='A',sources=[1]),dict(task='B',sources=[1])]
            session=Session(json.dumps(dict(tasks=rows,check=kind)))
            session.question=question
            session.answers=[answer]
            events=await collect(session)
            self.assertEqual(events[-1].text,answer)
            self.assertTrue(any(isinstance(e,ev.StepEnd) and isinstance(e.output,dict) and
                                e.output.get('status')==status and e.output.get('kind')==kind for e in events))
