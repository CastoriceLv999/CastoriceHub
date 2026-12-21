"""Offline tests for the local tools (agent/local_tools.py), prices and cost caps, and stored turns.

The model is the fake DashScope server from test_dashscope_responses.py; documents, OCR and media
generation are fake services, so no network, API quota or Tesseract is used.
"""
import asyncio
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic_ai.usage import RequestUsage

from agent import events as ev
from agent.api import agent_router, conversations_router
from agent.engine import Turn, TurnLimits
from agent.local_tools import Passage, VideoTask, VideoTasks, local_tools
from agent.pricing import (ModelPrice, chat_cost, embedding_cost, image_price, money, price_for, search_cost, video_estimate,
                           video_price)
from agent.tools import BUILTIN_TOOLS, Attachment, ToolRegistry
from providers.dashscope_responses import DEFAULT_BASE_URL
from storage import AgentLog, Database
from test_agent_engine import answer, call, collect, kinds, of, outputs, parse_sse
from test_dashscope_responses import FakeDashScope

DOCUMENT = Attachment('doc1', 'report.pdf', 'document', url='/uploads/doc1.pdf')
IMAGE = Attachment('img1', 'scan.png', 'image')
FREE = ModelPrice(Decimal(0), Decimal(0))
"""Model tokens cost nothing, so a turn's cost is what its tools cost."""


class FakeServices:
    def __init__(self, video=('RUNNING', 'SUCCEEDED')):
        self.calls = []
        self.video = list(video)

    def model(self, module):
        return {'image': 'qwen-image-3.0', 'video': 'wan3.0-video-prime'}[module]

    async def search_documents(self, query, file_ids, top_k, charge):
        self.calls.append(('search', query, list(file_ids), top_k))
        charge(Decimal('0.001'))  # The embedding requests.
        return [Passage('doc1', 'report.pdf', 'Revenue grew 12% in 2026.\n\nCosts fell.', 0.03, page=3)]

    async def read_text(self, file_id):
        self.calls.append(('ocr', file_id))
        return '发票 金额 100 元'

    async def generate_image(self, request, reference_ids):
        self.calls.append(('image', request.prompt, request.n, list(reference_ids)))
        return [f'/uploads/image_{index}.png' for index in range(request.n)]

    async def submit_video(self, request, first_frame_id):
        self.calls.append(('video', request.duration, request.resolution, first_frame_id))
        return 'task-1'

    async def video_status(self, task_id):
        status = self.video.pop(0)
        if isinstance(status, Exception):
            raise status
        return VideoTask(task_id, status, uri='/uploads/video_1.mp4' if status == 'SUCCEEDED' else None,
                         message='The prompt was refused.' if status == 'FAILED' else '')


def memory_log(test):
    database = Database(':memory:')
    test.addCleanup(database.close)
    return AgentLog(database)


def registry(services, log=None):
    return ToolRegistry([*BUILTIN_TOOLS, *local_tools(services, tasks=log, poll_seconds=0)])


def approve(turn, approved=True):
    return lambda event: turn.decide(event.approval_id, approved) if event.type == 'approval.required' else None


class DocumentAndOcrTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_documents_cites_the_passages(self):
        services = FakeServices()
        fake = FakeDashScope(call('call_1', {'query': 'revenue'}, name='search_documents'), answer('Revenue grew 12%.'))
        tools = registry(services).select(['search_documents'], has_document=True)
        events = await collect(Turn(fake.model(), 'How did revenue change?', tools=tools, attachments=[DOCUMENT],
                                    instructions='Be brief.', price=FREE))

        self.assertEqual(kinds(events), ['message.start', 'step.start', 'citation', 'step.end', 'text.delta', 'usage', 'message.end'])
        self.assertEqual(events[1].label, '正在检索文档')
        citation = events[2]
        # The citation opens the file at the passage's page, where the page highlights its words.
        self.assertEqual((citation.id, citation.source_type, citation.title, citation.file_id, citation.page, citation.url),
                         ('c1', 'document', 'report.pdf', 'doc1', 3, '/uploads/doc1.pdf'))
        self.assertEqual(citation.quote, 'Revenue grew 12% in 2026. Costs fell.')
        self.assertEqual((events[3].summary, events[3].citations), ('找到 1 段相关内容', ['c1']))
        self.assertEqual(services.calls, [('search', 'revenue', ['doc1'], 5)])
        self.assertEqual(of(events, 'usage')[0].cost, 0.001)  # What the search charged.
        first = fake.requests[0]['body']
        self.assertIn('Be brief.', first['instructions'])
        self.assertIn('report.pdf (文档, file_id: doc1)', first['instructions'])
        self.assertIn('[c1][c3]', first['instructions'])  # How to cite.
        returned = json.loads(outputs(fake.requests[1])[0]['output'])
        self.assertEqual(returned['citation'], '回答中用到本结果内容的句子，在句末写上 [c1]。')  # Next to the ids.
        passage = returned['results'][0]
        self.assertEqual((passage['cite'], passage['page'], passage['file']), ('c1', 3, 'report.pdf'))
        self.assertIsInstance(events[3].output, list)  # The step shows the passages as the tool returned them.
        self.assertIn('Revenue grew 12%', passage['text'])

    async def test_ocr_reads_the_attached_image(self):
        services = FakeServices()
        fake = FakeDashScope(call('call_1', {}, name='ocr_image'), answer('The invoice is for 100 yuan.'))
        tools = registry(services).select(['ocr_image'], has_image=True)
        events = await collect(Turn(fake.model(), 'Read this', tools=tools, images=[(b'png', 'image/png')], attachments=[IMAGE]))
        self.assertEqual(of(events, 'step.end')[0].summary, '已识别 8 个字符')
        self.assertEqual(services.calls, [('ocr', 'img1')])
        self.assertEqual(events[-1].status, 'completed')

    async def test_a_file_that_is_not_attached_fails_the_step(self):
        services = FakeServices()
        fake = FakeDashScope(call('call_1', {'file_id': 'other'}, name='ocr_image'), answer('I could not read it.'))
        tools = registry(services).select(['ocr_image'], has_image=True)
        events = await collect(Turn(fake.model(), 'Read this', tools=tools, images=[(b'png', 'image/png')], attachments=[IMAGE]))
        end = of(events, 'step.end')[0]
        self.assertEqual(end.status, 'failed')
        self.assertIn('本轮没有 file_id 为 other 的图片附件', end.summary)
        self.assertEqual(services.calls, [])

    def test_selection_follows_the_attachments(self):
        tools = registry(FakeServices())
        names = lambda **kwargs: [tool.name for tool in tools.select(None, **kwargs)]
        self.assertNotIn('search_documents', names())
        self.assertNotIn('ocr_image', names())
        self.assertIn('search_documents', names(has_document=True))
        self.assertIn('ocr_image', names(has_image=True))
        self.assertIn('generate_video', names())
        with self.assertRaises(ValueError) as caught:
            tools.select(['search_documents'])
        self.assertEqual(caught.exception.args, ('document',))


class GenerationTests(unittest.IsolatedAsyncioTestCase):
    async def test_image_generation_asks_once_per_conversation(self):
        services = FakeServices()
        approved = set()
        fake = FakeDashScope(call('call_1', {'prompt': 'A purple butterfly', 'n': 2}, name='generate_image'), answer('Done.'))
        turn = Turn(fake.model(), 'Draw a butterfly', tools=registry(services).select(['generate_image']),
                    approved_tools=approved, price=FREE)
        events = await asyncio.wait_for(collect(turn, approve(turn)), 5)

        approval = of(events, 'approval.required')[0]
        self.assertEqual(approval.cost_estimate, ev.CostEstimate(amount=0.5, currency='CNY'))
        self.assertEqual([(item.kind, item.uri) for item in of(events, 'artifact')],
                         [('image', '/uploads/image_0.png'), ('image', '/uploads/image_1.png')])
        end = of(events, 'step.end')[0]
        self.assertEqual((end.summary, end.artifacts), ('已生成 2 张图片', ['a1', 'a2']))
        self.assertEqual(of(events, 'usage')[0].cost, 0.5)
        self.assertEqual(approved, {'generate_image'})

        fake = FakeDashScope(call('call_2', {'prompt': 'Another one'}, name='generate_image'), answer('Done again.'))
        turn = Turn(fake.model(), 'One more', tools=registry(services).select(['generate_image']), approved_tools=approved)
        events = await asyncio.wait_for(collect(turn), 5)
        self.assertNotIn('approval.required', kinds(events))
        self.assertEqual(of(events, 'step.end')[0].status, 'completed')

    async def test_video_generation_always_asks_and_reports_progress(self):
        services = FakeServices(video=('PENDING', ConnectionError('network'), 'RUNNING', 'SUCCEEDED'))
        log = memory_log(self)
        fake = FakeDashScope(call('call_1', {'prompt': 'Butterflies over a flower sea', 'first_frame_file_id': 'img1'},
                                  name='generate_video'), answer('Here is the video.'))
        turn = Turn(fake.model(), 'Make a video', tools=registry(services, log).select(['generate_video']),
                    images=[(b'png', 'image/png')], attachments=[IMAGE], approved_tools={'generate_video'}, price=FREE)
        events = await asyncio.wait_for(collect(turn, approve(turn)), 5)

        # 'always' asks even though the conversation approved this tool before.
        self.assertEqual(of(events, 'approval.required')[0].cost_estimate, ev.CostEstimate(amount=3.6, currency='CNY'))
        progress = of(events, 'step.progress')
        self.assertEqual(progress[0].detail, '已提交，排队中')
        self.assertTrue(progress[-1].detail.startswith('正在生成'))
        self.assertTrue(all(0 < item.progress < 1 for item in progress))
        self.assertEqual([(item.kind, item.uri) for item in of(events, 'artifact')], [('video', '/uploads/video_1.mp4')])
        self.assertEqual(of(events, 'step.end')[0].summary, '已生成 5 秒视频')
        self.assertEqual(services.calls, [('video', 5, '720P', 'img1')])
        self.assertEqual(of(events, 'usage')[0].cost, 3.6)
        task = log.task('task-1')
        self.assertEqual((task['status'], task['result'], task['step_id']), ('SUCCEEDED', {'uri': '/uploads/video_1.mp4'}, 'call_1'))
        self.assertEqual(task['input']['prompt'], 'Butterflies over a flower sea')

    async def test_failed_video_is_reported_and_recorded(self):
        services = FakeServices(video=('FAILED',))
        log = memory_log(self)
        fake = FakeDashScope(call('call_1', {'prompt': 'x'}, name='generate_video'), answer('It failed.'))
        turn = Turn(fake.model(), 'Make a video', tools=registry(services, log).select(['generate_video']), price=FREE)
        events = await asyncio.wait_for(collect(turn, approve(turn)), 5)
        end = of(events, 'step.end')[0]
        self.assertEqual((end.status, end.summary), ('failed', '此步骤失败：The prompt was refused.'))
        self.assertEqual(of(events, 'usage')[0].cost, 0.0)  # A failed tool costs nothing.
        self.assertEqual((log.task('task-1')['status'], log.task('task-1')['error']), ('FAILED', 'The prompt was refused.'))


class VideoTaskTests(unittest.IsolatedAsyncioTestCase):
    """A video that is still rendering when its turn stops reaches the stored turn later (VideoTasks)."""

    def setUp(self):
        self.log = memory_log(self)

    def stopped_turn(self, status='ABANDONED', *, message_id='msg_1', task_id='task-1', lang='zh-CN', killed=False):
        """A stored video turn that stopped while its video rendered. `killed`: the backend stopped too, so
        the turn is still marked running, with an approval nobody answered."""
        record = self.log.start_turn(conversation_id=f'conv_{message_id}', message_id=message_id, prompt='Make a video')
        record.record(ev.StepStart(step_id='call_1', tool='generate_video', label='正在生成视频', input={'prompt': 'x'}))
        self.log.save_task(task_id, 'video', status, message_id=message_id, step_id='call_1', lang=lang,
                           input={'prompt': 'Butterflies over a flower sea', 'duration': 5, 'resolution': '720P'})
        if killed:
            record.record(ev.ApprovalRequired(approval_id='apr_1', step_id='call_2', tool='generate_image', arguments_summary='x'))
        else:
            record.close()

    def reply(self, message_id='msg_1'):
        return self.log.conversation(f'conv_{message_id}')['messages'][1]

    async def finished(self, tasks):
        for _ in range(400):
            if not tasks.following:
                return
            await asyncio.sleep(0.005)
        self.fail(f'Still following {set(tasks.following)}')

    async def test_a_restart_delivers_the_video_of_a_turn_cut_off_mid_render(self):
        self.stopped_turn('RUNNING', killed=True)
        tasks = VideoTasks(FakeServices(video=('RUNNING', 'SUCCEEDED')), self.log, poll_seconds=0)
        self.assertEqual(tasks.resume(), 1)
        await self.finished(tasks)

        reply = self.reply()
        self.assertEqual((reply['status'], [item['decision'] for item in reply['approvals']]), ('cancelled', ['expired']))
        step = reply['steps'][0]
        self.assertEqual((step['status'], step['summary'], step['artifacts'], step['progress']), ('completed', '已生成 5 秒视频', ['a1'], 1))
        self.assertEqual(step['output'], {'video': '/uploads/video_1.mp4', 'duration': 5, 'resolution': '720P', 'task_id': 'task-1'})
        self.assertEqual([(item['id'], item['kind'], item['uri'], item['title']) for item in reply['artifacts']],
                         [('a1', 'video', '/uploads/video_1.mp4', 'Butterflies over a flower sea')])
        task = self.log.task('task-1')
        self.assertEqual((task['status'], task['result']), ('SUCCEEDED', {'uri': '/uploads/video_1.mp4'}))
        # The turn ended before the video, so its cost (5 s at 720P) is recorded for the daily cap.
        self.assertEqual(self.log.spent_since(0), Decimal('3.6'))
        self.assertEqual([tuple(row) for row in self.log.database.query('SELECT kind, model, reference FROM costs')],
                         [('video', 'wan3.0-video-prime', 'task-1')])
        self.log.save_task('task-1', 'video', 'ABANDONED')  # A late write from the old turn changes nothing.
        self.assertEqual(self.log.task('task-1')['status'], 'SUCCEEDED')
        self.assertEqual((self.log.unsettled_tasks(), tasks.resume()), ([], 0))

    async def test_a_failed_video_ends_the_step_in_the_turns_language(self):
        self.stopped_turn(lang='en-US')
        tasks = VideoTasks(FakeServices(video=('FAILED',)), self.log, poll_seconds=0)
        self.assertEqual(tasks.settle('msg_1'), 1)
        await self.finished(tasks)
        step = self.reply()['steps'][0]
        self.assertEqual((step['status'], step['summary']), ('failed', 'Step failed: The prompt was refused.'))
        self.assertEqual(self.reply()['artifacts'], [])
        self.assertEqual((self.log.task('task-1')['status'], self.log.task('task-1')['error']), ('FAILED', 'The prompt was refused.'))
        self.assertEqual(self.log.spent_since(0), 0)  # A failed video costs nothing.

    async def test_settle_takes_over_only_that_turns_unsettled_tasks_once(self):
        self.stopped_turn(message_id='msg_1', task_id='task-1')
        self.stopped_turn(message_id='msg_2', task_id='task-2')
        services = FakeServices(video=('RUNNING',) * 1000)
        tasks = VideoTasks(services, self.log, poll_seconds=0.001)
        self.assertEqual((tasks.settle('msg_1'), tasks.settle('msg_1')), (1, 0))
        self.assertEqual(tasks.following, {'task-1'})
        await asyncio.sleep(0.02)
        self.assertEqual(self.log.task('task-1')['status'], 'RUNNING')
        await tasks.close()
        self.assertEqual((tasks.following, tasks.settle('msg_2')), (frozenset(), 0))
        # Stopping leaves both for the next start.
        self.assertEqual([task['id'] for task in self.log.unsettled_tasks()], ['task-1', 'task-2'])

    async def test_a_video_that_ended_just_before_its_turn_is_delivered_without_asking_again(self):
        self.stopped_turn('SUCCEEDED')
        self.log.save_task('task-1', 'video', 'SUCCEEDED', result={'uri': '/uploads/video_9.mp4'})
        services = FakeServices(video=())
        tasks = VideoTasks(services, self.log)
        self.assertEqual(tasks.settle('msg_1'), 1)
        self.assertEqual((tasks.following, services.calls), (frozenset(), []))
        self.assertEqual([item['uri'] for item in self.reply()['artifacts']], ['/uploads/video_9.mp4'])
        self.assertEqual(self.log.spent_since(0), Decimal('3.6'))

    async def test_failed_status_checks_are_retried(self):
        self.stopped_turn()
        services = FakeServices(video=(ConnectionError('offline'), ConnectionError('offline'), 'SUCCEEDED'))
        tasks = VideoTasks(services, self.log, poll_seconds=0.001)
        with self.assertLogs('agent.local_tools', 'WARNING') as logs:
            tasks.settle('msg_1')
            await self.finished(tasks)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(self.reply()['steps'][0]['status'], 'completed')

    async def test_tasks_of_deleted_conversations_are_left_alone(self):
        self.stopped_turn()
        self.log.delete_conversation('conv_msg_1')
        tasks = VideoTasks(FakeServices(video=()), self.log)
        self.assertEqual(tasks.resume(), 0)
        self.assertIsNone(self.log.task('task-1')['message_id'])


class CostCapTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_paid_tool_over_the_cap_does_not_run(self):
        services = FakeServices()
        fake = FakeDashScope(call('call_1', {'prompt': 'x', 'resolution': '1080P', 'duration': 10}, name='generate_video'),
                             answer('That would cost too much.'))
        turn = Turn(fake.model(), 'Make a long video', tools=registry(services).select(['generate_video']), price=FREE,
                    limits=TurnLimits(turn_cost_cap=Decimal('10')))
        events = await asyncio.wait_for(collect(turn), 5)
        self.assertNotIn('approval.required', kinds(events))
        self.assertEqual(services.calls, [])
        end = of(events, 'step.end')[0]
        self.assertEqual(end.status, 'failed')
        self.assertIn('预计花费 14.40 CNY，超出剩余额度 10.00 CNY', end.summary)
        self.assertIn('超出剩余额度', outputs(fake.requests[1])[0]['output'])
        self.assertEqual(events[-1].status, 'completed')

    async def test_tool_costs_count_toward_the_turn_cap(self):
        fake = FakeDashScope(call('call_1', {'prompt': 'x', 'n': 4}, name='generate_image'), answer('unused'))
        turn = Turn(fake.model(), 'Four images', tools=registry(FakeServices()).select(['generate_image']), price=FREE,
                    approved_tools={'generate_image'}, limits=TurnLimits(turn_cost_cap=Decimal('1')))
        events = await asyncio.wait_for(collect(turn), 5)
        self.assertEqual(len(fake.requests), 1)
        error = of(events, 'error')[0]
        self.assertEqual((error.code, error.message), ('budget_exceeded', '本轮费用已达到上限（1.00 CNY）。'))
        self.assertEqual(events[-1].status, 'incomplete')

    async def test_daily_cap_stops_before_the_first_request(self):
        fake = FakeDashScope(answer('unused'))
        events = await collect(Turn(fake.model(), 'Hi', limits=TurnLimits(daily_cost_cap=Decimal('5'), spent_today=Decimal('5'))))
        self.assertEqual(fake.requests, [])
        error = of(events, 'error')[0]
        self.assertEqual((error.code, error.message), ('budget_exceeded', '今日费用已达到上限（5.00 CNY），可在设置中调整。'))
        self.assertEqual(events[-1].status, 'incomplete')

    def test_caps_must_be_positive(self):
        with self.assertRaises(ValueError):
            TurnLimits(turn_cost_cap=Decimal(0))


class PriceTests(unittest.TestCase):
    def test_listed_models_snapshots_and_unknown_models(self):
        self.assertEqual((price_for('qwen4-35b-a3b').input, price_for('qwen4-35b-a3b').output), (Decimal('0.4'), Decimal('2.4')))
        self.assertEqual(price_for('Qwen4-35B-A3B'), price_for('qwen4-35b-a3b'))
        self.assertEqual(price_for('qwen4-35b-a3b-2026-11-01'), price_for('qwen4-35b-a3b'))
        self.assertIsNone(price_for('my-local-model'))
        self.assertEqual(price_for('qwen4-max').tool_request['web_search'], Decimal('0.004'))

    def test_long_context_prices(self):
        price = price_for('qwen3.6-plus')
        short = RequestUsage(input_tokens=1_000_000 // 4, output_tokens=1_000_000)
        long = RequestUsage(input_tokens=300_000, output_tokens=1_000_000)
        self.assertEqual(price.cost(short), Decimal('0.5') + Decimal('12'))
        self.assertEqual(price.cost(long), Decimal('2.4') + Decimal('48'))

    def test_media_estimates(self):
        self.assertEqual(image_price('qwen-image-3.0'), Decimal('0.25'))
        self.assertEqual(video_price('wan3.0-video-prime', '1080P'), Decimal('1.44'))
        self.assertIsNone(video_price('another-video-model', '720P'))
        self.assertEqual(money(Decimal('3.6')), '3.60')
        self.assertEqual(video_estimate('wan3.0-video-prime', '720P', 5), Decimal('3.6'))
        self.assertEqual(video_estimate('wan3.0-video-prime', '720P', -1), Decimal('21.6'))  # Automatic length: 30 s.
        self.assertIsNone(video_estimate('another-video-model', '720P', 5))

    def test_costs_outside_agent_turns(self):
        # qwen4-35b-a3b: 0.4 CNY per million input tokens, 2.4 per million output tokens.
        self.assertEqual(chat_cost('qwen4-35b-a3b', 1000, 500), Decimal('0.0016'))
        self.assertEqual(chat_cost('qwen4-35b-a3b', 1000, 500, searches=1), Decimal('0.0046'))
        self.assertEqual(chat_cost('my-local-model', 1000, 500), None)
        self.assertEqual(chat_cost('my-local-model', 1000, 500, searches=2, strategy='max'), Decimal('0.008'))
        self.assertEqual((search_cost(1), search_cost(1, 'max'), search_cost(1, 'new-strategy')),
                         (Decimal('0.003'), Decimal('0.004'), Decimal('0.004')))
        self.assertEqual(embedding_cost('text-embedding-v3', 2000), Decimal('0.001'))
        self.assertEqual(embedding_cost('text-embedding-v4', 1_000_000), Decimal('0.5'))
        self.assertIsNone(embedding_cost('bge-m3', 2000))


class StoredTurnApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        (root / 'report.txt').write_text('Revenue grew 12% in 2026.', encoding='utf-8')
        (root / 'clip.mp4').write_bytes(b'video')
        self.file_store = {'doc1': {'filename': 'report.txt', 'type': 'text', 'path': root / 'report.txt'},
                           'vid1': {'filename': 'clip.mp4', 'type': 'video', 'path': root / 'clip.mp4'}}
        self.log = memory_log(self)
        self.budget = {'turn_cost_cap': 10.0, 'daily_cost_cap': 50.0}

    def tearDown(self):
        self.directory.cleanup()

    def client(self, fake):
        app = FastAPI()
        runtime = lambda module: {'api_key': 'offline-test-key', 'model': 'qwen4-35b-a3b', 'base_url': DEFAULT_BASE_URL}
        app.include_router(agent_router(runtime, self.file_store, registry=registry(FakeServices(), self.log), log=self.log,
                                        budget=lambda: self.budget, model_factory=lambda route: fake.model(route['model'])))
        app.include_router(conversations_router(self.log))
        return TestClient(app)

    def turn(self, client, **body):
        with client.stream('POST', '/api/v1/agent', json={'messages': [{'role': 'user', 'content': 'How did revenue change?'}],
                                                          'thinking': False, **body}) as response:
            self.assertEqual(response.status_code, 200)
            return parse_sse(''.join(response.iter_text()))

    def test_turns_steps_and_citations_are_stored(self):
        fake = FakeDashScope(call('call_1', {'query': 'revenue'}, name='search_documents'), answer('Revenue grew 12%.'),
                             answer('Still 12%.', 'resp_2'))
        with self.client(fake) as client:
            events = self.turn(client, files=['doc1'], tools=['search_documents'])
            conversation_id = events[0].conversation_id
            self.assertTrue(conversation_id.startswith('conv_'))
            later = self.turn(client, conversation_id=conversation_id, tools=[])
            self.assertEqual(later[0].conversation_id, conversation_id)

            listed = client.get('/api/v1/conversations').json()['conversations']
            self.assertEqual([(item['id'], item['messages']) for item in listed], [(conversation_id, 4)])
            stored = client.get(f'/api/v1/conversations/{conversation_id}').json()
            self.assertEqual(client.get('/api/v1/conversations/conv_missing').status_code, 404)

        self.assertEqual(stored['title'], 'How did revenue change?')
        user, reply = stored['messages'][:2]
        self.assertEqual((user['role'], user['files'], reply['parent_id']), ('user', ['doc1'], user['id']))
        self.assertEqual((reply['id'], reply['status'], reply['content']), (events[0].message_id, 'completed', 'Revenue grew 12%.'))
        self.assertEqual((reply['model'], reply['requests'], reply['currency']), ('qwen4-35b-a3b', 2, 'CNY'))
        self.assertGreater(reply['cost'], 0)
        step = reply['steps'][0]
        self.assertEqual((step['id'], step['tool'], step['status'], step['citations']), ('call_1', 'search_documents', 'completed', ['c1']))
        self.assertEqual(step['input'], {'query': 'revenue'})
        self.assertEqual((reply['citations'][0]['file_id'], reply['citations'][0]['url']), ('doc1', '/uploads/report.txt'))
        self.assertEqual(stored['messages'][3]['content'], 'Still 12%.')
        self.assertIn('report.txt (文档, file_id: doc1)', fake.requests[0]['body']['instructions'])

    def test_daily_cap_counts_earlier_turns(self):
        record = self.log.start_turn(conversation_id='conv_old', message_id='msg_old', prompt='Earlier')
        record.record(ev.Usage(cost=50.0, currency='CNY'))
        record.record(ev.MessageEnd(message_id='msg_old', status='completed'))
        fake = FakeDashScope(answer('unused'))
        with self.client(fake) as client:
            events = self.turn(client, tools=[])
        self.assertEqual(fake.requests, [])
        self.assertEqual(of(events, 'error')[0].code, 'budget_exceeded')
        stored = self.log.conversation(events[0].conversation_id)['messages'][1]
        self.assertEqual((stored['status'], stored['error']['code']), ('incomplete', 'budget_exceeded'))
        self.budget = {'turn_cost_cap': 10.0, 'daily_cost_cap': 0}  # 0: no daily cap.
        fake = FakeDashScope(answer('Fine.'))
        with self.client(fake) as client:
            self.assertEqual(self.turn(client, tools=[])[-1].status, 'completed')

    def test_attachment_errors(self):
        with self.client(FakeDashScope()) as client:
            user = [{'role': 'user', 'content': 'Hi'}]
            response = client.post('/api/v1/agent', json={'messages': user, 'tools': ['search_documents']})
            self.assertEqual((response.status_code, response.json()['detail']), (400, '所选工具需要先上传文档'))
            response = client.post('/api/v1/agent', json={'messages': user, 'files': ['vid1']})
            self.assertEqual((response.status_code, response.json()['detail']), (400, 'Agent 暂不支持视频附件'))
            self.assertEqual(client.delete('/api/v1/conversations/conv_missing').status_code, 404)

    def test_protocol_lists_the_local_tools(self):
        with self.client(FakeDashScope()) as client:
            tools = {tool['name']: tool for tool in client.get('/api/v1/agent/protocol').json()['tools']}
        self.assertEqual((tools['generate_video']['approval'], tools['generate_video']['risk']), ('always', 'paid'))
        self.assertEqual(tools['generate_image']['approval'], 'once')
        self.assertTrue(tools['search_documents']['needs_document'])
        self.assertTrue(tools['ocr_image']['needs_image'])


if __name__ == '__main__':
    unittest.main()
