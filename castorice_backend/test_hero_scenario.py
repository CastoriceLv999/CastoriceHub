"""The hero scenario end to end through the HTTP API: the Phase 1 test harness.

The Trailblazer attaches two PDF reports and asks for a comparison with the latest news and a chart,
without choosing any tools. Then she asks for a short video of the summary, approves its cost and gets
the video. The app runs on a real uvicorn server, so the test reads the event stream as it arrives and
answers the approval while the turn waits, as the Agent page does (TestClient would buffer the whole
stream). The model is the fake DashScope server from test_dashscope_responses.py; document search and
video generation are fake services, and the web tools' DashScope requests go to a fake transport, so no
network or API quota is used.

Each acceptance target in section 5 is checked where the API can show it. A video still rendering
when the page closes, or when the backend restarts, reaches its turn later; the page then gets it from
GET /api/v1/agent/{message_id}/tasks.
"""
import base64
import contextlib
import json
import re
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI

from agent import events as ev
from agent.api import agent_router, conversations_router
from agent.charts import CHART_TOOL, CHART_URI_PREFIX
from agent.events import EVENT_ADAPTER
from agent.local_tools import Passage, VideoTask, VideoTasks, local_tools
from agent.tools import BUILTIN_TOOLS, ToolRegistry
from agent.web_search import hybrid_web_extract, hybrid_web_search
from identity import AGENT_INSTRUCTIONS
from providers.dashscope_responses import DEFAULT_BASE_URL
from storage import AgentLog, Database
from test_agent_engine import answer, call, of, outputs, reply
from test_dashscope_responses import FakeDashScope, builtin_events, text_events

QUESTION = 'Compare what these reports say about solid-state battery shipments with the latest news, and make me a chart.'
PASSAGES = (Passage('doc1', 'report-2025.pdf', 'Solid-state battery shipments reached 12 GWh in 2025.', 0.91, page=4),
            Passage('doc2', 'report-2026.pdf', 'Shipments are forecast to reach 20 GWh in 2026.', 0.87, page=7))
NEWS = ('https://news.example/battery-shipments', 'https://energy.example/solid-state-2026')
NEWS_TITLES = ('Battery shipments', 'Solid-state 2026')
DIGEST = 'Both sources expect about 24 GWh of solid-state battery shipments in 2026[1][2].'
PAGES = {NEWS[0]: '# Battery shipments\n\nAbout 24 GWh of solid-state battery shipments are expected in 2026.',
         NEWS[1]: '# Solid-state 2026\n\nAnalysts put 2026 shipments of solid-state batteries at 24 GWh.'}
CHART = {'chart_type': 'bar', 'title': 'Solid-state battery shipments', 'unit': 'GWh',
         'categories': ['2025', '2026 forecast', '2026 news'], 'series': [{'name': 'Shipments', 'values': [12, 20, 24]}],
         'caption': 'report-2025.pdf p. 4, report-2026.pdf p. 7, news.example'}
# The model cites with the ids the tools gave each source: c1 and c2 the passages, c3 and c4 the news.
REPORT = ('The 2025 report puts shipments at 12 GWh [c1]; the 2026 report forecasts 20 GWh [c2], 67% more. '
          'Recent news expects 24 GWh for 2026 [c3][c4], twice the 2025 level. The chart compares the three figures.')
VIDEO_REQUEST = 'Please turn the summary into a short video.'
VIDEO_PROMPT = 'A short, neutral summary: solid-state battery shipments, 12 GWh in 2025 and 20 to 24 GWh expected in 2026.'
VIDEO_URI = '/uploads/video_1.mp4'
TIMELINE = [('search_documents', '正在检索文档'), ('web_search', '正在联网搜索'), ('web_extract', '正在读取网页'),
            ('run_code', '正在运行代码'), ('create_chart', '正在绘制图表')]
"""searching documents → searching the web → reading two pages → running code → creating chart"""


def function_call(call_id, name, arguments):
    item = {'id': f'fc_{call_id}', 'type': 'function_call', 'call_id': call_id, 'name': name, 'arguments': ''}
    return [{'type': 'response.output_item.added', 'item': item},
            {'type': 'response.output_item.done', 'item': {**item, 'arguments': json.dumps(arguments), 'status': 'completed'}}]


def builtin(item_id, kind, started, finished):
    item = {'id': item_id, 'type': kind, 'status': 'in_progress', **started}
    return builtin_events(item, {**item, 'status': 'completed', **finished})


def report_replies():
    """What the model sends in the report turn: a call for each search, then the built-in code tool and the
    chart, then the report."""
    return (call('call_docs', {'query': 'solid-state battery shipments'}, name='search_documents'),
            call('call_web', {'query': 'solid-state battery shipments 2026'}, name='web_search'),
            call('call_pages', {'urls': list(NEWS), 'question': 'Shipment figures for 2026'}, name='web_extract'),
            reply(*builtin('ci_1', 'code_interpreter_call', {'code': ''},
                           {'code': 'print(round((20 - 12) / 12 * 100), round((24 - 12) / 12 * 100))',
                            'outputs': [{'type': 'logs', 'logs': '67 100\n'}]}),
                  *function_call('call_chart', 'create_chart', CHART), response_id='resp_2'),
            reply(*text_events('msg_3', REPORT[:60], REPORT[60:]), response_id='resp_3'))


def video_replies(final='The video is ready.'):
    return call('call_video', {'prompt': VIDEO_PROMPT}, name='generate_video', response_id='resp_4'), answer(final, 'resp_5')


def user(content):
    return {'role': 'user', 'content': content}


class HeroServices:
    """Document search and video generation. `video` lists the task status of each check; the last one repeats."""

    def __init__(self, video=('PENDING', 'RUNNING', 'SUCCEEDED')):
        self.calls = []
        self.video = list(video)

    def model(self, module):
        return {'image': 'qwen-image-3.0', 'video': 'wan3.0-video-prime'}[module]

    async def search_documents(self, query, file_ids, top_k, charge):
        self.calls.append(('search', query, list(file_ids)))
        return [passage for passage in PASSAGES if passage.file_id in file_ids]

    async def read_text(self, file_id):
        raise AssertionError('The scenario attaches no images.')

    async def generate_image(self, request, reference_ids):
        raise AssertionError('The scenario generates no images.')

    async def submit_video(self, request, first_frame_id):
        self.calls.append(('video', request.prompt, request.duration, request.resolution))
        return 'task-1'

    async def video_status(self, task_id):
        status = self.video.pop(0) if len(self.video) > 1 else self.video[0]
        return VideoTask(task_id, status, uri=VIDEO_URI if status == 'SUCCEEDED' else None)


class WebService:
    """DashScope's side of the web tools: the multimodal generation API searches, the Responses API reads pages."""

    def __init__(self):
        self.requests = []

    def __call__(self, request):
        body = json.loads(request.content)
        self.requests.append((request.url.path, body))
        usage = {'input_tokens': 2000, 'output_tokens': 200, 'total_tokens': 2200}
        if request.url.path.endswith('/responses'):
            read = [{'id': f'we_{number}', 'type': 'web_extractor_call', 'status': 'completed', 'goal': '', 'urls': [url],
                     'output': PAGES[url]} for number, url in enumerate(NEWS, 1)]
            notes = {'id': 'msg_web', 'type': 'message', 'role': 'assistant', 'status': 'completed',
                     'content': [{'type': 'output_text', 'text': 'Both pages expect about 24 GWh in 2026.', 'annotations': []}]}
            return httpx.Response(200, json={'id': 'resp_web', 'status': 'completed', 'output': [*read, notes], 'usage': usage,
                                             'tool_usage': {'web_extractor': {'num_requests': 2}}})
        results = [{'index': number, 'title': title, 'url': url, 'site_name': ''}
                   for number, (url, title) in enumerate(zip(NEWS, NEWS_TITLES), 1)]
        return httpx.Response(200, json={'request_id': 'req_web', 'usage': {**usage, 'plugins': {'search': {'count': 1, 'strategy': 'turbo'}}},
                                         'output': {'choices': [{'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': [{'text': DIGEST}]}}],
                                                    'search_info': {'search_results': results}}})


class LiveServer:
    """The app on a uvicorn server in a thread."""

    def __init__(self, app):
        self.socket = socket.create_server(('127.0.0.1', 0))
        self.url = 'http://127.0.0.1:%d' % self.socket.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(app, log_level='warning', access_log=False, timeout_graceful_shutdown=5))
        self.thread = threading.Thread(target=self.server.run, kwargs={'sockets': [self.socket]}, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() > deadline:
                self.socket.close()
                raise RuntimeError('The test server did not start.')
            time.sleep(0.01)
        return self

    def __exit__(self, *exc_info):
        self.server.should_exit = True
        self.thread.join(15)
        self.socket.close()
        if self.thread.is_alive():
            raise RuntimeError('The test server did not stop.')


class HeroScenarioTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.database_path = root / 'castorice.db'
        self.file_store = {}
        for passage in PASSAGES:  # Search is faked, so the files only need to exist.
            (root / passage.filename).write_bytes(b'%PDF-1.7\n')
            self.file_store[passage.file_id] = {'filename': passage.filename, 'type': 'text', 'path': root / passage.filename}
        self.fake = FakeDashScope()
        self.web = WebService()

    @contextlib.contextmanager
    def backend(self, services):
        """One run of the backend, wired as in main.py, with its own connection to the database."""
        database = Database(self.database_path)
        log = AgentLog(database)
        runtime = lambda module: {'provider': 'dashscope', 'api_key': 'offline-test-key', 'model': 'qwen4-35b-a3b',
                                  'base_url': DEFAULT_BASE_URL}
        transport = httpx.MockTransport(self.web)
        web_tools = (hybrid_web_search(lambda: runtime('web_search'), transport=transport),
                     hybrid_web_extract(lambda: runtime('web_search'), transport=transport))
        cloud_tools = [tool for tool in BUILTIN_TOOLS if tool.name not in ('web_search', 'web_extract')]
        registry = ToolRegistry([*web_tools, *cloud_tools, *local_tools(services, tasks=log, poll_seconds=0.01), CHART_TOOL])
        app = FastAPI()
        app.include_router(agent_router(runtime, self.file_store, instructions=AGENT_INSTRUCTIONS, registry=registry, log=log,
                                        budget=lambda: {'turn_cost_cap': 10.0, 'daily_cost_cap': 50.0},
                                        model_factory=lambda route: self.fake.model(route['model']),
                                        video_tasks=VideoTasks(services, log, poll_seconds=0.01)))
        app.include_router(conversations_router(log))
        try:
            # The server speaks plain HTTP; verify=False only spares httpx loading its CA bundle (0.5 s on Windows).
            with LiveServer(app) as server, httpx.Client(base_url=server.url, timeout=10, trust_env=False) as client:
                yield client, log
        finally:
            database.close()

    def turn(self, client, messages, *, approve=None, stop=None, **body):
        """Streams one turn. `approve(event)` answers each approval while the turn waits; reading stops
        early once `stop(event)` is true, as when the user closes the app."""
        events = []
        with client.stream('POST', '/api/v1/agent', json={'messages': messages, **body}) as response:
            self.assertEqual(response.status_code, 200)
            for line in response.iter_lines():
                if not line.startswith('data: '):
                    continue
                event = EVENT_ADAPTER.validate_json(line.removeprefix('data: '))
                events.append(event)
                if event.type == 'approval.required':
                    self.assertIsNotNone(approve, f'Unexpected approval for {event.tool}')
                    approved = approve(event)
                    decided = client.post(f'/api/v1/agent/{events[0].message_id}/approvals/{event.approval_id}',
                                          json={'approved': approved})
                    self.assertEqual(decided.json(), {'ok': True, 'decision': 'once' if approved else 'declined'})
                if stop is not None and stop(event):
                    break
        return events

    def wait_until(self, condition, message, timeout=5.0):
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                self.fail(message)
            time.sleep(0.02)

    def test_hero_scenario_end_to_end(self):
        services = HeroServices()
        video_calls_at_approval = []

        def approve(event):
            video_calls_at_approval.extend(call for call in services.calls if call[0] == 'video')
            return True

        with self.backend(services) as (client, log):
            report_model = self.fake = FakeDashScope(*report_replies())
            report = self.turn(client, [user(QUESTION)], files=['doc1', 'doc2'])  # No tools chosen.
            conversation_id = report[0].conversation_id
            video_model = self.fake = FakeDashScope(*video_replies())
            video = self.turn(client, [user(QUESTION), {'role': 'assistant', 'content': REPORT}, user(VIDEO_REQUEST)],
                              conversation_id=conversation_id, approve=approve)
            stored = client.get(f'/api/v1/conversations/{conversation_id}').json()
            task = log.task('task-1')
            page_view = client.get(f'/api/v1/agent/{video[0].message_id}/tasks').json()['tasks']

        # No manual tool selection: the model was offered every tool the scenario needs. It searches the web
        # with the function tools, not DashScope's built-in ones.
        offered_tools = report_model.requests[0]['body']['tools']
        offered = {tool.get('name') or tool['type'] for tool in offered_tools}
        needed = {'search_documents', 'web_search', 'web_extract', 'code_interpreter', 'create_chart', 'generate_video'}
        self.assertEqual(needed - offered, set())
        self.assertEqual({'web_search', 'web_extractor'} & {tool['type'] for tool in offered_tools}, set())
        self.assertIn('report-2026.pdf (文档, file_id: doc2)', report_model.requests[0]['body']['instructions'])
        self.assertIn('12 GWh in 2025', outputs(report_model.requests[1])[0]['output'])
        self.assertEqual(services.calls[0], ('search', 'solid-state battery shipments', ['doc1', 'doc2']))
        self.assertEqual([path for path, _ in self.web.requests],
                         ['/api/v1/services/aigc/multimodal-generation/generation', '/compatible-mode/v1/responses'])

        # What the searches found stays in the conversation: the request that writes the report still has
        # the search digest and the text of the pages, with their citation ids.
        last = {item['call_id']: item['output'] for item in outputs(report_model.requests[4])}
        self.assertIn('24 GWh of solid-state battery shipments in 2026[c3][c4]', last['call_web'])
        self.assertIn('Analysts put 2026 shipments', last['call_pages'])

        # The step timeline, as it happened; every step shows its input and its output.
        starts, ends = of(report, 'step.start'), of(report, 'step.end')
        self.assertEqual([(start.tool, start.label) for start in starts], TIMELINE)
        self.assertEqual([(end.step_id, end.status) for end in ends], [(start.step_id, 'completed') for start in starts])
        for start, end in zip(starts, ends):
            self.assertTrue(start.input or end.input, f'{start.tool} shows no input')
            self.assertTrue(end.output, f'{start.tool} shows no output')
        self.assertEqual(ends[2].summary, '已读取 2 个网页')

        # Each citation opens a PDF page and passage, or a web source; the pages read are the ones found.
        citations = of(report, 'citation')
        self.assertEqual([(item.id, item.source_type, item.file_id, item.title, item.page, item.quote, item.url)
                          for item in citations[:2]],
                         [(f'c{number}', 'document', passage.file_id, passage.filename, passage.page, passage.text,
                           f'/uploads/{passage.filename}') for number, passage in enumerate(PASSAGES, 1)])
        self.assertEqual([(item.id, item.source_type, item.url, item.title) for item in citations[2:]],
                         [('c3', 'web', NEWS[0], NEWS_TITLES[0]), ('c4', 'web', NEWS[1], NEWS_TITLES[1])])
        self.assertEqual(ends[0].citations, ['c1', 'c2'])
        self.assertEqual(ends[1].citations, ['c3', 'c4'])
        self.assertEqual(ends[2].citations, ['c3', 'c4'])
        # The report cites inside its text, and every id it uses is a source the page can open.
        text = ''.join(event.text for event in of(report, 'text.delta'))
        self.assertEqual(sorted(set(re.findall(r'\[(c\d+)\]', text))), [item.id for item in citations])

        # The chart appears as a card that holds its own data.
        charts = of(report, 'artifact')
        self.assertEqual([(item.kind, item.title) for item in charts], [('chart', CHART['title'])])
        spec = json.loads(base64.b64decode(charts[0].uri.removeprefix(CHART_URI_PREFIX)))
        self.assertEqual((spec['categories'], spec['series'], spec['unit']), (CHART['categories'], CHART['series'], 'GWh'))
        self.assertEqual(ends[4].artifacts, [charts[0].artifact_id])
        self.assertEqual(''.join(event.text for event in of(report, 'text.delta')), REPORT)
        self.assertEqual(report[-1].status, 'completed')

        # The next turn gets the report without its ids, which named the sources of the report turn.
        history = json.dumps(video_model.requests[0]['body']['input'])
        self.assertIn('puts shipments at 12 GWh; the 2026 report forecasts 20 GWh, 67% more.', history)
        self.assertNotIn('[c1]', history)

        # The paid action waits for the approval, which shows the estimated cost.
        self.assertEqual(video[0].conversation_id, conversation_id)
        approval = of(video, 'approval.required')[0]
        self.assertEqual((approval.tool, approval.cost_estimate), ('generate_video', ev.CostEstimate(amount=3.6, currency='CNY')))
        self.assertEqual(video_calls_at_approval, [])
        self.assertEqual(services.calls[1:], [('video', VIDEO_PROMPT, 5, '720P')])
        self.assertTrue(of(video, 'step.progress'))
        self.assertEqual([(item.kind, item.uri) for item in of(video, 'artifact')], [('video', VIDEO_URI)])
        self.assertEqual((of(video, 'step.end')[0].summary, video[-1].status), ('已生成 5 秒视频', 'completed'))

        # Every step, citation, artifact and decision is stored with the conversation.
        messages = stored['messages']
        self.assertEqual([message['role'] for message in messages], ['user', 'assistant', 'user', 'assistant'])
        self.assertEqual(messages[0]['files'], ['doc1', 'doc2'])
        stored_report, stored_video = messages[1], messages[3]
        self.assertEqual((stored_report['id'], stored_report['status'], stored_report['content']),
                         (report[0].message_id, 'completed', REPORT))
        self.assertEqual((stored_video['id'], stored_video['status']), (video[0].message_id, 'completed'))
        self.assertEqual([step['tool'] for step in stored_report['steps']], [tool for tool, _ in TIMELINE])
        self.assertEqual([step['tool'] for step in stored_video['steps']], ['generate_video'])
        for step in stored_report['steps'] + stored_video['steps']:
            self.assertEqual(step['status'], 'completed', step['tool'])
            self.assertTrue(step['input'] and step['output'], f"{step['tool']} was stored without its input or output")
        self.assertEqual([(item['source_type'], item['file_id'] or item['url']) for item in stored_report['citations']],
                         [('document', 'doc1'), ('document', 'doc2'), ('web', NEWS[0]), ('web', NEWS[1])])
        self.assertEqual([item['kind'] for item in stored_report['artifacts']], ['chart'])
        self.assertEqual([(item['kind'], item['uri']) for item in stored_video['artifacts']], [('video', VIDEO_URI)])
        self.assertEqual([(item['tool'], item['decision']) for item in stored_video['approvals']], [('generate_video', 'approved')])
        self.assertEqual((task['status'], task['result'], task['message_id'], task['step_id']),
                         ('SUCCEEDED', {'uri': VIDEO_URI}, video[0].message_id, 'call_video'))
        self.assertEqual([(item['step_id'], item['done'], item['summary']) for item in page_view],
                         [('call_video', True, '已生成 5 秒视频')])

    def test_declined_video_never_starts(self):
        services = HeroServices()
        self.fake = FakeDashScope(*video_replies('Understood, no video.'))
        with self.backend(services) as (client, log):
            events = self.turn(client, [user(VIDEO_REQUEST)], approve=lambda event: False)
            stored = client.get(f'/api/v1/conversations/{events[0].conversation_id}').json()
            self.assertIsNone(log.task('task-1'))
        self.assertEqual(services.calls, [])
        end = of(events, 'step.end')[0]
        self.assertEqual((end.status, end.summary, events[-1].status), ('declined', '已拒绝执行此步骤', 'completed'))
        self.assertEqual([(item['tool'], item['decision']) for item in stored['messages'][1]['approvals']],
                         [('generate_video', 'declined')])

    def close_while_rendering(self, client, log):
        """The video turn until the video renders; then the page goes away, as when the app is closed."""
        self.fake = FakeDashScope(*video_replies())
        rendering = lambda event: event.type == 'step.progress' and event.detail.startswith('正在生成')
        events = self.turn(client, [user(VIDEO_REQUEST)], approve=lambda event: True, stop=rendering)
        stored = lambda: log.conversation(events[0].conversation_id)['messages'][1]
        self.wait_until(lambda: stored()['status'] == 'cancelled', 'The backend did not stop the turn after the page went away')
        self.assertEqual([step['tool'] for step in stored()['steps']], ['generate_video'])
        return events[0]

    def wait_for_video(self, client, message_id):
        """Waits until the stored turn shows the video, as the page sees it."""
        def page_view():
            return client.get(f'/api/v1/agent/{message_id}/tasks').json()['tasks']
        self.wait_until(lambda: page_view()[0]['done'], 'The video did not reach its turn')
        task = page_view()[0]
        self.assertEqual((task['id'], task['step_id'], task['status'], task['step_status'], task['summary']),
                         ('task-1', 'call_video', 'SUCCEEDED', 'completed', '已生成 5 秒视频'))
        self.assertEqual([(item['kind'], item['uri']) for item in task['artifacts']], [('video', VIDEO_URI)])

    def test_a_video_reaches_its_turn_after_the_page_closed(self):
        services = HeroServices(video=('RUNNING',))
        with self.backend(services) as (client, log):
            start = self.close_while_rendering(client, log)
            services.video = ['SUCCEEDED']  # DashScope finishes the video afterwards.
            self.wait_for_video(client, start.message_id)
            stored = client.get(f'/api/v1/conversations/{start.conversation_id}').json()['messages'][1]
        self.assertEqual((stored['status'], stored['steps'][0]['status']), ('cancelled', 'completed'))
        self.assertEqual([(item['kind'], item['uri']) for item in stored['artifacts']], [('video', VIDEO_URI)])

    def test_video_result_survives_a_restart(self):
        with self.backend(HeroServices(video=('RUNNING',))) as (client, log):
            start = self.close_while_rendering(client, log)
            self.assertFalse(client.get(f'/api/v1/agent/{start.message_id}/tasks').json()['tasks'][0]['done'])
        # The video finished while the backend was stopped; the next start delivers it to its turn.
        with self.backend(HeroServices(video=('SUCCEEDED',))) as (client, log):
            self.wait_for_video(client, start.message_id)


if __name__ == '__main__':
    unittest.main()
